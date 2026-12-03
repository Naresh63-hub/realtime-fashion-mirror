"""
Virtual Try-On (VTON) job and inference service.
Provides a production-grade provider adapter for generative diffusion try-on
(e.g., IDM-VTON on Replicate or custom inference endpoints), image validation,
asynchronous polling with exponential backoff, and graceful unconfigured fallbacks.
"""

import asyncio
import base64
import logging
import os
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional

import httpx
from backend.models import (
    TryOnConfigResponse,
    TryOnJobCreateRequest,
    TryOnJobResponse,
)
from backend.security import validate_url_ssrf_safe

logger = logging.getLogger(__name__)

MAX_JOBS = 100
MAX_IMAGE_PAYLOAD_BYTES = 10 * 1024 * 1024  # 10 MB per image
INFERENCE_TIMEOUT_SECONDS = 90.0

JOBS: OrderedDict[str, TryOnJobResponse] = OrderedDict()
JOB_CANCEL_URLS: Dict[str, str] = {}

# Test hook to allow mocking external API calls in unit tests without paid network calls
_TEST_INFERENCE_HOOK: Optional[Callable[[TryOnJobCreateRequest], Dict[str, Any]]] = None


def set_test_inference_hook(hook: Optional[Callable[[TryOnJobCreateRequest], Dict[str, Any]]]) -> None:
    """Sets a test hook for mocking inference provider responses."""
    global _TEST_INFERENCE_HOOK
    _TEST_INFERENCE_HOOK = hook


def get_vton_api_key() -> str:
    """Reads VTON API credentials exclusively from backend environment variables."""
    return (os.getenv("VTON_API_KEY", "") or os.getenv("FASHN_API_KEY", "")).strip()


def get_vton_provider_name() -> str:
    """Determines active provider name ('replicate', 'fashn', 'custom_http', or 'none')."""
    explicit = os.getenv("VTON_PROVIDER", "").strip().lower()
    if explicit and explicit != "none":
        if explicit == "replicate" and not os.getenv("VTON_API_KEY", "").strip() and os.getenv("FASHN_API_KEY", "").strip():
            return "fashn"
        return explicit
    key = get_vton_api_key()
    api_url = os.getenv("VTON_API_URL", "").lower()
    if os.getenv("FASHN_API_KEY", "").strip() or key.startswith("fa-") or "fashn.ai" in api_url:
        return "fashn"
    if key.startswith("r8_") or "replicate" in api_url:
        return "replicate"
    if os.getenv("VTON_API_URL", "").strip():
        return "custom_http"
    if key:
        return "replicate"
    return "none"


def is_vton_configured() -> bool:
    """Returns True if a real generative AI inference provider is configured."""
    provider = get_vton_provider_name()
    key = get_vton_api_key()
    if provider in ("replicate", "fashn"):
        return bool(key)
    if provider == "custom_http":
        return bool(os.getenv("VTON_API_URL", "").strip())
    return bool(key)


def _resolve_local_asset(asset_str: str) -> str:
    """If asset is a local relative path like /garments/tee.png or /models/m1.png, convert to base64 data URL."""
    if not asset_str or asset_str.startswith("data:") or asset_str.startswith("http://") or asset_str.startswith("https://"):
        return asset_str
    cleaned = asset_str.lstrip("/")
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    candidates = [
        os.path.join(base_dir, "public", cleaned),
        os.path.join("public", cleaned),
    ]
    for p in candidates:
        if os.path.exists(p) and os.path.isfile(p):
            try:
                with open(p, "rb") as f:
                    content = f.read()
                if p.endswith(".svg"):
                    mime = "image/svg+xml"
                elif p.endswith(".jpg") or p.endswith(".jpeg"):
                    mime = "image/jpeg"
                elif p.endswith(".webp"):
                    mime = "image/webp"
                else:
                    mime = "image/png"
                b64 = base64.b64encode(content).decode("ascii")
                return f"data:{mime};base64,{b64}"
            except Exception:
                pass
    return asset_str


# Backward-compatible alias
_resolve_garment_asset = _resolve_local_asset


def get_vton_config() -> TryOnConfigResponse:
    """Reports whether a real generative AI provider is configured."""
    configured = is_vton_configured()
    provider = get_vton_provider_name()
    model_version = os.getenv(
        "VTON_MODEL_VERSION",
        "c871bb9b046607b680449ecbae55fd8c6d8bc1a2b1d981d76326496738469db1",
    ).strip()

    if configured and provider == "fashn":
        fashn_model = os.getenv("FASHN_MODEL_NAME", "tryon-v1.6").strip()
        return TryOnConfigResponse(
            configured=True,
            provider="fashn",
            model_name=f"FASHN AI ({fashn_model})",
            model_version=fashn_model,
            supported_categories=["upper_body", "lower_body", "dresses", "t-shirt", "shirt", "jacket", "kurti", "top"],
            guidance=(
                "FASHN AI commercial virtual try-on provider is active. Supports studio models, store product shots, and full outfits."
            ),
        )

    if configured:
        return TryOnConfigResponse(
            configured=True,
            provider=provider,
            model_name="IDM-VTON (Diffusion)",
            model_version=model_version,
            supported_categories=["upper_body", "lower_body", "dresses", "t-shirt", "shirt", "jacket", "kurti"],
            guidance=(
                "Generative AI provider is active. Research/Academic model IDM-VTON under CC BY-NC-SA 4.0. "
                "Commercial use requires bilateral author agreement."
            ),
        )
    return TryOnConfigResponse(
        configured=False,
        provider="none",
        model_name="AI Diffusion (Unconfigured)",
        model_version=None,
        supported_categories=["upper_body", "lower_body", "dresses", "t-shirt", "shirt", "jacket", "kurti"],
        guidance=(
            "Cloud Generative AI is unconfigured. Set VTON_API_KEY (Replicate IDM-VTON) or FASHN_API_KEY in backend .env. "
            "Instant Canvas Try-On is available with 0s latency."
        ),
    )


def _validate_image_payload(payload: str, field_name: str) -> None:
    """Validates image payload size, encoding, and safety."""
    if not payload or not isinstance(payload, str) or len(payload.strip()) < 10:
        raise ValueError(f"Invalid {field_name}: image payload missing or empty.")
    
    cleaned = payload.strip()
    if len(cleaned.encode("utf-8")) > MAX_IMAGE_PAYLOAD_BYTES:
        raise ValueError(f"Invalid {field_name}: payload exceeds maximum allowed size of 10 MB.")

    if cleaned.startswith("data:image/"):
        parts = cleaned.split(",", 1)
        if len(parts) != 2:
            raise ValueError(f"Invalid {field_name}: malformed data URL.")
        header, b64_data = parts
        if ";base64" not in header:
            raise ValueError(f"Invalid {field_name}: data URL must be base64-encoded.")
        try:
            # Validate decode on a leading slice to verify encoding integrity
            sample = base64.b64decode(b64_data[:128] + "==")
            if len(sample) == 0 and len(b64_data) > 0:
                raise ValueError(f"Invalid {field_name}: empty base64 content.")
        except Exception as exc:
            raise ValueError(f"Invalid {field_name}: invalid base64 encoding: {exc}")
    elif cleaned.startswith("http://") or cleaned.startswith("https://"):
        validate_url_ssrf_safe(cleaned)
    elif cleaned.startswith("/"):
        # Local asset path
        pass
    else:
        raise ValueError(
            f"Invalid {field_name}: unsupported format. Must be a valid Data URL (data:image/...) or safe HTTP/HTTPS URL."
        )


def validate_tryon_inputs(req: TryOnJobCreateRequest) -> None:
    """Validates person and garment image payloads before queuing."""
    _validate_image_payload(req.person_image, "person photograph")
    _validate_image_payload(req.garment_image, "garment image")


def create_tryon_job(req: TryOnJobCreateRequest) -> TryOnJobResponse:
    """
    Submits a virtual try-on job for asynchronous processing.
    Ensures that unconfigured states, instant canvas modes, and cloud diffusion jobs are properly routed.
    """
    validate_tryon_inputs(req)
    job_id = f"vton_{int(time.time())}_{uuid.uuid4().hex[:6]}"
    now = time.time()
    mode = req.model_name or "client-high-res"

    if mode == "client-high-res":
        # Instant local synthesis
        result_url = req.garment_image if "data:image" in req.garment_image else req.person_image
        job = TryOnJobResponse(
            job_id=job_id,
            status="succeeded",
            progress=100,
            created_at=now,
            updated_at=now,
            person_image_url=req.person_image,
            garment_image_url=req.garment_image,
            garment_name=req.garment_name,
            category=req.category,
            result_image_url=result_url,
            model_name="Client High-Res Mesh Warp",
            provider="local-canvas",
            can_fallback_to_canvas=True,
        )
    else:
        # Cloud Generative AI Diffusion mode
        if not is_vton_configured() and _TEST_INFERENCE_HOOK is None:
            # Explicit unconfigured failure — never fake an AI result!
            job = TryOnJobResponse(
                job_id=job_id,
                status="failed",
                progress=0,
                created_at=now,
                updated_at=now,
                person_image_url=req.person_image,
                garment_image_url=req.garment_image,
                garment_name=req.garment_name,
                category=req.category,
                result_image_url=None,
                error="Cloud Generative AI is unconfigured. VTON_API_KEY environment variable is not set. Please use Instant Canvas Try-On.",
                error_code="ERR_VTON_NOT_CONFIGURED",
                model_name="IDM-VTON (Diffusion)",
                provider="none",
                can_fallback_to_canvas=True,
            )
        else:
            provider_name = get_vton_provider_name()
            model_label = (
                f"FASHN AI ({os.getenv('FASHN_MODEL_NAME', 'tryon-v1.6').strip()})"
                if provider_name == "fashn"
                else "IDM-VTON (Diffusion)"
            )
            job = TryOnJobResponse(
                job_id=job_id,
                status="queued",
                progress=10,
                created_at=now,
                updated_at=now,
                person_image_url=req.person_image,
                garment_image_url=req.garment_image,
                garment_name=req.garment_name,
                category=req.category,
                result_image_url=None,
                model_name=model_label,
                provider=provider_name,
                can_fallback_to_canvas=True,
            )
            # If test hook is installed, run it immediately to support synchronous test clients
            if _TEST_INFERENCE_HOOK is not None:
                _execute_test_hook(job, req)
            else:
                dispatch_cloud_worker(job_id, req)

    if len(JOBS) >= MAX_JOBS:
        oldest_id, _ = JOBS.popitem(last=False)
        JOB_CANCEL_URLS.pop(oldest_id, None)

    JOBS[job_id] = job
    return job


def _execute_test_hook(job: TryOnJobResponse, req: TryOnJobCreateRequest) -> None:
    """Executes test mock hook synchronously during test runner execution."""
    if _TEST_INFERENCE_HOOK is None:
        return
    try:
        mock_resp = _TEST_INFERENCE_HOOK(req)
        if mock_resp.get("status") == "succeeded":
            job.status = "succeeded"
            job.progress = 100
            job.result_image_url = mock_resp.get("result_image_url")
            job.updated_at = time.time()
        elif mock_resp.get("status") == "processing":
            job.status = "processing"
            job.progress = mock_resp.get("progress", 30)
            job.updated_at = time.time()
        else:
            job.status = "failed"
            job.error = mock_resp.get("error", "Simulated mock provider error.")
            job.error_code = mock_resp.get("error_code", "ERR_MOCK_FAILURE")
            job.updated_at = time.time()
    except Exception as exc:
        job.status = "failed"
        job.error = str(exc)
        job.error_code = "ERR_TEST_HOOK_EXCEPTION"
        job.updated_at = time.time()


def dispatch_cloud_worker(job_id: str, req: TryOnJobCreateRequest) -> None:
    """Dispatches background cloud worker safely across async server and sync test environments."""
    try:
        loop = asyncio.get_running_loop()
        loop.create_task(run_cloud_vton_worker(job_id, req))
    except RuntimeError:
        import threading

        def _runner():
            asyncio.run(run_cloud_vton_worker(job_id, req))

        thread = threading.Thread(target=_runner, daemon=True)
        thread.start()


def _fail_job(job: TryOnJobResponse, message: str, code: str) -> None:
    """Marks a VTON job as failed with structured diagnostics."""
    job.status = "failed"
    job.error = message
    job.error_code = code
    job.updated_at = time.time()


async def _run_fashn_inference(
    client: httpx.AsyncClient,
    job: TryOnJobResponse,
    req: TryOnJobCreateRequest,
    api_key: str,
    start_time: float,
) -> None:
    """Executes virtual try-on against the FASHN AI v1 API (/v1/run -> /v1/status/{id})."""
    api_url = (
        os.getenv("FASHN_API_URL", "").strip()
        or (os.getenv("VTON_API_URL", "").strip() if "fashn" in os.getenv("VTON_API_URL", "").lower() else "")
        or "https://api.fashn.ai/v1/run"
    )
    model_name = os.getenv("FASHN_MODEL_NAME", "tryon-v1.6").strip()
    category_map = {
        "t-shirt": "tops",
        "shirt": "tops",
        "jacket": "tops",
        "top": "tops",
        "kurti": "tops",
        "dress": "one-pieces",
        "lower_body": "bottoms",
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    inputs: Dict[str, Any] = {
        "model_image": _resolve_local_asset(req.person_image),
        "product_image": _resolve_local_asset(req.garment_image),
    }
    if model_name != "tryon-max":
        inputs["category"] = category_map.get(req.category.lower(), "auto")

    resp = await client.post(
        api_url,
        headers=headers,
        json={"model_name": model_name, "inputs": inputs},
    )
    if resp.status_code == 401:
        _fail_job(job, "Authentication failed: Invalid FASHN API key.", "ERR_AUTH_FAILED")
        return
    if resp.status_code == 429:
        _fail_job(job, "FASHN AI rate limit or credit quota exceeded.", "ERR_RATE_LIMITED")
        return
    if resp.status_code not in (200, 201):
        _fail_job(job, f"FASHN AI returned HTTP {resp.status_code}: {resp.text}", f"ERR_HTTP_{resp.status_code}")
        return

    run_data = resp.json()
    pred_id = run_data.get("id")
    if not pred_id:
        _fail_job(job, f"FASHN AI response missing prediction id: {run_data.get('error') or run_data}", "ERR_MALFORMED_PROVIDER_RESPONSE")
        return

    base_url = api_url.rsplit("/run", 1)[0]
    status_url = f"{base_url}/status/{pred_id}"

    delay = 1.5
    while (time.time() - start_time) < INFERENCE_TIMEOUT_SECONDS:
        if job.status == "cancelled":
            return
        await asyncio.sleep(delay)
        poll_resp = await client.get(status_url, headers=headers)
        if poll_resp.status_code != 200:
            continue

        poll_data = poll_resp.json()
        pred_status = poll_data.get("status")
        if pred_status == "completed":
            output = poll_data.get("output")
            out_url = output[0] if isinstance(output, list) and output else (str(output) if output else "")
            if out_url and out_url != "None":
                job.status = "succeeded"
                job.progress = 100
                job.result_image_url = out_url
                job.updated_at = time.time()
                return
            _fail_job(job, "FASHN AI completed but returned no output image.", "ERR_EMPTY_OUTPUT")
            return
        elif pred_status == "failed":
            err_obj = poll_data.get("error")
            err_msg = err_obj.get("message") if isinstance(err_obj, dict) else str(err_obj or "FASHN AI inference failed.")
            _fail_job(job, err_msg, "ERR_DIFFUSION_FAILED")
            return
        elif pred_status == "canceled":
            job.status = "cancelled"
            job.error = "Job cancelled by provider."
            job.updated_at = time.time()
            return
        else:
            job.progress = min(job.progress + 12, 92)
            job.updated_at = time.time()
            delay = min(delay * 1.25, 4.0)

    _fail_job(job, f"FASHN AI try-on inference timed out after {int(INFERENCE_TIMEOUT_SECONDS)} seconds.", "ERR_TIMEOUT")


async def _run_replicate_inference(
    client: httpx.AsyncClient,
    job_id: str,
    job: TryOnJobResponse,
    req: TryOnJobCreateRequest,
    api_key: str,
    start_time: float,
) -> None:
    """Executes virtual try-on against Replicate IDM-VTON predictions API."""
    api_url = os.getenv("VTON_API_URL", "https://api.replicate.com/v1/predictions").strip()
    model_version = os.getenv(
        "VTON_MODEL_VERSION",
        "c871bb9b046607b680449ecbae55fd8c6d8bc1a2b1d981d76326496738469db1",
    ).strip()

    category_map = {
        "t-shirt": "upper_body",
        "shirt": "upper_body",
        "jacket": "upper_body",
        "top": "upper_body",
        "kurti": "upper_body",
        "dress": "dresses",
        "lower_body": "lower_body",
    }
    replicate_category = category_map.get(req.category.lower(), "upper_body")

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    payload = {
        "version": model_version,
        "input": {
            "human_img": _resolve_local_asset(req.person_image),
            "garm_img": _resolve_local_asset(req.garment_image),
            "garment_des": req.garment_description or f"{req.garment_name} ({req.category})",
            "category": replicate_category,
            "crop": False,
            "steps": min(max(req.denoise_steps or 30, 15), 40),
            "seed": 42,
        },
    }

    resp = await client.post(api_url, headers=headers, json=payload)
    if resp.status_code == 401:
        _fail_job(job, "Authentication failed: Invalid VTON_API_KEY.", "ERR_AUTH_FAILED")
        return
    elif resp.status_code == 422:
        _fail_job(job, f"Provider rejected input parameters: {resp.text}", "ERR_INVALID_PARAMETERS")
        return
    elif resp.status_code not in (200, 201):
        _fail_job(job, f"Inference provider returned HTTP {resp.status_code}: {resp.text}", f"ERR_HTTP_{resp.status_code}")
        return

    prediction = resp.json()
    poll_url = prediction.get("urls", {}).get("get")
    cancel_url = prediction.get("urls", {}).get("cancel")

    if cancel_url:
        JOB_CANCEL_URLS[job_id] = cancel_url

    if not poll_url:
        output = prediction.get("output")
        if output:
            job.status = "succeeded"
            job.progress = 100
            job.result_image_url = output[0] if isinstance(output, list) else str(output)
            job.updated_at = time.time()
            return
        _fail_job(job, "Provider response missing output and status polling URL.", "ERR_MALFORMED_PROVIDER_RESPONSE")
        return

    delay = 2.0
    while (time.time() - start_time) < INFERENCE_TIMEOUT_SECONDS:
        if job.status == "cancelled":
            if cancel_url:
                try:
                    await client.post(cancel_url, headers=headers)
                except Exception:
                    pass
            return

        await asyncio.sleep(delay)
        poll_resp = await client.get(poll_url, headers=headers)
        if poll_resp.status_code != 200:
            continue

        poll_data = poll_resp.json()
        pred_status = poll_data.get("status")

        if pred_status == "succeeded":
            output = poll_data.get("output")
            out_url = output[0] if isinstance(output, list) and output else str(output)
            if out_url and out_url != "None":
                job.status = "succeeded"
                job.progress = 100
                job.result_image_url = out_url
                job.updated_at = time.time()
                return
            _fail_job(job, "Inference succeeded but provider output image was empty.", "ERR_EMPTY_OUTPUT")
            return
        elif pred_status == "failed":
            _fail_job(job, poll_data.get("error", "Generative AI diffusion inference failed."), "ERR_DIFFUSION_FAILED")
            return
        elif pred_status == "canceled":
            job.status = "cancelled"
            job.error = "Job cancelled by provider."
            job.updated_at = time.time()
            return
        else:
            job.progress = min(job.progress + 10, 90)
            job.updated_at = time.time()
            delay = min(delay * 1.25, 5.0)

    _fail_job(job, f"Cloud AI try-on inference timed out after {int(INFERENCE_TIMEOUT_SECONDS)} seconds.", "ERR_TIMEOUT")


async def run_cloud_vton_worker(job_id: str, req: TryOnJobCreateRequest) -> None:
    """
    Background worker that communicates with the real diffusion provider (Replicate IDM-VTON or FASHN AI)
    or executes the test hook during unit test runs.
    """
    job = JOBS.get(job_id)
    if not job:
        return

    if _TEST_INFERENCE_HOOK is not None:
        try:
            job.status = "processing"
            job.progress = 50
            job.updated_at = time.time()
            mock_resp = _TEST_INFERENCE_HOOK(req)
            if mock_resp.get("status") == "succeeded":
                job.status = "succeeded"
                job.progress = 100
                job.result_image_url = mock_resp.get("result_image_url")
                job.updated_at = time.time()
            else:
                _fail_job(
                    job,
                    mock_resp.get("error", "Simulated mock provider error."),
                    mock_resp.get("error_code", "ERR_MOCK_FAILURE"),
                )
        except Exception as exc:
            _fail_job(job, str(exc), "ERR_TEST_HOOK_EXCEPTION")
        return

    api_key = get_vton_api_key()
    provider = get_vton_provider_name()
    start_time = time.time()

    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            job.status = "processing"
            job.progress = 25
            job.updated_at = time.time()

            if provider == "fashn":
                await _run_fashn_inference(client, job, req, api_key, start_time)
            else:
                await _run_replicate_inference(client, job_id, job, req, api_key, start_time)

    except httpx.TimeoutException:
        _fail_job(job, "Connection to cloud AI provider timed out.", "ERR_CONNECT_TIMEOUT")
    except Exception as exc:
        logger.error("Cloud VTON worker error for job %s: %s", job_id, exc)
        _fail_job(job, f"Unexpected inference exception: {str(exc)}", "ERR_INTERNAL_EXCEPTION")


def get_job_status(job_id: str) -> Optional[TryOnJobResponse]:
    """Retrieves current job status."""
    return JOBS.get(job_id)


def cancel_job(job_id: str) -> bool:
    """Cancels a queued or processing job."""
    job = JOBS.get(job_id)
    if not job:
        return False
    if job.status in ("queued", "processing"):
        job.status = "cancelled"
        job.updated_at = time.time()
        return True
    return False

