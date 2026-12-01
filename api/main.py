"""
UVR Local — FastAPI GPU worker.

Endpoints:
  GET  /health                  GPU + queue status
  GET  /models                  model catalog (seeded + installed)
  POST /jobs                    create a separation job (multipart upload)
  GET  /jobs                    list jobs
  GET  /jobs/{id}               job status + result stems
  POST /jobs/{id}/reuse         ChainLess: same file, new model
  GET  /jobs/{id}/download      ZIP bundle (lossless / mp3 variants)
  GET  /jobs/{id}/stems/{name}  serve a result stem
  POST /ensemble                fuse multiple job stems
  WS   /ws/jobs                 live job updates
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Optional
from urllib.parse import unquote

import torch
from fastapi import (
    APIRouter,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    Response,
    StreamingResponse,
)

from backend import (
    cpu_limits,
    cpu_max_bytes,
    cpu_max_seconds,
    cuda_status,
    effective_cpu_threads,
    list_models,
    resolve_device,
)
from job_queue import OUTPUT_ROOT, UPLOAD_ROOT, Job, queue
from model_manager import manager as model_manager
import repair
import repair_workflow

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger("uvr.main")

app = FastAPI(title="UVR Local API", version="0.1.0")

# All REST endpoints live under /api (the web client calls these directly).
api = APIRouter(prefix="/api")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

MAX_UPLOAD_BYTES = 1024 * 1024 * 1024  # 1 GB
# Must stay in sync with the dropzone's ACCEPTED list in
# web/src/components/scenes/file-upload-card.tsx, which offers "audio or video"
# files. Video containers are fine: the separator decodes the audio track via
# ffmpeg, and rejecting them here made an accepted upload fail with a 400.
ALLOWED_EXT = {
    ".mp3", ".wav", ".flac", ".m4a", ".ogg", ".aac", ".wma", ".aiff",
    ".mp4", ".mov", ".mkv", ".webm",
}

# Scenes that run the repair pipeline instead of a separation model. Must stay
# in sync with the frontend scene keys in web/src/lib/models.ts.
REPAIR_SCENES = {"audio-repair"}
# Repair jobs carry no model, but the field is required and "Re-run" re-submits
# it, so a sentinel is stored rather than making the column nullable.
REPAIR_MODEL_ID = "__repair__"


# Instruments that can be isolated, mapped to the labels shown in the UI.
# The catalogue's per-model `instrumentTargets` must name only instruments the
# model actually emits — observed from a real run, never inferred from a filename.
INSTRUMENT_TARGETS = {
    "drums": "Drums",
    "bass": "Bass",
    "guitar": "Guitar",
    "piano": "Piano",
    "vocals": "Vocals",
    "other": "Other",
    # Drum-family stems. The reference site offers dedicated models for these;
    # ours come from one MDX DrumSep checkpoint that was observed emitting all
    # six. Names here are OUR keys — the worker matches them against the
    # canonical stem name, so they must line up with what that model writes.
    "kick": "Kick",
    "snare": "Snare",
    "toms": "Toms",
    "hihat": "Hi-Hat",
    "ride": "Ride",
    "crash": "Crash",
}

# Maps an INSTRUMENT_TARGETS key to the stem filename the model actually
# writes. Only needed where they differ — "hihat" is written as "hh".
STEM_NAME_FOR_TARGET = {
    "hihat": "hh",
}


@app.on_event("startup")
async def startup() -> None:
    queue.start()
    status = cuda_status()
    if status.get("available"):
        logger.info(
            "Worker started. GPU: %s (compute %s), usable: %s, torch kernels: %s",
            status.get("name"),
            status.get("capability"),
            status.get("usable"),
            ", ".join(status.get("archList") or ()) or "unknown",
        )
        if not status.get("usable"):
            logger.warning(
                "The GPU is visible but this torch build has no kernels for it. "
                "Use the CUDA 12.6 image (uvr-api:cu126) on Maxwell/Pascal cards, "
                "or set UVR_DEVICE=cpu."
            )
    else:
        logger.info("Worker started. No CUDA device visible.")


@app.on_event("shutdown")
async def shutdown() -> None:
    await queue.stop()


@api.get("/instruments")
async def instruments() -> dict:
    """Instruments the catalogue can isolate, from the models' own metadata.

    Derived rather than hard-coded so the list cannot offer something no model
    in the scene actually produces.
    """
    models = model_manager.all()
    available: dict[str, list[str]] = {}
    for m in models:
        if m.unsupported:
            continue
        for t in (m.instrument_targets or []):
            available.setdefault(t, []).append(m.id)
    return {
        "targets": [
            {"key": k, "label": INSTRUMENT_TARGETS.get(k, k.title()),
             "models": sorted(v)}
            for k, v in sorted(available.items())
        ]
    }


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------

@api.get("/health")
async def health() -> dict:
    # `available` is what the driver sees; `usable` is what this torch build
    # can actually run. They differ on a card older than the wheel's kernels
    # (e.g. a Maxwell GPU with torch cu128), and that difference is the whole
    # reason a job would fail at its first kernel.
    gpu_status = cuda_status()
    gpu = bool(gpu_status.get("available"))
    vram_free = None
    if gpu:
        try:
            # mem_get_info reflects the whole device, including the VRAM the
            # desktop compositor holds; memory_reserved() only sees this
            # process and would over-report the free headroom.
            free, _total = torch.cuda.mem_get_info(0)
            vram_free = round(free / 1e6, 1)
        except Exception:  # pragma: no cover - driver/runtime mismatch
            vram_free = None

    # The device the worker will actually use. `resolve_device` raises for an
    # impossible configuration (UVR_DEVICE=cuda on a machine with no GPU, or a
    # misspelled value) — that has to be REPORTED, not turned into a 500 that
    # hides the reason.
    device_error = None
    try:
        device = resolve_device()
    except RuntimeError as exc:
        device = "cpu"
        device_error = str(exc)

    return {
        "gpu": gpu,
        "gpuName": gpu_status.get("name"),
        "vramFreeMb": vram_free,
        "vramTotalMb": gpu_status.get("totalMemoryMb"),
        # Capability and wheel support. A 940MX reports 5.0; torch cu128 ships
        # sm_70+ only, so gpuUsable is false there until the cu126 image is used.
        "gpuCapability": gpu_status.get("capability"),
        "gpuUsable": bool(gpu_status.get("usable")),
        "gpuArchSupported": gpu_status.get("archSupported"),
        "torchCudaArchs": gpu_status.get("archList"),
        "queueDepth": queue.queue_depth(),
        # "cuda" or "cpu" — the device separation runs on, which is not always
        # the same as "is there a GPU": UVR_DEVICE=cpu pins it to the CPU on
        # a machine that has a perfectly good card.
        "device": device,
        "cpuMode": device == "cpu",
        "deviceError": device_error,
        # How many threads CPU inference may use, and how many torch actually
        # has. They differ when a cgroup quota caps the container below the
        # host's core count, which is exactly when a CPU run gets slowest.
        "cpuThreads": effective_cpu_threads(),
        "torchThreads": torch.get_num_threads(),
        # The models this worker will accept in CPU mode. The UI uses it to
        # label the ones that would be refused, instead of offering a model
        # that then fails.
        "cpuModels": sorted(m.id for m in model_manager.all() if m.cpu_ok),
        # CPU-mode bounds, so the UI can say "max 2 minutes" rather than
        # letting the user discover it by being rejected.
        "cpuLimits": cpu_limits(),
    }


# ---------------------------------------------------------------------------
# Repair
# ---------------------------------------------------------------------------

@api.get("/repair/ops")
async def repair_ops() -> dict:
    """Repairs the worker can apply.

    Served from the worker rather than duplicated in the frontend so the two
    cannot drift: a filter chain that ffmpeg rejects would otherwise only fail
    after the user uploaded a file and waited for a job.
    """
    return {"ops": repair.list_ops(), "formats": sorted(repair.SUPPORTED_FORMATS)}


# The reference site labels its repair facets "Denoise", "Dereverb", "Live
# cleanup" and "Enhance". Ours map onto the first three; nothing in the
# catalogue can restore codec artefacts yet, so `enhance` is simply absent
# rather than offered and then failing.
REPAIR_CATEGORY_LABELS = {
    "denoise": "Denoise",
    "dereverb": "Dereverb",
    "live-cleanup": "Live cleanup",
    "enhance": "Enhance",
}


@api.get("/repair/capabilities")
async def repair_capabilities() -> dict:
    """Everything the Audio Repair scene may offer, derived from the worker.

    Eligibility is explicit capability metadata, never the model's `target`:
    a model being `dual` or `instrumental` says nothing about whether it
    performs a repair, and widening `target` would expose every separation
    model in the catalogue on a page that promises to repair something.

        eligible = not unsupported
                   and has a verified fetch path
                   and declares `repair`

    Facets and their counts are derived from that same list, so a category can
    never be shown with a count of zero, and a model can never be selected that
    the worker would refuse.
    """
    models: list[dict] = []
    for m in model_manager.all():
        if m.unsupported or not m.repair:
            continue
        if not (m.registry or (m.download and m.download.files)):
            continue
        models.append({
            "id": m.id,
            "name": m.name,
            "shortName": m.name,
            "arch": m.arch,
            "categories": m.repair_categories,
            "primaryStem": m.repair_primary_stem,
            "inputScope": m.repair.get("inputScope"),
            "preservesChannels": bool(m.repair.get("preservesChannels")),
            "requiresGpu": True,
            # The picker shows a friendlier label than the raw stem name:
            # MDX De-Reverb's repaired output is literally called "Dry", and
            # the crowd model's is "Other", which reads as an error in a UI.
            "outputLabel": REPAIR_OUTPUT_LABELS.get(m.id, "Repaired"),
        })

    by_category: dict[str, list[str]] = {}
    for m in models:
        for c in m["categories"]:
            by_category.setdefault(c, []).append(m["id"])

    return {
        "operations": [
            {"id": op["key"], "label": op["label"],
             "description": op["description"], "requiresGpu": False}
            for op in repair.list_ops()
        ],
        "models": models,
        "categories": [
            {"key": k, "label": REPAIR_CATEGORY_LABELS.get(k, k.title()),
             "models": sorted(v)}
            for k, v in sorted(by_category.items())
        ],
        "formats": sorted(repair.SUPPORTED_FORMATS),
    }


# What the result is called in the UI, as opposed to the stem filename.
REPAIR_OUTPUT_LABELS = {
    "mbr_bleed_suppressor": "De-bleeded instrumental",
    "mdx_dereverb": "De-reverbed",
    "mbr_crowd": "Crowd removed",
}


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------

@api.get("/models")
async def models() -> list[dict]:
    """Catalog merged with live install status / download progress."""
    return list_models()


# --- Model management ------------------------------------------------------
# NOTE: the literal /models/storage route must be declared before the
# /models/{model_id} route, otherwise "storage" is captured as an id.

@api.get("/models/storage")
async def model_storage() -> dict:
    """Where models live on disk and how much space they use."""
    entries = list_models()
    installed = [m for m in entries if m.get("installed")]
    return {
        "storePath": str(model_manager.store),
        "installedCount": len(installed),
        "catalogCount": len(entries),
        "totalBytes": sum(int(m.get("sizeBytes") or 0) for m in installed),
    }


@api.get("/models/{model_id}")
async def model_status(model_id: str) -> dict:
    if model_manager.get(model_id) is None:
        raise HTTPException(404, f"Unknown model '{model_id}'")
    return model_manager.status(model_id)


@api.post("/models/{model_id}/download")
async def model_download(model_id: str) -> dict:
    """Start (or observe) an on-demand download. Idempotent: concurrent
    requests for the same model share one transfer."""
    try:
        return model_manager.download_async(model_id)
    except KeyError:
        raise HTTPException(404, f"Unknown model '{model_id}'")
    except RuntimeError as exc:
        raise HTTPException(400, str(exc))


@api.post("/models/{model_id}/cancel")
async def model_cancel(model_id: str) -> dict:
    return {"id": model_id, "cancelled": model_manager.cancel(model_id)}


@api.delete("/models/{model_id}")
async def model_delete(model_id: str) -> dict:
    """Delete a model's files. Does not trigger a re-download."""
    try:
        return model_manager.delete(model_id)
    except KeyError:
        raise HTTPException(404, f"Unknown model '{model_id}'")


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

def _audio_probe_error(path: Path) -> str | None:
    """Explain why `path` is not usable audio, or None if it decodes.

    Decodes one second with ffmpeg instead of merely asking ffprobe whether a
    stream exists: ffprobe happily reports an `audio` stream for a truncated or
    random file (it guesses from the extension) and exits 0, so that check never
    caught anything. A corrupt upload then died deep inside the separator with an
    opaque message ("float division by zero", "EOFError").
    """
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-v", "error", "-xerror",
                "-i", str(path),
                # Only the first audio track: a video-only file has nothing to
                # separate, and mapping it explicitly makes that a decode error
                # here instead of a confusing failure inside the separator.
                "-map", "0:a:0", "-vn",
                "-t", "1", "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        # No ffmpeg available — skip the check rather than block every upload.
        return None
    if proc.returncode != 0:
        return "The uploaded file could not be decoded as audio"
    return None


def _audio_duration_seconds(path: Path) -> Optional[float]:
    """Duration of the first audio stream in seconds, or None if unknown.

    Used to enforce the CPU-mode clip ceiling. ffprobe is asked only for the
    container duration — it never decodes the audio, so this stays cheap even
    for a long file.
    """
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "a:0",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        # No ffprobe available — skip the check rather than block every upload.
        return None
    if proc.returncode != 0:
        return None
    try:
        value = float((proc.stdout or "").strip())
    except ValueError:
        return None
    return value if value > 0 else None


@api.post("/jobs")
async def create_job(
    file: UploadFile = File(...),
    scene: str = Form("vocal-remover"),
    model_id: str = Form(...),
    options: str = Form("{}"),
) -> dict:
    ext = Path(file.filename or "").suffix.lower()
    if ext not in ALLOWED_EXT:
        raise HTTPException(400, f"Unsupported format '{ext}'. Allowed: {sorted(ALLOWED_EXT)}")

    try:
        opts = json.loads(options or "{}")
    except json.JSONDecodeError as exc:
        raise HTTPException(400, f"Invalid 'options' JSON: {exc.msg}") from exc
    if not isinstance(opts, dict):
        raise HTTPException(400, "'options' must be a JSON object")

    # Repair is a separate pipeline (ffmpeg DSP, an optional neural model, or
    # both). It is selected by the scene rather than a flag so the client cannot
    # ask for one while sending the other's parameters.
    kind = "repair" if scene in REPAIR_SCENES else "separate"

    # The device separation will run on. Resolved once, here, so the model
    # check and the upload limits below agree with the worker that will
    # actually do the work.
    try:
        device = resolve_device()
    except RuntimeError as exc:
        raise HTTPException(500, str(exc)) from exc

    if kind == "repair":
        # Validate the whole plan up front — including the neural model's
        # capability — before a byte is uploaded. Silently dropping an unknown
        # op would return a file that still has the defect the user was trying
        # to remove, and running a model that cannot produce its declared output
        # wastes a GPU minute to fail at the very end.
        repair_model = opts.get("repairModel") or None
        primary_stem = None
        if repair_model:
            rec = model_manager.get(repair_model)
            if rec is None:
                raise HTTPException(400, f"Unknown repair model '{repair_model}'.")
            if rec.unsupported:
                raise HTTPException(400, f"'{rec.name}' cannot be used: {rec.unsupported}")
            if not rec.repair:
                raise HTTPException(
                    400,
                    f"'{rec.name}' is a separation model, not a repair model, so "
                    "it cannot be used on the Audio Repair page.",
                )
            primary_stem = rec.repair_primary_stem
        try:
            plan = repair_workflow.build_plan(
                opts.get("repairOps") or [],
                repair_model,
                primary_stem,
                opts.get("outputFormat", "wav"),
            )
        except repair_workflow.RepairPlanError as exc:
            raise HTTPException(400, str(exc)) from exc
        opts["repairPlan"] = plan
        # A pure-DSP repair has no model, but the column is NOT NULL in the job
        # record and "Re-run" re-submits with it.
        model_id = repair_model or REPAIR_MODEL_ID
    else:
        # Reject a model that cannot possibly run BEFORE writing the upload to
        # disk. Previously an unknown or unsupported id was accepted, and the
        # failure only surfaced later as a confusing error on a job the user had
        # to wait for ("Permission denied", or "cannot be used with this
        # backend").
        rec = model_manager.get(model_id)
        if rec is None:
            raise HTTPException(400, f"Unknown model '{model_id}'")
        if rec.unsupported:
            raise HTTPException(400, f"'{rec.name}' cannot be used: {rec.unsupported}")

        # In CPU mode, refuse a model that would take hours BEFORE the upload
        # starts. The catalogue marks the models that were measured to be
        # usable on a CPU; offering the rest and failing after a long wait is
        # the behaviour this replaces.
        if device == "cpu" and not rec.cpu_ok:
            raise HTTPException(
                400,
                f"'{rec.name}' is not supported in CPU mode — it is one of the "
                "heavy models that would take hours to run without a GPU. "
                "Pick one of the CPU-compatible models (they are marked in the "
                "picker), or run the worker on a machine with a GPU.",
            )

        # Validate the instrument target against the model's OWN metadata before
        # inference. Checking here rather than after separation means the user is
        # told immediately, not after a full model run that then fails.
        target = opts.get("extractTarget")
        if target:
            key = str(target).strip().lower()
            if key not in INSTRUMENT_TARGETS:
                raise HTTPException(
                    400,
                    f"Unknown instrument '{target}'. "
                    f"Choose one of: {', '.join(sorted(INSTRUMENT_TARGETS))}",
                )
            if key not in (rec.instrument_targets or []):
                supported = ", ".join(rec.instrument_targets or []) or "none"
                raise HTTPException(
                    400,
                    f"'{rec.name}' cannot isolate {INSTRUMENT_TARGETS[key]}. "
                    f"It can: {supported}.",
                )

    # Keep the upload on the mounted output volume rather than /tmp: /tmp is
    # wiped when the container restarts, which would break "Re-run" for every
    # existing job. Also strip any client-supplied directory component.
    safe_name = Path(file.filename or f"input{ext}").name
    tmp = Path(tempfile.mkdtemp(prefix="upload-", dir=UPLOAD_ROOT))
    dest = tmp / safe_name
    size = 0
    try:
        with dest.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "File exceeds 1 GB limit")
                out.write(chunk)

        if size == 0:
            raise HTTPException(400, "The uploaded file is empty")

        problem = _audio_probe_error(dest)
        if problem:
            raise HTTPException(400, problem)

        # CPU-mode ceilings. A CPU run is orders of magnitude slower than a GPU
        # run, so an unbounded submission is not merely slow — it holds the
        # single-threaded queue for hours. Rejecting it here, with the actual
        # limit quoted, is far kinder than accepting it and stalling.
        #
        # Separation only: Audio Repair is ffmpeg DSP plus (at most) one
        # neural pass, and the scene is documented as CPU-friendly already.
        if kind == "separate" and device == "cpu":
            max_bytes = cpu_max_bytes()
            if size > max_bytes:
                raise HTTPException(
                    413,
                    f"CPU mode accepts files up to {max_bytes // (1024 * 1024)} MB. "
                    "This one is "
                    f"{round(size / (1024 * 1024), 1)} MB.",
                )
            max_seconds = cpu_max_seconds()
            duration = _audio_duration_seconds(dest)
            if duration is not None and duration > max_seconds:
                raise HTTPException(
                    400,
                    f"CPU mode accepts clips up to {max_seconds} seconds. This "
                    f"one is {round(duration, 1)} seconds. Trim it, or run the "
                    "worker on a machine with a GPU.",
                )
    except BaseException:
        # Never leave a half-written upload directory behind on rejection.
        shutil.rmtree(tmp, ignore_errors=True)
        raise

    job = await queue.create(
        scene, model_id, safe_name, opts, str(dest), kind=kind
    )
    return {"jobId": job.id, "status": job.status, "etaSec": job.eta_sec or 30}


@api.get("/jobs")
async def list_jobs() -> list[dict]:
    return queue.list()


@api.delete("/jobs")
async def clear_jobs() -> dict:
    """Clear finished jobs (ready / error / cancelled) from the console.
    Queued and processing jobs are kept so in-flight work is not lost."""
    removed = queue.clear()
    return {"cleared": removed}


@api.get("/jobs/{job_id}")
async def get_job(job_id: str) -> dict:
    job = queue.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return job.to_dict()


@api.delete("/jobs/{job_id}")
async def delete_job(job_id: str) -> dict:
    """Remove a single finished job from the console."""
    if not queue.remove(job_id):
        raise HTTPException(404, "Job not found or still active")
    return {"id": job_id, "deleted": True}


@api.post("/jobs/{job_id}/reuse")
async def reuse_job(job_id: str, payload: dict) -> dict:
    job = queue.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    if not job.input_path or not Path(job.input_path).exists():
        raise HTTPException(410, "Original upload no longer available")

    kind = job.kind or "separate"
    # A repair has no model, so re-running must reuse its ops and keep it on
    # the repair pipeline — otherwise it would be queued as a separation with
    # the "__repair__" sentinel and fail on an unknown model.
    model_id = job.model_id if kind == "repair" else (
        payload.get("modelId") or job.model_id
    )
    new_job = await queue.create(
        job.scene,
        model_id,
        job.file_name,
        job.options,
        job.input_path,
        kind=kind,
    )
    return {"jobId": new_job.id, "status": new_job.status, "etaSec": new_job.eta_sec or 30}


@api.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: str) -> dict:
    """Cancel a queued or running job. Queued jobs stop immediately; a running
    job is flagged and its result is discarded when the worker finishes."""
    job = await queue.cancel(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    return {"id": job_id, "cancelled": True, "status": job.status}


def _safe_child_name(name: str) -> str:
    """Reject anything that could escape its directory.

    `stem_name` arrives straight from the URL, so without this a request like
    `../jobs.json` could read files outside the job's output directory.
    """
    if not name or name != Path(name).name or name in (".", ".."):
        raise HTTPException(400, "Invalid file name")
    return name


def _serve_audio(path: Path, name: str, request: Request) -> Response:
    """Serve an audio file with HTTP Range support.

    Starlette 0.38's FileResponse ignores `Range` entirely, so it always
    returns the whole file with 200. Audio players need 206 to seek, and some
    refuse to scrub at all without it — so range handling is implemented here.
    """
    size = path.stat().st_size
    media = mimetypes.guess_type(name)[0] or "application/octet-stream"
    base = {
        "accept-ranges": "bytes",
        "content-type": media,
        "cache-control": "private, max-age=3600",
    }

    raw = (request.headers.get("range") or "").strip()
    if not raw:
        return FileResponse(path, media_type=media, headers=base)

    match = re.fullmatch(r"bytes=(\d*)-(\d*)", raw)
    if not match:
        return FileResponse(path, media_type=media, headers=base)

    first, last = match.groups()
    if not first and not last:
        return Response(status_code=416, headers={**base, "content-range": f"bytes */{size}"})

    if first:
        start = int(first)
        end = int(last) if last else size - 1
    else:
        # Suffix range: last N bytes.
        start = max(size - int(last), 0)
        end = size - 1
    end = min(end, size - 1)

    if start >= size or start > end:
        return Response(status_code=416, headers={**base, "content-range": f"bytes */{size}"})

    def _iter():
        remaining = end - start + 1
        with path.open("rb") as fh:
            fh.seek(start)
            while remaining > 0:
                chunk = fh.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                remaining -= len(chunk)
                yield chunk

    headers = {
        **base,
        "content-range": f"bytes {start}-{end}/{size}",
        "content-length": str(end - start + 1),
    }
    return StreamingResponse(_iter(), status_code=206, headers=headers)


def _resolve_job_dir(job_id: str) -> Path:
    """Directory holding a job's stems.

    Normally the queue is the source of truth, but the queue is process-local
    while the stems are on disk. Falling back to `OUTPUT_ROOT/<job_id>` keeps
    results reachable after a restart instead of 404ing on files that exist.
    """
    job = queue.get(job_id)
    if job is not None and job.output_dir:
        return Path(job.output_dir)
    # Only accept plain tokens, so `job_id` cannot traverse the filesystem.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", job_id):
        raise HTTPException(404, "Job not found")
    candidate = OUTPUT_ROOT / job_id
    if candidate.is_dir():
        return candidate
    raise HTTPException(404, "Job not found")


@api.get("/jobs/{job_id}/stems/{stem_name}")
async def get_stem(
    job_id: str, stem_name: str, request: Request
) -> Response:
    name = _safe_child_name(stem_name)
    if job_id == "ensemble":
        path = _ensemble_dir / name
        if not path.is_file():
            raise HTTPException(404, "Stem not found")
        return _serve_audio(path, name, request)
    path = _resolve_job_dir(job_id) / name
    if not path.is_file():
        raise HTTPException(404, "Stem not found")
    return _serve_audio(path, name, request)


def _bundle_stems(job_id: str, out_dir: Path) -> list[Path]:
    """The files a bundle should contain — exactly the stems the job reports.

    Driven by the job's own `result_stems` rather than a directory glob, so the
    archive can never disagree with the stem list the API and UI show. Falls
    back to a glob for the `ensemble` pseudo-job and for directories whose job
    record is gone.
    """
    job = queue.get(job_id)
    if job is not None and job.result_stems:
        names = {
            unquote(Path(s["url"]).name)
            for s in job.result_stems
            if s.get("url")
        }
        # Missing files are skipped rather than fatal, so one pruned stem
        # cannot make the whole bundle 500.
        found = [out_dir / n for n in sorted(names)]
        present = [p for p in found if p.is_file()]
        if present:
            return present
    return [
        f for f in sorted(out_dir.iterdir()) if f.suffix in (".wav", ".flac", ".mp3")
    ]


@api.get("/jobs/{job_id}/download")
async def download_bundle(job_id: str, format: str = "zip", lossless: int = 0) -> FileResponse:
    """Bundle a job's stems into a zip.

    `format` selects what goes in the archive:
      - `zip`  : stems exactly as produced by the separation run
      - `wav` / `flac` / `mp3` : transcode every stem to that format first

    `lossless=1` is kept as an alias for `format=wav` so older client links
    keep working. Previously this parameter was accepted but ignored, which
    meant the "Lossless WAV" option silently returned whatever the job
    happened to produce.
    """
    target = "wav" if lossless else format.lower()
    if target not in ("zip", "mp3", "wav", "flac"):
        raise HTTPException(400, f"Unsupported bundle format '{format}'")

    out_dir = _resolve_job_dir(job_id)
    stems = _bundle_stems(job_id, out_dir)
    if not stems:
        raise HTTPException(410, "No stems available for this job")

    # Build the archive OUTSIDE the output directory so it never pollutes the
    # stem list (and never gets re-zipped into a later bundle).
    zip_dir = OUTPUT_ROOT / ".zips"
    zip_dir.mkdir(parents=True, exist_ok=True)
    zip_path = zip_dir / f"{job_id}-{target}.zip"

    def _add(zf: zipfile.ZipFile, src: Path) -> None:
        if target == "zip" or src.suffix.lstrip(".").lower() == target:
            zf.write(src, src.name)
            return
        converted = zip_dir / src.with_suffix(f".{target}").name
        args = ["ffmpeg", "-y", "-loglevel", "error", "-i", str(src)]
        if target == "mp3":
            args += ["-b:a", "320k"]
        args.append(str(converted))
        try:
            subprocess.run(args, check=True, capture_output=True)
        except (subprocess.CalledProcessError, FileNotFoundError) as exc:
            detail = getattr(exc, "stderr", b"") or b""
            logger.warning("ffmpeg conversion failed for %s: %s", src.name, detail[-300:])
            raise HTTPException(500, f"Could not convert {src.name} to {target}")
        try:
            zf.write(converted, converted.name)
        finally:
            converted.unlink(missing_ok=True)

    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in stems:
            _add(zf, f)

    return FileResponse(
        zip_path,
        filename=f"{job_id}-{target}.zip",
        media_type="application/zip",
    )


# ---------------------------------------------------------------------------
# Ensemble
# ---------------------------------------------------------------------------

@api.post("/ensemble")
async def create_ensemble(payload: dict) -> dict:
    job_ids = payload.get("jobIds", [])
    mode = payload.get("mode", "avg_fft")
    weights = payload.get("weights")

    if len(job_ids) < 2:
        raise HTTPException(400, "Ensemble requires at least 2 jobs")

    jobs: list[Job] = []
    for jid in job_ids:
        job = queue.get(jid)
        if job is None or job.status != "ready":
            raise HTTPException(400, f"Job {jid} is not ready")
        jobs.append(job)

    # Each ensemble run replaces the previous one. The response advertises only
    # the stems just produced, but the ensemble directory is shared by every
    # run, so leftovers would leak into "Download bundle" (which reads that
    # directory) and pile up on disk.
    for stale in _ensemble_dir.iterdir():
        if stale.is_file():
            stale.unlink(missing_ok=True)

    # Fuse stems in the frequency/time domain (phase-aligned).
    fused = await asyncio.to_thread(_fuse_stems, jobs, mode, weights)
    return {"jobId": "ensemble", "status": "ready", "stems": fused}


def _fuse_stems(jobs: list[Job], mode: str, weights: list[float] | None) -> list[dict]:
    import numpy as np
    import soundfile as sf

    if weights is None:
        weights = [1.0 / len(jobs)] * len(jobs)
    weights = np.asarray(weights, dtype=np.float64)
    weights = weights / weights.sum()

    # Load the first stem of each job (vocals by convention) and fuse.
    fused_paths: list[dict] = []
    for stem_idx in range(len(jobs[0].result_stems)):
        arrays = []
        srs = []
        for job in jobs:
            stem = job.result_stems[stem_idx]
            path = Path(job.output_dir or "") / Path(stem["url"]).name
            data, sr = sf.read(path, dtype="float32", always_2d=True)
            arrays.append(data)
            srs.append(sr)
        sr = srs[0]
        length = min(a.shape[0] for a in arrays)
        arrays = [a[:length] for a in arrays]

        if mode.endswith("_fft"):
            fused = _fuse_fft(arrays, weights, mode)
        else:
            fused = _fuse_wave(arrays, weights, mode)

        out_dir = OUTPUT_ROOT / "ensemble"
        out_dir.mkdir(parents=True, exist_ok=True)
        name = f"ensemble_{mode}_{stem_idx}.wav"
        sf.write(out_dir / name, fused, sr)
        fused_paths.append(
            {
                "name": f"ensemble-{stem_idx}",
                "url": f"/api/jobs/ensemble/stems/{name}",
                "sizeBytes": (out_dir / name).stat().st_size,
                "format": "wav",
            }
        )
    return fused_paths


def _fuse_fft(arrays: list[np.ndarray], weights: np.ndarray, mode: str) -> np.ndarray:
    import numpy as np

    n = arrays[0].shape[0]
    nfft = 4096
    hop = nfft // 4
    win = np.hanning(nfft).astype(np.float32)
    out = np.zeros_like(arrays[0], dtype=np.float32)
    norm = np.zeros(n, dtype=np.float32)

    for start in range(0, n - nfft, hop):
        segs = []
        for a in arrays:
            seg = a[start : start + nfft]
            segs.append(np.fft.rfft(seg * win[:, None], axis=0))
        if mode == "avg_fft":
            fused = sum(w * s for w, s in zip(weights, segs))
        elif mode == "median_fft":
            fused = np.median(np.stack(segs), axis=0)
        elif mode == "max_fft":
            fused = np.max(np.stack(segs), axis=0)
        elif mode == "min_fft":
            fused = np.min(np.stack(segs), axis=0)
        else:
            fused = sum(w * s for w, s in zip(weights, segs))
        out[start : start + nfft] += np.fft.irfft(fused, n=nfft, axis=0) * win[:, None]
        norm[start : start + nfft] += win * win
    norm[norm < 1e-8] = 1.0
    return (out / norm[:, None]).astype(np.float32)


def _fuse_wave(arrays: list[np.ndarray], weights: np.ndarray, mode: str) -> np.ndarray:
    import numpy as np

    stack = np.stack(arrays)
    if mode == "avg_wave":
        fused = np.tensordot(weights, stack, axes=1)
    elif mode == "median_wave":
        fused = np.median(stack, axis=0)
    else:
        fused = np.tensordot(weights, stack, axes=1)
    return fused.astype(np.float32)


# ---------------------------------------------------------------------------
# WebSocket
# ---------------------------------------------------------------------------

app.include_router(api)


@app.websocket("/ws/jobs")
async def ws_jobs(ws: WebSocket) -> None:
    await ws.accept()
    q = queue.subscribe()
    try:
        # Send current snapshot on connect
        for job in queue.list():
            await ws.send_text(json.dumps(job))
        while True:
            payload = await q.get()
            await ws.send_text(payload)
    except WebSocketDisconnect:
        pass
    finally:
        queue.unsubscribe(q)


# Ensemble stems are served via the get_stem route (job_id == "ensemble").
_ensemble_dir = OUTPUT_ROOT / "ensemble"
_ensemble_dir.mkdir(parents=True, exist_ok=True)