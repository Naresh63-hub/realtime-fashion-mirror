/**
 * ImagePoseService — Landmark detection and anatomical framing analysis for static photos.
 *
 * Uses MediaPipe Tasks Vision PoseLandmarker in IMAGE mode to detect 33 body landmarks
 * on uploaded personal photographs. Calculates true shoulder line, collar position,
 * torso span, and distinguishes portrait/headshots from full-body poses.
 */

import { PoseLandmarker, type PoseLandmarkerResult } from '@mediapipe/tasks-vision';
import { getWasmFileset, modelUrl } from '../cv/fileset';
import { ENV } from '../config/env';
import { LandmarkIndex, type BodyLandmark } from '../types';
import { logger } from '../utils/logger';

export interface ImagePoseAnalysis {
  hasPose: boolean;
  isPortraitOrHeadshot: boolean;
  landmarks: BodyLandmark[] | null;
  shoulderMidX: number; // Normalized 0..1
  shoulderMidY: number; // Normalized 0..1
  collarY: number; // Normalized 0..1 (where garment collar notch sits)
  shoulderDistance: number; // Normalized 0..1
  rotationDeg: number; // Angle in degrees
  torsoHeight: number; // Normalized 0..1
  recommendedScale: number;
  confidence: number;
}

let staticLandmarker: PoseLandmarker | null = null;
let staticInitPromise: Promise<PoseLandmarker | null> | null = null;

async function getStaticLandmarker(): Promise<PoseLandmarker | null> {
  if (staticLandmarker) return staticLandmarker;
  if (staticInitPromise) return staticInitPromise;

  staticInitPromise = (async () => {
    try {
      const fileset = await getWasmFileset();
      const landmarker = await PoseLandmarker.createFromOptions(fileset, {
        baseOptions: {
          modelAssetPath: modelUrl(ENV.POSE_MODEL_FILE),
          delegate: 'CPU', // CPU is universal and thread-safe for one-off image inferences
        },
        runningMode: 'IMAGE',
        numPoses: 1,
        minPoseDetectionConfidence: 0.2,
        minPosePresenceConfidence: 0.2,
      });
      staticLandmarker = landmarker;
      logger.debug('MediaPipe static image pose landmarker ready');
      return landmarker;
    } catch (err) {
      logger.warn('Could not initialize MediaPipe for static image, falling back to geometric analysis:', err);
      return null;
    } finally {
      staticInitPromise = null;
    }
  })();

  return staticInitPromise;
}

/** Rasterizes any image/canvas onto a normalized offscreen canvas for reliable MediaPipe IMAGE detection. */
function toDetectCanvas(imageElement: HTMLImageElement | HTMLCanvasElement, w: number, h: number): HTMLCanvasElement | HTMLImageElement {
  if (typeof document === 'undefined' || w <= 0 || h <= 0) return imageElement;
  const maxDim = 1024;
  const scale = Math.min(1, maxDim / Math.max(w, h));
  const cw = Math.max(1, Math.round(w * scale));
  const ch = Math.max(1, Math.round(h * scale));
  const canvas = document.createElement('canvas');
  canvas.width = cw;
  canvas.height = ch;
  const ctx = canvas.getContext('2d');
  if (!ctx) return imageElement;
  ctx.drawImage(imageElement, 0, 0, cw, ch);
  return canvas;
}

export class ImagePoseService {
  /**
   * Analyzes an image and returns landmark anchors and recommended garment placement.
   */
  static async analyzeImage(imageElement: HTMLImageElement | HTMLCanvasElement): Promise<ImagePoseAnalysis> {
    const width = 'naturalWidth' in imageElement ? imageElement.naturalWidth : imageElement.width;
    const height = 'naturalHeight' in imageElement ? imageElement.naturalHeight : imageElement.height;
    const isTall = height >= width;

    let rawResult: PoseLandmarkerResult | null = null;
    try {
      const landmarker = await getStaticLandmarker();
      if (landmarker) {
        const target = toDetectCanvas(imageElement, width, height);
        rawResult = landmarker.detect(target);
      }
    } catch (err) {
      logger.warn('Static pose inference error:', err);
    }

    const firstPose = rawResult?.landmarks?.[0];
    if (firstPose && firstPose.length >= 33) {
      const landmarks: BodyLandmark[] = firstPose.map((lm) => ({
        x: lm.x,
        y: lm.y,
        z: lm.z,
        visibility: lm.visibility ?? 1,
      }));

      const nose = landmarks[LandmarkIndex.NOSE];
      const ls = landmarks[LandmarkIndex.LEFT_SHOULDER];
      const rs = landmarks[LandmarkIndex.RIGHT_SHOULDER];
      const lh = landmarks[LandmarkIndex.LEFT_HIP];
      const rh = landmarks[LandmarkIndex.RIGHT_HIP];
      const mouthL = landmarks[LandmarkIndex.MOUTH_LEFT];
      const mouthR = landmarks[LandmarkIndex.MOUTH_RIGHT];

      const shoulderSpan = Math.hypot(ls.x - rs.x, ls.y - rs.y);
      const shoulderMidX = (ls.x + rs.x) / 2;
      const shoulderMidY = (ls.y + rs.y) / 2;

      // In screen coordinates (x left->right, y top->down), screen-left shoulder is rs (landmark 12)
      // and screen-right shoulder is ls (landmark 11). Vector rs->ls points towards +x.
      // Angle represents deviation from horizontal (0 deg = perfectly level shoulders).
      let angleRad = Math.atan2(ls.y - rs.y, ls.x - rs.x);
      if (Math.abs(angleRad) > Math.PI / 2) {
        angleRad = angleRad > 0 ? angleRad - Math.PI : angleRad + Math.PI;
      }
      let rotationDeg = (angleRad * 180) / Math.PI;
      rotationDeg = Math.max(-35, Math.min(35, rotationDeg));

      // Distinguish portrait / bust shot from full body:
      // In close-up portraits (like passport/headshots), the nose is typically below y = 0.18,
      // and shoulders are in the lower portion (y > 0.42).
      const isPortrait = (nose?.y ?? 0) > 0.18 || shoulderMidY > 0.42;

      // Estimate chin and base-of-neck position
      const mouthY = mouthL && mouthR ? (mouthL.y + mouthR.y) / 2 : (nose?.y ?? 0.2) + 0.08;
      const faceH = Math.max(0.05, mouthY - (nose?.y ?? (mouthY - 0.08)));
      const chinY = mouthY + faceH * 0.55;

      // Collar notch (suprasternal notch) sits at the base of the throat at the clavicle center,
      // strictly below the chin and naturally aligned with the upper chest / shoulder level.
      const collarY = Math.max(chinY + 0.035, shoulderMidY - 0.012);

      // Torso height estimation
      let torsoHeight = 0.45;
      const hipVisible = (lh?.visibility ?? 0) > 0.3 && (rh?.visibility ?? 0) > 0.3 && lh.y <= 1.05;
      if (hipVisible) {
        const hipMidY = (lh.y + rh.y) / 2;
        torsoHeight = Math.max(0.2, hipMidY - collarY);
      } else {
        // Hips are out of frame (portrait or half-body shot)
        // In natural anatomy, torso height from collar is ~1.3x shoulder width
        torsoHeight = Math.min(1.0 - collarY, Math.max(0.35, shoulderSpan * 1.35));
      }

      return {
        hasPose: true,
        isPortraitOrHeadshot: isPortrait,
        landmarks,
        shoulderMidX,
        shoulderMidY,
        collarY,
        shoulderDistance: Math.max(0.12, Math.min(0.9, shoulderSpan)),
        rotationDeg,
        torsoHeight,
        recommendedScale: 1.0,
        confidence: ((ls.visibility ?? 0.5) + (rs.visibility ?? 0.5)) / 2,
      };
    }

    // Heuristic Fallback when pose detection fails (e.g. wasm unavailable or illustration)
    const isLikelyPortrait = isTall && width / Math.max(1, height) > 0.78;
    const fallbackCollarY = isLikelyPortrait ? 0.44 : 0.20;
    const fallbackShoulderDist = isLikelyPortrait ? 0.48 : 0.26;

    return {
      hasPose: false,
      isPortraitOrHeadshot: isLikelyPortrait,
      landmarks: null,
      shoulderMidX: 0.5,
      shoulderMidY: fallbackCollarY + 0.03,
      collarY: fallbackCollarY,
      shoulderDistance: fallbackShoulderDist,
      rotationDeg: 0,
      torsoHeight: isLikelyPortrait ? 0.40 : 0.34,
      recommendedScale: 1.0,
      confidence: 0.5,
    };
  }
}
