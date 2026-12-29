#!/usr/bin/env python3
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import builtins
import json
import hmac
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from email.parser import BytesParser
from email.policy import default as email_default
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

if not hasattr(builtins, "_hi3d_meta_lock"):
    builtins._hi3d_meta_lock = threading.RLock()

DATA_DIR = Path(os.environ.get("HI3D_DATA_DIR", "/data/hi3d-jobs"))
# Triton keeps its JIT-compiled kernels here. Defaulting it under the data volume
# makes the cache outlive the container and keeps the GB10/sm_121 voxelizer from
# recompiling (or failing to compile) on every fresh instance.
os.environ.setdefault("TRITON_CACHE_DIR", str(DATA_DIR / "triton-cache"))

HOST = os.environ.get("HI3D_HOST", "0.0.0.0")
PORT = int(os.environ.get("HI3D_PORT", "8080"))
MODEL_ID = os.environ.get("HI3D_MODEL", "hi3d-official/Hi3Dv1.0")
DINO_MODEL_ID = os.environ.get("HI3D_DINO_MODEL", "")
CLIP_MODEL_ID = os.environ.get("HI3D_CLIP_MODEL", "")
_BAKE_ROOT = os.environ.get("BAKE_ROOT")
WEIGHTS_MANIFEST = Path(_BAKE_ROOT) / "bake-manifest.json" if _BAKE_ROOT else None
COARSE_MODEL = os.environ.get("HI3D_COARSE_MODEL", "tencent/Hunyuan3D-2mini")
COARSE_SUBFOLDER = os.environ.get("HI3D_COARSE_SUBFOLDER", "hunyuan3d-dit-v2-mini-turbo")
DEVICE = os.environ.get("HI3D_DEVICE", "cuda")
REMOVE_BG = os.environ.get("HI3D_REMOVE_BACKGROUND", "1").lower() not in {"0", "false", "no"}
LOCAL_FILES_ONLY = os.environ.get("HI3D_LOCAL_FILES_ONLY", "0").lower() in {"1", "true", "yes"}
# One-shot Modal workers run against a seeded Volume and must never download
# weights on an H200: a missing manifest is an error, not a bake trigger.
WEIGHTS_REQUIRED = os.environ.get("HI3D_WEIGHTS_REQUIRED", "0").lower() in {"1", "true", "yes"}
SEQUENTIAL_OFFLOAD = os.environ.get("HI3D_SEQUENTIAL_CPU_OFFLOAD", "0").lower() in {"1", "true", "yes"}
FORCE_OFFLOAD = os.environ.get("HI3D_FORCE_SEQUENTIAL_CPU_OFFLOAD", "0").lower() in {"1", "true", "yes"}


def _log(message: str) -> None:
    print(f"[hi3d-api] {message}", flush=True)


FORCE_OFFLOAD = os.environ.get("HI3D_FORCE_SEQUENTIAL_CPU_OFFLOAD", "0").lower() in {"1", "true", "yes"}

# Shared secret the caller must present. Modefy generates one per rental and
# passes it in the container env, so a published port is not an open door.
API_TOKEN = (os.environ.get("HI3D_API_TOKEN") or "").strip()
# Fail closed: an unauthenticated API is the default only when someone opts in
# explicitly (local docker runs), never by forgetting to set the token.
ALLOW_NO_TOKEN = os.environ.get("HI3D_ALLOW_NO_TOKEN", "0").lower() in {"1", "true", "yes"}
# Bounds so one caller cannot fill the disk or monopolise the GPU.
MAX_ACTIVE_JOBS = int(os.environ.get("HI3D_MAX_ACTIVE_JOBS", "4") or 4)
MAX_DATA_BYTES = int(float(os.environ.get("HI3D_MAX_DATA_GB", "64") or 64) * 2**30)
# The data volume can be shared with the host, so keep a hard free-space reserve
# even when our own job dirs are small.
MIN_FREE_BYTES = int(float(os.environ.get("HI3D_MIN_FREE_GB", "5") or 5) * 2**30)
RATE_PER_MINUTE = int(os.environ.get("HI3D_RATE_PER_MIN", "30") or 30)
KEEP_JOBS = int(os.environ.get("HI3D_KEEP_JOBS", "20") or 20)
JOB_TTL_HOURS = float(os.environ.get("HI3D_JOB_TTL_H", "72") or 72)


def _token_ok(header: str | None) -> bool:
    """Constant-time check of the caller's Bearer token."""
    if not API_TOKEN:
        return ALLOW_NO_TOKEN
    if not header:
        return False
    return hmac.compare_digest(header.strip(), "Bearer " + API_TOKEN)


class _RateLimiter:
    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        if self.per_minute <= 0:
            return True
        now = time.time() if now is None else now
        with self._lock:
            window = [stamp for stamp in self._hits.get(key, []) if now - stamp < 60.0]
            if len(window) >= self.per_minute:
                self._hits[key] = window
                return False
            window.append(now)
            self._hits[key] = window
            return True


_rate = _RateLimiter(RATE_PER_MINUTE)


def _data_usage_bytes() -> int:
    """Bytes our job directories use, not the whole (shared) filesystem.

    Vast mounts a busy host volume at DATA_DIR, so ``disk_usage().used`` counts
    other tenants' data and rejected every job on a fresh container (78 GB
    'used' against a 64 GB limit while our own dir held 716 KB).
    """
    total = 0
    try:
        entries = list(DATA_DIR.iterdir())
    except OSError:
        return 0
    for path in entries:
        if path.name in {"triton-cache", "weights"}:
            continue
        try:
            for root, _dirs, files in os.walk(path):
                for name in files:
                    try:
                        total += os.path.getsize(os.path.join(root, name))
                    except OSError:
                        pass
        except OSError:
            continue
    return total


def _free_bytes() -> int:
    """Free space on the data volume, whatever else shares it."""
    try:
        return int(shutil.disk_usage(DATA_DIR).free)
    except OSError:
        return 0


def _prune_jobs(keep: int | None = None, ttl_hours: float | None = None) -> list[str]:
    """Delete old job dirs, never a queued/running job and never the Triton cache.

    The disk is fixed at creation and cannot be resized, so an unbounded job
    history eventually wedges the box. The Triton cache lives under the same
    volume and is the one directory that must survive: it is what keeps the
    GB10 voxelizer from recompiling on every start.
    """
    keep = KEEP_JOBS if keep is None else keep
    ttl_hours = JOB_TTL_HOURS if ttl_hours is None else ttl_hours
    now = time.time()
    with _jobs_lock:
        active = {job.id for job in _jobs.values() if job.status in {"queued", "running"}}
    try:
        entries = [p for p in DATA_DIR.iterdir() if p.is_dir() and p.name not in active and p.name not in {"triton-cache", "weights"}]
    except OSError:
        return []
    entries.sort(key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True)
    removed: list[str] = []
    for index, path in enumerate(entries):
        try:
            age_h = (now - path.stat().st_mtime) / 3600.0
        except OSError:
            continue
        if index < keep and age_h <= ttl_hours:
            continue
        shutil.rmtree(path, ignore_errors=True)
        removed.append(path.name)
        with _jobs_lock:
            _jobs.pop(path.name, None)
    if removed:
        _log(f"pruned {len(removed)} old job dirs: {', '.join(removed[:5])}")
    return removed


def _resolve_offload() -> bool:
    """Decide whether to install Accelerate sequential CPU offload.

    ``accelerate.cpu_offload`` hooks ``module.forward`` only; SPARC3D calls
    ``self.vae.decode(...)`` directly, so with offload enabled the VAE and the
    pure-PyTorch spconv shim silently run on the CPU (one core, GPU idle).  On a
    unified-memory GPU such as the NVIDIA GB10 the offload saves no memory at
    all, so a platform-supplied ``HI3D_SEQUENTIAL_CPU_OFFLOAD=1`` is ignored
    unless ``HI3D_FORCE_SEQUENTIAL_CPU_OFFLOAD=1`` is set.
    """
    if not SEQUENTIAL_OFFLOAD or FORCE_OFFLOAD:
        return SEQUENTIAL_OFFLOAD
    try:
        import torch

        if torch.cuda.is_available() and DEVICE.startswith("cuda"):
            name = torch.cuda.get_device_name(0)
            if "GB10" in name or "Grace" in name:
                _log(
                    f"ignoring HI3D_SEQUENTIAL_CPU_OFFLOAD=1: {name} has unified "
                    "memory, so offload only adds CPU work"
                )
                return False
    except Exception as exc:  # diagnostic only, never fatal
        _log(f"offload check failed ({exc}); keeping HI3D_SEQUENTIAL_CPU_OFFLOAD")
    return SEQUENTIAL_OFFLOAD


@dataclass
class Job:
    id: str
    status: str = "queued"
    progress: int = 0
    error: str | None = None
    glb_path: Path | None = None
    input_path: Path | None = None
    resolution: int = 1024
    num_inference_steps: int = 25
    seed: int = 0
    coarse_steps: int = 30
    coarse_octree: int = 256
    remove_bg: bool = REMOVE_BG
    target_faces: int = 0
    scheduler: str = "heun"
    fast_start: bool = False
    timings: dict[str, Any] | None = None
    prepare: bool = True
    prepare_faces: int = 0
    target_mm: float = 225.0
    prepare_report: dict[str, Any] | None = None
    created_at: float = field(default_factory=time.time)
    cancelled: bool = False


class _JobCancelled(Exception):
    pass


def _check_cancel(job_id: str) -> None:
    """Stop a job the caller gave up on instead of finishing it for nobody."""
    job = _get_job(job_id)
    if job and job.cancelled:
        raise _JobCancelled(f"job {job_id} cancelled by the caller")


_jobs: dict[str, Job] = {}
_jobs_lock = threading.Lock()
_queue: queue.Queue[str] = queue.Queue()
_coarse = None
_pipeline = None
_model_lock = threading.Lock()
_coarse_lock = threading.Lock()


def _job_dir(job_id: str) -> Path:
    path = DATA_DIR / job_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _set_job(job_id: str, **updates: Any) -> None:
    snapshot: Job | None = None
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return
        for key, value in updates.items():
            setattr(job, key, value)
        snapshot = Job(**job.__dict__)
    if snapshot is not None:
        _persist_job(snapshot)


def _all_jobs() -> list[Job]:
    with _jobs_lock:
        return [Job(**job.__dict__) for job in _jobs.values()]


def _get_job(job_id: str) -> Job | None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return None
        return Job(**job.__dict__)


def _job_record(job: Job) -> dict[str, Any]:
    """The job as JSON, with artifact paths kept as names inside the job dir."""
    data = {
        key: value
        for key, value in job.__dict__.items()
        if key not in {"glb_path", "input_path"}
    }
    data["glb"] = job.glb_path.name if job.glb_path else None
    data["input"] = job.input_path.name if job.input_path else None
    return data


def _persist_job(job: Job) -> None:
    """Write the job record beside its artifacts on the data volume.

    The container is stopped between Modefy jobs, so an in-memory-only record
    would vanish with it and a finished GLB on /data could never be matched back
    to the job that paid for it. Everything needed to re-attach lives here.
    """
    try:
        path = _job_dir(job.id) / "job.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_job_record(job), sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        _log(f"could not persist job {job.id}: {exc}")


def _load_jobs() -> None:
    """Recover job records after a container restart (stop/start, crash, eviction).

    A job interrupted mid-diffusion cannot continue, so it is marked
    ``interrupted`` and keeps whatever it wrote: a finished ``refined.glb`` stays
    downloadable, and the caller can resubmit under the same id.
    """
    try:
        entries = [p for p in DATA_DIR.iterdir() if p.is_dir()]
    except OSError:
        return
    for path in entries:
        try:
            raw = json.loads((path / "job.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict) or not raw.get("id"):
            continue
        allowed = set(Job.__dataclass_fields__) - {"glb_path", "input_path"}
        try:
            job = Job(**{k: v for k, v in raw.items() if k in allowed})
        except TypeError:
            continue
        glb = raw.get("glb")
        if glb and (path / str(glb)).exists():
            job.glb_path = path / str(glb)
        inp = raw.get("input")
        if inp and (path / str(inp)).exists():
            job.input_path = path / str(inp)
        if job.status in {"queued", "running"}:
            job.status = "interrupted"
            job.error = "The GPU container restarted before this job finished"
        with _jobs_lock:
            _jobs[job.id] = job
        _log(f"recovered job={job.id} status={job.status} output={bool(job.glb_path)}")


_load_jobs()


def _job_log(job_id: str, message: str) -> None:
    """Append a timestamped line to the job's log on the data volume.

    Container stdout disappears with the container, so a job killed by host
    eviction, the OOM killer or a GPU fault leaves nothing to diagnose. This
    file lives on ``/data`` beside ``refined.glb``, so it outlives the instance.
    """
    try:
        path = _job_dir(job_id) / "job.log"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {message}\n")
    except OSError:
        pass


_weights_lock = threading.Lock()


def _ensure_weights(job_id: str) -> None:
    """Fetch the model weights on the first job of a fresh instance.

    The image no longer bakes them, so this keeps the image small enough to pull
    reliably and still pays the 13 GB once per instance, into the persistent
    data volume. bake_weights.py prints a ``[bake] weights NN%`` line every 20%.
    """
    if WEIGHTS_REQUIRED and (WEIGHTS_MANIFEST is None or not WEIGHTS_MANIFEST.is_file()):
        manifest = str(WEIGHTS_MANIFEST) if WEIGHTS_MANIFEST else "(BAKE_ROOT is unset)"
        raise RuntimeError(
            f"HI3D_WEIGHTS_REQUIRED=1 and weight manifest {manifest} is missing; "
            "seed the persistent volume before running a job (no weight download on the GPU)"
        )
    if WEIGHTS_MANIFEST is None or WEIGHTS_MANIFEST.is_file():
        return
    with _weights_lock:
        if WEIGHTS_MANIFEST.is_file():
            return
        _log(f"weights: downloading models to {WEIGHTS_MANIFEST.parent}")
        _job_log(job_id, "weights: downloading model weights (first job on this instance)")
        process = subprocess.Popen(
            [sys.executable, "/app/bake_weights.py"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env={**os.environ, "BAKE_PROGRESS": "1"},
        )
        assert process.stdout is not None
        for line in process.stdout:
            line = line.rstrip()
            if not line:
                continue
            _log(line)
            if line.startswith("[bake]"):
                _job_log(job_id, line)
        code = process.wait()
        if code != 0:
            raise RuntimeError(f"weight download failed (exit {code})")
        _job_log(job_id, "weights: ready")


def _public_base(handler: BaseHTTPRequestHandler) -> str:
    forwarded_proto = handler.headers.get("X-Forwarded-Proto")
    forwarded_host = handler.headers.get("X-Forwarded-Host")
    proto = (forwarded_proto or "http").split(",")[0].strip()
    host = (forwarded_host or handler.headers.get("Host") or f"127.0.0.1:{PORT}").split(",")[0].strip()
    return f"{proto}://{host}"


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    msg = BytesParser(policy=email_default).parsebytes(
        b"Content-Type: " + content_type.encode("utf-8", "replace") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body
    )
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    if not msg.is_multipart():
        return fields, files
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename:
            files[name] = (filename, payload)
        else:
            charset = part.get_content_charset() or "utf-8"
            fields[name] = payload.decode(charset, "replace")
    return fields, files


def _load_coarse():
    global _coarse
    if _coarse is not None:
        return _coarse
    with _coarse_lock:
        if _coarse is not None:
            return _coarse
        from hy3dgen.shapegen import Hunyuan3DDiTFlowMatchingPipeline

        kwargs: dict[str, Any] = {
            "model_path": COARSE_MODEL,
            "subfolder": COARSE_SUBFOLDER,
            "use_safetensors": True,
            "device": DEVICE,
        }
        _coarse = Hunyuan3DDiTFlowMatchingPipeline.from_pretrained(**kwargs)
        return _coarse


def _harden_hf_snapshot(model_id: str) -> None:
    """Replace HuggingFace cache symlinks with hardlinks inside the snapshot.

    ``huggingface_hub`` builds a cached repo as ``blobs/<sha>`` files plus
    ``snapshots/<rev>/<path>`` symlinks into them. SPARC3D's loader treats any
    symlink it did not expect as tampering and refuses to load the model
    (``ValueError: model repository has an unexpected symlink``, raised by
    ``sparc3d/pipelines/loader.py::_validate_repository``). The cache layout is
    not negotiable through the Hub API, so each link becomes a hardlink to the
    same blob: identical bytes, no duplicated disk, no symlink to reject.
    """
    hub = Path(os.environ.get("HF_HOME", Path.home() / ".cache" / "huggingface")) / "hub"
    snapshots = hub / f"models--{model_id.replace('/', '--')}" / "snapshots"
    if not snapshots.is_dir():
        return
    replaced = 0
    for link in snapshots.rglob("*"):
        if not link.is_symlink():
            continue
        target = link.resolve()
        if not target.is_file():
            continue
        link.unlink()
        try:
            os.link(target, link)
        except OSError:
            shutil.copy2(target, link)
        replaced += 1
    if replaced:
        _log(f"hardened {replaced} cached model symlinks for {model_id}")


def _prepare_model_cache() -> None:
    """Make the cached weights loadable before SPARC3D validates the repository.

    SPARC3D downloads with ``snapshot_download`` and then validates the resolved
    directory, rejecting unexpected symlinks. HuggingFace always builds a snapshot
    from symlinks into ``blobs/``, so a fresh instance would fail on its first job
    while a warm cache passed. Fetching the snapshot here first and hardening the
    links before handing over keeps both cases working.
    """
    if Path(MODEL_ID).is_dir():
        return
    _harden_hf_snapshot(MODEL_ID)
    try:
        from huggingface_hub import snapshot_download

        snapshot_download(MODEL_ID, local_files_only=LOCAL_FILES_ONLY)
    except Exception as exc:
        _log(f"model prefetch skipped: {exc}")
    _harden_hf_snapshot(MODEL_ID)


class _LazyTransformer:
    def __init__(self, loader: Any):
        self._loader = loader
        self._model: Any = None
        self._device: Any = None
        self._lock = threading.Lock()

    def ensure(self) -> Any:
        if self._model is None:
            with self._lock:
                if self._model is None:
                    model = self._loader()
                    if self._device is not None and hasattr(model, "to"):
                        model = model.to(self._device)
                    self._model = model
                    self._loader = None
        return self._model

    def to(self, device: Any) -> "_LazyTransformer":
        self._device = device
        if self._model is not None:
            self._model.to(device)
        return self

    def eval(self) -> "_LazyTransformer":
        if self._model is not None:
            self._model.eval()
        return self

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        return self.ensure()(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self.ensure(), name)

    def __repr__(self) -> str:
        return f"_LazyTransformer(loaded={self._model is not None})"


def _materialize_transformer(transformer: Any) -> Any:
    ensure = getattr(transformer, "ensure", None)
    if callable(ensure):
        return ensure()
    return transformer


def _with_meta_lock(fn: Any) -> Any:
    lock = getattr(builtins, "_hi3d_meta_lock", None)
    if lock is None:
        lock = threading.RLock()
        builtins._hi3d_meta_lock = lock
    with lock:
        return fn()


def _prefetch_transformers(pipeline: Any, job: Job) -> None:
    loaders = []
    if not (job.fast_start and job.resolution >= 1024):
        loaders.append(lambda: _materialize_transformer(pipeline.transformer_512))
    if job.resolution >= 1024:
        loaders.append(lambda: pipeline.transformer_1024)
    if not loaders:
        return
    if len(loaders) == 1:
        loaders[0]()
        return
    if os.environ.get("HI3D_FAST_LOAD", "0").strip().lower() not in {"1", "true", "yes", "on"}:
        for loader in loaders:
            loader()
        return
    with ThreadPoolExecutor(max_workers=len(loaders)) as pool:
        futures = [pool.submit(loader) for loader in loaders]
        for future in futures:
            future.result()


def _load_pipeline():
    global _pipeline
    if _pipeline is not None:
        return _pipeline
    with _model_lock:
        if _pipeline is not None:
            return _pipeline
        from sparc3d import Sparc3DPipeline
        from sparc3d.pipelines import loader

        _prepare_model_cache()
        root = loader.resolve_model_directory(
            MODEL_ID,
            revision=None,
            cache_dir=None,
            local_files_only=LOCAL_FILES_ONLY,
            defer_transformer_1024=True,
        )
        offload = _resolve_offload()
        tasks: dict[str, Any] = {
            "vae": lambda: _with_meta_lock(lambda: loader.load_vae(root)),
            "conditioner": lambda: _with_meta_lock(
                lambda: loader.load_conditioner(
                    cache_dir=None,
                    local_files_only=LOCAL_FILES_ONLY,
                    dino_model_id=DINO_MODEL_ID or None,
                    clip_model_id=CLIP_MODEL_ID or None,
                )
            ),
            "scheduler": lambda: loader.load_scheduler(root),
        }
        if offload:
            tasks["transformer_512"] = lambda: loader.load_transformer(root, "transformer_512")
        components: dict[str, Any] = {}
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            futures = {name: pool.submit(task) for name, task in tasks.items()}
            for name, future in futures.items():
                components[name] = future.result()
        transformer_512 = components.get("transformer_512")
        if transformer_512 is None:
            transformer_512 = _LazyTransformer(
                lambda: loader.load_transformer(root, "transformer_512")
            )

        def load_1024() -> Any:
            return loader.load_deferred_transformer_1024(
                root,
                MODEL_ID,
                revision=None,
                cache_dir=None,
                local_files_only=LOCAL_FILES_ONLY,
            )

        _pipeline = Sparc3DPipeline(
            transformer_512=transformer_512,
            vae=components["vae"],
            conditioner=components["conditioner"],
            scheduler=components["scheduler"],
            transformer_1024_loader=load_1024,
        )
        if offload:
            _log("pipeline: sequential CPU offload ENABLED (slow path: VAE decode runs on CPU)")
            _pipeline.enable_sequential_cpu_offload(DEVICE)
        else:
            _log(f"pipeline: all components on {DEVICE} (no offload)")
            _pipeline.to(DEVICE)
        return _pipeline


def _generate_coarse(image, seed: int, steps: int = 30, octree_resolution: int = 256, timings: dict[str, Any] | None = None):
    import torch

    t_load = time.time()
    coarse = _load_coarse()
    _coarse_to(DEVICE)
    if timings is not None:
        timings["coarse_load_s"] = round(time.time() - t_load, 2)
    t_gen = time.time()
    result = coarse(
        image=image,
        num_inference_steps=steps,
        octree_resolution=octree_resolution,
        generator=torch.manual_seed(seed),
        output_type="trimesh",
    )[0]
    if timings is not None:
        timings["coarse_gen_s"] = round(time.time() - t_gen, 2)
    return result


_ORIGINAL_GENERATE_COARSE = _generate_coarse


def _keep_coarse_resident() -> bool:
    raw = os.environ.get("HI3D_KEEP_COARSE_RESIDENT")
    if raw is not None:
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    try:
        import torch

        if torch.cuda.is_available():
            return int(torch.cuda.get_device_properties(0).total_memory) >= 48 * 2**30
    except Exception:
        pass
    return False


def _instrument_pipeline(pipeline: Any, timings: dict[str, Any] | None) -> list[str]:
    if timings is None or os.environ.get("HI3D_PROFILE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return []
    profile_s = timings.setdefault("profile_s", {})
    profile_calls = timings.setdefault("profile_calls", {})
    wrapped: list[str] = []
    for name in (
        "_sample_latents",
        "_decode_latents",
        "_extract_mesh",
        "_adaptive_voxelize",
        "_postprocess_mesh",
    ):
        original = getattr(pipeline, name, None)
        if original is None or name in pipeline.__dict__:
            continue

        def make_wrapper(method_name: str, method: Any):
            def wrapper(*args: Any, **kwargs: Any):
                started = time.perf_counter()
                try:
                    return method(*args, **kwargs)
                finally:
                    elapsed = time.perf_counter() - started
                    profile_s[method_name] = round(profile_s.get(method_name, 0.0) + elapsed, 4)
                    profile_calls[method_name] = profile_calls.get(method_name, 0) + 1

            return wrapper

        setattr(pipeline, name, make_wrapper(name, original))
        wrapped.append(name)
    return wrapped


def _restore_pipeline(pipeline: Any, wrapped: list[str]) -> None:
    for name in wrapped:
        try:
            delattr(pipeline, name)
        except Exception:
            pass


def _coarse_to(device: str) -> None:
    """Move the coarse model onto ``device``; a no-op once it is already there.

    The coarse model is parked on the CPU while refinement owns the GPU, so it has
    to come back before the next coarse stage. Without the move-back that stage
    runs on the CPU instead: correct output, ~40x slower, GPU idle, which reads as
    a hung job.
    """
    if _coarse is None or not hasattr(_coarse, "to"):
        return
    _coarse.to(device)


def _coarse_off_gpu() -> None:
    """Park the coarse model on the CPU so refinement has the whole GPU."""
    if _coarse is None or not hasattr(_coarse, "to"):
        return
    _coarse.to("cpu")


class _SafeCompiledTransformer:
    """Opt-in compile wrapper with parity validation and eager fallback."""

    def __init__(self, model: Any):
        self._model = model
        self._compiled = None
        self._failed = False
        self._validated = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._model, name)

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        if self._failed:
            return self._model(*args, **kwargs)
        eager_output = None
        if not self._validated:
            eager_output = self._model(*args, **kwargs)
        try:
            if self._compiled is None:
                import torch

                torch._dynamo.config.capture_scalar_outputs = True
                mode = os.environ.get("HI3D_TORCH_COMPILE_MODE", "max-autotune-no-cudagraphs")
                dynamic = os.environ.get("HI3D_TORCH_COMPILE_DYNAMIC", "1").strip().lower() not in {"0", "false", "no"}
                self._compiled = torch.compile(self._model, mode=mode, dynamic=dynamic)
            output = self._compiled(*args, **kwargs)
            if eager_output is not None:
                ref = getattr(eager_output, "feats", eager_output)
                got = getattr(output, "feats", output)
                if hasattr(ref, "float") and hasattr(got, "float"):
                    diff = float((got.float() - ref.float()).abs().max())
                    scale = max(float(ref.float().abs().max()), 1e-6)
                    rel = diff / scale
                    if rel > 0.05:
                        self._failed = True
                        self._compiled = None
                        _log(f"torch.compile disabled after parity mismatch rel={rel:.4f}; using eager")
                        return eager_output
                self._validated = True
                _log("torch.compile validation passed")
            return output
        except Exception as exc:
            self._failed = True
            self._compiled = None
            _log(f"torch.compile fell back to eager: {type(exc).__name__}: {exc}")
            if eager_output is not None:
                return eager_output
            return self._model(*args, **kwargs)


def _maybe_fast_math(pipeline: Any, resolution: int, fast_start: bool = False) -> None:
    skip_512 = fast_start and resolution >= 1024
    if os.environ.get("HI3D_FP8", "0") == "1":
        try:
            if resolution >= 1024:
                _ = pipeline.transformer_1024
            from hi3d_fp8 import enable_fp8

            changed = 0
            if not skip_512 and not getattr(pipeline, "_fp8_wrapped_512", False):
                changed += enable_fp8(pipeline.transformer_512)
                pipeline._fp8_wrapped_512 = True
            if resolution >= 1024 and not getattr(pipeline, "_fp8_wrapped_1024", False):
                changed += enable_fp8(pipeline._transformer_1024)
                pipeline._fp8_wrapped_1024 = True
            if changed:
                _log(f"fp8: wrapped {changed} transformer linear layers")
        except Exception as exc:
            _log(f"fp8 disabled: {type(exc).__name__}: {exc}")
    if os.environ.get("HI3D_TORCH_COMPILE", "0") == "1":
        if not skip_512 and not getattr(pipeline, "_compiled_512", False):
            pipeline.transformer_512 = _SafeCompiledTransformer(pipeline.transformer_512)
            pipeline._compiled_512 = True
        if resolution >= 1024 and not getattr(pipeline, "_compiled_1024", False):
            _ = pipeline.transformer_1024
            pipeline._transformer_1024 = _SafeCompiledTransformer(pipeline._transformer_1024)
            pipeline._compiled_1024 = True
        _log("torch.compile wrapper enabled for transformer passes (eager fallback on error)")


def _compute_condition(pipeline: Any, image: Any) -> Any:
    from sparc3d.utils.image import prepare_image

    return pipeline.conditioner(prepare_image(image)).to(pipeline._device)


def _refine_from_condition(
    pipeline: Any,
    condition: Any,
    coarse_mesh: Any,
    resolution: int,
    steps: int,
    seed: int,
    start_res: int,
) -> Any:
    import torch
    from sparc3d.pipelines.sparc3d_pipeline import PASS_BUDGETS, STRUCTURE_RESOLUTIONS
    from sparc3d.sparcubes.postprocess import validate_mesh

    with torch.inference_mode():
        mesh0 = validate_mesh(coarse_mesh)
        idx = STRUCTURE_RESOLUTIONS.index(start_res)
        coords = pipeline._adaptive_voxelize(mesh0, start_res, PASS_BUDGETS[idx])
        generator = pipeline._resolve_generator(None, seed)
        return pipeline._run_refinement(
            condition,
            coords,
            structure_resolution=start_res,
            resolution=resolution,
            num_inference_steps=steps,
            generator=generator,
        )


def _run_startup_warmup() -> None:
    try:
        import warm_triton

        warm_triton.main()
    except Exception as exc:
        _log(f"startup warmup skipped: {type(exc).__name__}: {exc}")


def _refine(
    image,
    coarse_mesh,
    resolution: int,
    steps: int,
    seed: int,
    job_id: str,
    scheduler: str = "heun",
    fast_start: bool = False,
    timings: dict[str, Any] | None = None,
    condition: Any | None = None,
):
    pipeline = _load_pipeline()
    wrapped = _instrument_pipeline(pipeline, timings)
    _select_scheduler(pipeline, scheduler)
    _maybe_fast_math(pipeline, resolution, fast_start=fast_start)

    current_pass = [None, time.time()]
    pass_elapsed: list[float] = []

    def progress_cb(event: Any) -> None:
        try:
            passes = max(int(getattr(event, "num_passes", 1)), 1)
            total_steps = max(int(getattr(event, "num_inference_steps", 1)), 1)
            pass_idx = int(getattr(event, "pass_index", 0))
            step = int(getattr(event, "step", 0))
            frac = ((pass_idx * total_steps) + (step + 1)) / (passes * total_steps)
            pct = 30 + int(max(0.0, min(1.0, frac)) * 65)
        except Exception:
            pct = 50
            pass_idx = 0
        now = time.time()
        if pass_idx != current_pass[0]:
            if current_pass[0] is not None:
                pass_elapsed.append(round(now - current_pass[1], 2))
            current_pass[0] = pass_idx
            current_pass[1] = now
        _set_job(job_id, progress=min(95, max(30, pct)))
        _check_cancel(job_id)

    _set_job(job_id, progress=30)
    started = time.time()
    _log(
        f"refine start job={job_id} resolution={resolution} steps={steps} "
        f"scheduler={scheduler} fast_start={fast_start}"
    )
    # Sparc3DPipeline.__call__ has no progress_callback kwarg; the callback is
    # stored on the pipeline instance and invoked after every scheduler update.
    pipeline.progress_callback = progress_cb
    try:
        result = None
        if fast_start and resolution >= 1024:
            try:
                if condition is None:
                    condition = _compute_condition(pipeline, image)
                result = _refine_from_condition(
                    pipeline,
                    condition,
                    coarse_mesh,
                    resolution,
                    steps,
                    seed,
                    128,
                )
                _log(f"fast start: skipped the 512 pass job={job_id}")
            except Exception as exc:
                _log(f"fast start failed job={job_id} ({type(exc).__name__}: {exc}); running full ladder")
                result = None
        if result is None:
            if condition is not None:
                result = _refine_from_condition(
                    pipeline,
                    condition,
                    coarse_mesh,
                    resolution,
                    steps,
                    seed,
                    64,
                )
            else:
                result = pipeline(
                    image,
                    coarse_mesh,
                    resolution=resolution,
                    num_inference_steps=steps,
                    seed=seed,
                )
    finally:
        pipeline.progress_callback = None
        _restore_pipeline(pipeline, wrapped)
    elapsed = round(time.time() - started, 2)
    if current_pass[0] is not None:
        pass_elapsed.append(round(time.time() - current_pass[1], 2))
    if timings is not None:
        timings["refine_s"] = elapsed
        timings["passes_s"] = pass_elapsed
    _log(f"refine done job={job_id} in {elapsed:.1f}s passes={pass_elapsed}")
    return result


def _select_scheduler(pipeline: Any, name: str) -> str:
    """Swap the pipeline's integrator; Heun (order 2) costs two forward passes a step.

    The scheduler class is fixed by the baked model's scheduler_config.json, so a
    first-order Euler run is chosen by replacing the instance, keeping the
    configured schedule parameters. Unknown names keep the configured scheduler.
    """
    wanted = (name or "").strip().lower()
    current = type(getattr(pipeline, "scheduler", None)).__name__
    if not wanted or wanted in {"heun", "default"}:
        return current
    if wanted != "euler":
        _log(f"unknown scheduler {name!r}; keeping {current}")
        return current
    from sparc3d.schedulers.flow_match_euler import FlowMatchEulerScheduler

    if isinstance(pipeline.scheduler, FlowMatchEulerScheduler):
        return "FlowMatchEulerScheduler"
    try:
        euler = FlowMatchEulerScheduler(
            num_inference_steps=pipeline.scheduler.num_inference_steps,
            sigma_min=pipeline.scheduler.sigma_min,
            time_rescale_factor=pipeline.scheduler.time_rescale_factor,
        )
        pipeline.scheduler = euler
        _log(f"scheduler: {type(pipeline.scheduler).__name__} (was {current})")
        return "FlowMatchEulerScheduler"
    except Exception as exc:
        _log(f"scheduler swap to euler failed ({exc}); keeping {current}")
        return current


def job_from_settings(job_id: str, input_path: Path, settings: dict[str, Any] | None = None) -> Job:
    """Build a Job from the JSON settings the Modal runner passes on the CLI."""
    raw = settings or {}

    def _int(name: str, default: int, low: int, high: int) -> int:
        try:
            value = int(raw.get(name, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def _float(name: str, default: float, low: float, high: float) -> float:
        try:
            value = float(raw.get(name, default))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))

    def _flag(name: str, default: bool) -> bool:
        value = raw.get(name, default)
        if isinstance(value, str):
            return value.strip().lower() not in {"0", "false", "no", ""}
        return bool(value)

    resolution = _int("resolution", 1024, 0, 100000)
    if resolution not in {512, 1024, 1536}:
        resolution = 1024
    scheduler = str(raw.get("scheduler") or "heun").strip().lower()
    if scheduler not in {"heun", "euler"}:
        scheduler = "heun"
    return Job(
        id=job_id,
        status="queued",
        input_path=Path(input_path),
        resolution=resolution,
        num_inference_steps=_int("num_inference_steps", 25, 1, 200),
        seed=_int("seed", 0, -(2**63), 2**63 - 1),
        coarse_steps=_int("coarse_steps", 30, 1, 80),
        coarse_octree=_int("coarse_octree", 256, 64, 512),
        remove_bg=_flag("remove_bg", REMOVE_BG),
        target_faces=_int("target_faces", 0, 0, 5_000_000),
        scheduler=scheduler,
        fast_start=_flag("fast_start", False),
        prepare=_flag("prepare", True),
        prepare_faces=_int("prepare_faces", 0, 0, 5_000_000),
        target_mm=_float("target_mm", 225.0, 20.0, 300.0),
    )


def run_one_job(job: Job, output_path: Path | None = None) -> Job:
    one_shot = os.environ.get("HI3D_ONE_SHOT", "0").strip().lower() in {"1", "true", "yes", "on"}
    """Run one Hi3D job through coarse, refine and print prep, exporting a GLB.

    Shared by the long-lived HTTP server worker and the one-shot Modal worker
    (docker-hi3d/modal_job.py), so both take the same path. Progress and errors
    are recorded on the Job's persisted record; returns the final snapshot.
    """
    job_id = job.id
    if not job.input_path:
        _set_job(job_id, status="failed", error="missing input")
        return _get_job(job_id) or job
    if job.cancelled:
        _set_job(job_id, status="cancelled", error=None)
        _job_log(job_id, "cancelled before start")
        return _get_job(job_id) or job
    try:
        from PIL import Image

        _set_job(job_id, status="running", progress=5, error=None)
        timings: dict[str, Any] = {}
        job.timings = timings
        t_weights = time.time()
        _ensure_weights(job_id)
        timings["weights_s"] = round(time.time() - t_weights, 2)
        prefetch_error: list[str] = []
        load_timings: dict[str, float] = {}
        warmup_enabled = os.environ.get("HI3D_JOB_WARMUP", "0").strip().lower() in {"1", "true", "yes", "on"}
        warmup_started = time.time()
        warmup_thread = None
        if warmup_enabled:
            warmup_thread = threading.Thread(
                target=_run_startup_warmup, daemon=True, name="hi3d-startup-warmup"
            )
            warmup_thread.start()

        def _prefetch_pipeline() -> None:
            t0 = time.time()
            try:
                pipeline_obj = _load_pipeline()
                _prefetch_transformers(pipeline_obj, job)
            except Exception as exc:
                prefetch_error.append(f"pipeline: {type(exc).__name__}: {exc}")
            finally:
                load_timings["pipeline_load_s"] = round(time.time() - t0, 2)

        def _prefetch_coarse() -> None:
            t0 = time.time()
            try:
                _load_coarse()
            except Exception as exc:
                prefetch_error.append(f"coarse: {type(exc).__name__}: {exc}")
            finally:
                load_timings["coarse_prefetch_s"] = round(time.time() - t0, 2)

        prefetch_period = time.time()
        prefetch_pipeline = threading.Thread(
            target=_prefetch_pipeline, daemon=True, name="hi3d-prefetch-pipeline"
        )
        prefetch_coarse = threading.Thread(
            target=_prefetch_coarse, daemon=True, name="hi3d-prefetch-coarse"
        )
        coarse_prefetch_enabled = _generate_coarse is _ORIGINAL_GENERATE_COARSE
        prefetch_pipeline.start()
        if coarse_prefetch_enabled:
            prefetch_coarse.start()
        image = Image.open(job.input_path).convert("RGBA")
        if job.remove_bg:
            from sparc3d.utils.image import remove_background

            t0 = time.time()
            image = remove_background(image)
            timings["matte_s"] = round(time.time() - t0, 2)
            _log(f"matte done job={job_id} in {time.time() - t0:.1f}s")
        _set_job(job_id, progress=10)
        _job_log(job_id, f"start resolution={job.resolution} steps={job.num_inference_steps} "
                          f"coarse_steps={job.coarse_steps} coarse_octree={job.coarse_octree} "
                          f"remove_bg={job.remove_bg} target_faces={job.target_faces} seed={job.seed} "
                          f"scheduler={job.scheduler} fast_start={job.fast_start} prepare={job.prepare}")
        condition_result: dict[str, Any] = {}
        condition_thread = None
        condition_started = time.time()
        overlap_enabled = os.environ.get("HI3D_JOB_OVERLAP", "1").strip().lower() not in {"0", "false", "no", "off"}
        if overlap_enabled:
            def _prefetch_condition() -> None:
                try:
                    if _resolve_offload():
                        condition_result["skipped"] = True
                        return
                    condition_result["value"] = _compute_condition(_load_pipeline(), image)
                except Exception as exc:
                    condition_result["error"] = f"{type(exc).__name__}: {exc}"
                finally:
                    condition_result["s"] = round(time.time() - condition_started, 2)

            condition_thread = threading.Thread(
                target=_prefetch_condition, daemon=True, name="hi3d-prefetch-condition"
            )
            condition_thread.start()
        t0 = time.time()
        coarse_mesh = _generate_coarse(
            image, job.seed, steps=job.coarse_steps, octree_resolution=job.coarse_octree, timings=timings
        )
        timings["coarse_s"] = round(time.time() - t0, 2)
        _log(
            f"coarse done job={job_id} in {time.time() - t0:.1f}s "
            f"faces={len(getattr(coarse_mesh, 'faces', []))}"
        )
        _job_log(job_id, f"coarse: done faces={len(getattr(coarse_mesh, 'faces', []))} in {time.time() - t0:.1f}s")
        _set_job(job_id, progress=30)
        prefetch_pipeline.join()
        if coarse_prefetch_enabled:
            prefetch_coarse.join()
        timings["prefetch_wait_s"] = round(time.time() - prefetch_period, 2)
        timings.update(load_timings)
        if prefetch_error:
            _log(f"model prefetch error: {prefetch_error[0]}")
        if condition_thread is not None:
            condition_thread.join()
            if "s" in condition_result:
                timings["condition_precompute_s"] = condition_result["s"]
            if "error" in condition_result:
                _log(f"condition precompute failed: {condition_result['error']}")
        if warmup_thread is not None:
            warmup_thread.join()
            timings["startup_warmup_s"] = round(time.time() - warmup_started, 2)
        keep_resident = _keep_coarse_resident()
        timings["coarse_resident"] = keep_resident
        if not keep_resident:
            _coarse_off_gpu()
        try:
            result = _refine(
                image,
                coarse_mesh,
                job.resolution,
                job.num_inference_steps,
                job.seed,
                job_id,
                job.scheduler,
                fast_start=job.fast_start,
                timings=timings,
                condition=condition_result.get("value"),
            )
            _job_log(job_id, "refine: done")
        finally:
            if not keep_resident and not one_shot:
                try:
                    _coarse_to(DEVICE)
                except Exception as exc:
                    _log(f"could not restore coarse model to {DEVICE}: {exc}")
        mesh = result.mesh
        if job.target_faces and len(mesh.faces) > job.target_faces:
            from sparc3d.sparcubes.postprocess import postprocess_mesh

            mesh = postprocess_mesh(mesh, target_face_count=job.target_faces)
        if job.prepare:
            t0 = time.time()
            try:
                import postprocess as print_prep

                mesh, report = print_prep.prepare(mesh, job.prepare_faces or job.target_faces, job.target_mm)
                timings["prepare_s"] = round(time.time() - t0, 2)
                _set_job(job_id, prepare_report=report)
                _job_log(job_id, "prepare: " + json.dumps(report, sort_keys=True))
                _log(f"prepare done job={job_id} in {time.time() - t0:.1f}s {report}")
            except Exception as exc:
                # Print prep is an optimisation; the host still repairs what it gets.
                _set_job(job_id, prepare_report={"error": f"{type(exc).__name__}: {exc}"})
                _job_log(job_id, f"prepare skipped: {type(exc).__name__}: {exc}")
                _log(f"prepare skipped job={job_id}: {exc}")
        glb_path = output_path or (_job_dir(job_id) / "refined.glb")
        glb_path.parent.mkdir(parents=True, exist_ok=True)
        t_export = time.time()
        mesh.export(str(glb_path))
        timings["export_s"] = round(time.time() - t_export, 2)
        job.timings = timings
        _job_log(job_id, "timings: " + json.dumps(timings, sort_keys=True))
        _log(
            f"export done job={job_id} faces={len(getattr(mesh, 'faces', []))} "
            f"verts={len(getattr(mesh, 'vertices', []))} "
            f"bytes={glb_path.stat().st_size if glb_path.exists() else 0}"
        )
        _set_job(job_id, status="done", progress=100, glb_path=glb_path, error=None)
        _job_log(job_id, f"done glb={glb_path.name} bytes={glb_path.stat().st_size} faces={len(mesh.faces)}")
    except _JobCancelled:
        _set_job(job_id, status="cancelled", error=None)
        _job_log(job_id, "cancelled")
    except Exception as exc:
        _set_job(job_id, status="failed", error=f"{type(exc).__name__}: {exc}", progress=min(job.progress, 99))
        _job_log(job_id, f"failed {type(exc).__name__}: {exc}")
        traceback.print_exc()
    return _get_job(job_id) or job


def _process_job(job_id: str) -> None:
    job = _get_job(job_id)
    if not job:
        return
    run_one_job(job)


def _worker() -> None:
    while True:
        job_id = _queue.get()
        try:
            _process_job(job_id)
        finally:
            _queue.task_done()
            try:
                _prune_jobs()
            except Exception as exc:  # pruning must never kill the worker
                _log(f"prune failed: {exc}")


_worker_thread = threading.Thread(target=_worker, daemon=True, name="hi3d-worker")
_worker_thread_started = False
_worker_start_lock = threading.Lock()


def ensure_worker_started() -> None:
    global _worker_thread_started
    with _worker_start_lock:
        if _worker_thread_started:
            return
        _worker_thread.start()
        _worker_thread_started = True


class Handler(BaseHTTPRequestHandler):
    server_version = "Hi3DAPI/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[hi3d-api] {self.address_string()} {fmt % args}")

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length", "0") or "0")
        return self.rfile.read(length) if length > 0 else b""

    def _authorized(self) -> bool:
        if _token_ok(self.headers.get("Authorization")):
            return True
        self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized"})
        return False

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "model": MODEL_ID})
            return
        if not self._authorized():
            return
        if path == "/jobs":
            # Lets the host reconcile every artifact on this disk against the jobs
            # it believes are running, so nothing is left orphaned.
            self._send_json(
                HTTPStatus.OK,
                {
                    "jobs": [
                        {
                            "id": job.id,
                            "status": job.status,
                            "progress": job.progress,
                            "created_at": job.created_at,
                            "has_output": bool(job.glb_path and job.glb_path.exists()),
                        }
                        for job in _all_jobs()
                    ]
                },
            )
            return
        if path.startswith("/jobs/") and path.endswith("/output"):
            job_id = path[len("/jobs/") : -len("/output")]
            job = _get_job(job_id)
            if not job:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            if job.status != "done" or not job.glb_path or not job.glb_path.exists():
                self._send_json(HTTPStatus.CONFLICT, {"error": "output not ready", "status": job.status})
                return
            data = job.glb_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "model/gltf-binary")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'attachment; filename="{job.id}.glb"')
            self.end_headers()
            self.wfile.write(data)
            return
        if path.startswith("/jobs/"):
            job_id = path[len("/jobs/") :]
            job = _get_job(job_id)
            if not job:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            payload = {
                "id": job.id,
                "status": job.status,
                "progress": job.progress,
                "error": job.error,
                "glb_url": f"{_public_base(self)}/jobs/{job.id}/output" if job.status == "done" else None,
                "prepare": job.prepare_report,
                "scheduler": job.scheduler,
            }
            self._send_json(HTTPStatus.OK, payload)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if not self._authorized():
            return
        if path.startswith("/jobs/") and path.endswith("/cancel"):
            job_id = path[len("/jobs/") : -len("/cancel")]
            if not _get_job(job_id):
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
                return
            _set_job(job_id, cancelled=True)
            _job_log(job_id, "cancel requested by the caller")
            _log(f"cancel requested job={job_id}")
            self._send_json(HTTPStatus.OK, {"id": job_id, "cancelled": True})
            return
        if path != "/jobs":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
            return
        if not _rate.allow(self.client_address[0]):
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": f"more than {RATE_PER_MINUTE} submissions per minute"},
            )
            return
        active_jobs = [job for job in _all_jobs() if job.status in {"queued", "running"}]
        if len(active_jobs) >= MAX_ACTIVE_JOBS:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {"error": f"{len(active_jobs)} jobs already queued or running", "active": len(active_jobs)},
            )
            return
        used = _data_usage_bytes()
        if used > MAX_DATA_BYTES:
            self._send_json(
                HTTPStatus.INSUFFICIENT_STORAGE,
                {"error": f"data volume is full ({used / 2**30:.1f} GB used)"},
            )
            return
        free = _free_bytes()
        if free < MIN_FREE_BYTES:
            self._send_json(
                HTTPStatus.INSUFFICIENT_STORAGE,
                {"error": f"data volume is full ({free / 2**30:.1f} GB free)"},
            )
            return
        content_type = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in content_type:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "multipart/form-data required"})
            return
        body = self._read_body()
        try:
            fields, files = _parse_multipart(content_type, body)
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"invalid multipart: {exc}"})
            return
        image = files.get("image")
        if not image or not image[1]:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "image file is required"})
            return
        try:
            resolution = int(fields.get("resolution", "1024"))
        except ValueError:
            resolution = 1024
        if resolution not in {512, 1024, 1536}:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "resolution must be 512, 1024, or 1536"})
            return
        try:
            steps = int(fields.get("num_inference_steps", "25"))
        except ValueError:
            steps = 25
        steps = max(1, min(200, steps))
        try:
            seed = int(fields.get("seed", "0"))
        except ValueError:
            seed = 0
        try:
            coarse_steps = int(fields.get("coarse_steps", "30"))
        except ValueError:
            coarse_steps = 30
        coarse_steps = max(1, min(80, coarse_steps))
        try:
            coarse_octree = int(fields.get("coarse_octree", "256"))
        except ValueError:
            coarse_octree = 256
        coarse_octree = max(64, min(512, coarse_octree))
        remove_bg = fields.get("remove_bg", "1" if REMOVE_BG else "0").strip().lower() not in {
            "0",
            "false",
            "no",
        }
        try:
            target_faces = int(fields.get("target_faces", "0"))
        except ValueError:
            target_faces = 0
        target_faces = max(0, min(5_000_000, target_faces))
        scheduler = (fields.get("scheduler", "heun") or "heun").strip().lower()
        if scheduler not in {"heun", "euler"}:
            scheduler = "heun"
        prepare = fields.get("prepare", "1").strip().lower() not in {"0", "false", "no"}
        try:
            prepare_faces = int(fields.get("prepare_faces", "0"))
        except ValueError:
            prepare_faces = 0
        prepare_faces = max(0, min(5_000_000, prepare_faces))
        try:
            target_mm = float(fields.get("target_mm", "225"))
        except ValueError:
            target_mm = 225.0
        target_mm = max(20.0, min(300.0, target_mm))

        # The caller's job id is used verbatim when it is safe, so the GPU job and
        # the Modefy job that paid for it share one identity across a restart.
        client_id = (fields.get("job_id") or "").strip()
        if client_id and not re.fullmatch(r"[A-Za-z0-9._-]{1,80}", client_id):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "job_id must match [A-Za-z0-9._-]{1,80}"},
            )
            return
        if client_id:
            existing = _get_job(client_id)
            if existing and existing.status == "done" and existing.glb_path and existing.glb_path.exists():
                # Re-attach: the work is already on this disk, so never spend the
                # GPU (or the download) on it twice.
                _log(f"re-attach job={client_id} status=done")
                self._send_json(HTTPStatus.OK, {"id": client_id, "status": "done", "existing": True})
                return
            if existing and existing.status in {"queued", "running"}:
                _log(f"re-attach job={client_id} status={existing.status}")
                self._send_json(HTTPStatus.OK, {"id": client_id, "status": existing.status, "existing": True})
                return
            if existing:
                _job_log(client_id, f"resubmitted after status={existing.status}")
        job_id = client_id or uuid.uuid4().hex[:12]
        job_dir = _job_dir(job_id)
        filename = image[0] or "input.png"
        suffix = Path(filename).suffix or ".png"
        input_path = job_dir / f"input{suffix}"
        input_path.write_bytes(image[1])
        job = Job(
            id=job_id,
            status="queued",
            progress=0,
            input_path=input_path,
            resolution=resolution,
            num_inference_steps=steps,
            seed=seed,
            coarse_steps=coarse_steps,
            coarse_octree=coarse_octree,
            remove_bg=remove_bg,
            target_faces=target_faces,
            scheduler=scheduler,
            prepare=prepare,
            prepare_faces=prepare_faces,
            target_mm=target_mm,
        )
        with _jobs_lock:
            _jobs[job_id] = job
        _persist_job(job)
        ensure_worker_started()
        _queue.put(job_id)
        self._send_json(HTTPStatus.OK, {"id": job_id})


def serve() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if API_TOKEN:
        _log("auth: bearer token required")
    elif ALLOW_NO_TOKEN:
        _log("auth: DISABLED by HI3D_ALLOW_NO_TOKEN")
    else:
        _log("auth: no HI3D_API_TOKEN, so every request except /health is rejected")
    try:
        _prune_jobs()
    except Exception as exc:
        _log(f"prune at startup failed: {exc}")
    ensure_worker_started()
    try:
        import torch

        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            _log(
                f"device={props.name} cc={props.major}.{props.minor} "
                f"torch={torch.__version__} cuda={torch.version.cuda} "
                f"vram={props.total_memory / 2**30:.1f}GiB"
            )
        else:
            _log("no CUDA device visible")
    except Exception as exc:
        _log(f"device probe failed: {exc}")
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    _log(f"listening on http://{HOST}:{PORT} model={MODEL_ID} data={DATA_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    serve()
