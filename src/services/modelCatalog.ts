/**
 * Studio Model Library for 1-click Virtual Try-On testing without needing to upload a photo first.
 */

export interface StudioModelEntry {
  id: string;
  name: string;
  label: string;
  framing: 'portrait' | 'full-body';
  imageUrl: string;
}

export const STUDIO_MODEL_LIBRARY: StudioModelEntry[] = [
  {
    id: 'model-female-studio',
    name: 'Elena — Studio Upper Body',
    label: 'Upper Body · Studio',
    framing: 'portrait',
    imageUrl: '/models/female_studio.jpg',
  },
  {
    id: 'model-male-studio',
    name: 'Arjun — Studio Upper Body',
    label: 'Upper Body · Studio',
    framing: 'portrait',
    imageUrl: '/models/male_studio.jpg',
  },
  {
    id: 'model-female-full',
    name: 'Clara — Full-Body Pose',
    label: 'Full Body · Standing',
    framing: 'full-body',
    imageUrl: '/models/female_full.jpg',
  },
  {
    id: 'model-male-full',
    name: 'Liam — Full-Body Pose',
    label: 'Full Body · Standing',
    framing: 'full-body',
    imageUrl: '/models/male_full.jpg',
  },
];
