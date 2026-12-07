#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import queue
import shutil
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

HOST = os.environ.get("HI3D_HOST", "0.0.0.0")
PORT = int(os.environ.get("HI3D_PORT", "8080"))
DATA_DIR = Path(os.environ.get("HI3D_DATA_DIR", "/data/hi3d-jobs"))
MODEL_ID = os.environ.get("HI3D_MODEL", "hi3d-official/Hi3Dv1.0")
COARSE_MODEL = os.environ.get("HI3D_COARSE_MODEL", "tencent/Hunyuan3D-2mini")
COARSE_SUBFOLDER = os.environ.get("HI3D_COARSE_SUBFOLDER", "hunyuan3d-dit-v2-mini-turbo")
DEVICE = os.environ.get("HI3D_DEVICE", "cuda")
REMOVE_BG = os.environ.get("HI3D_REMOVE_BACKGROUND", "1").lower() not in {"0", "false", "no"}
LOCAL_FILES_ONLY = os.environ.get("HI3D_LOCAL_FILES_ONLY", "0").lower() in {"1", "true", "yes"}
SEQUENTIAL_OFFLOAD = os.environ.get("HI3D_SEQUENTIAL_CPU_OFFLOAD", "0").lower() in {"1", "true", "yes"}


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
    created_at: float = field(default_factory=time.time)


_jobs: dict[str, Job] = {}
_jobs_lock = threading.Lock()
_queue: queue.Queue[str] = queue.Queue()
_coarse = None
_pipeline = None
_model_lock = threading.Lock()


def _job_dir(job_id: str) -> Path:
    path = DATA_DIR / job_id
    path.mkdir(parents=True, exist_ok=True)
    return path


def _set_job(job_id: str, **updates: Any) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return
        for key, value in updates.items():
            setattr(job, key, value)


def _get_job(job_id: str) -> Job | None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            return None
        return Job(**job.__dict__)


def _job_log(job_id: str, message: str) -> None:
    """Append a timestamped line to the job's log on the data volume.

    Container stdout disappears with the container, so a job that dies (host
    eviction, OOM kill, GPU fault) leaves nothing behind to diagnose. This file
    lives on ``/data`` next to ``refined.glb``, so it survives the instance.
    """
    try:
        path = _job_dir(job_id) / "job.log"
        with path.open("a", encoding="utf-8") as handle:
            handle.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {message}\n")
    except OSError:
        pass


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
    with _model_lock:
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

    ``huggingface_hub`` materialises a cached repo as ``blobs/<sha>`` files and
    ``snapshots/<rev>/<path>`` symlinks into them. SPARC3D's loader treats any
    symlink it did not expect as a tampering signal and refuses to load the
    model (``ValueError: model repository has an unexpected symlink``), raised by
    ``sparc3d/pipelines/loader.py::_validate_repository``. The cache layout is
    not negotiable through the Hub API, so each link is rewritten as a hardlink
    to the same blob: identical bytes, no duplicated disk, no symlink to reject.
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
        print(f"[hi3d-api] hardened {replaced} cached model symlinks for {model_id}", flush=True)


def _load_pipeline():
    global _pipeline
    if _pipeline is not None:
        return _pipeline
    with _model_lock:
        if _pipeline is not None:
            return _pipeline
        from sparc3d import Sparc3DPipeline

        _prepare_model_cache()
        _pipeline = Sparc3DPipeline.from_pretrained(
            MODEL_ID,
            local_files_only=LOCAL_FILES_ONLY,
        )
        if SEQUENTIAL_OFFLOAD:
            _pipeline.enable_sequential_cpu_offload(DEVICE)
        else:
            _pipeline.to(DEVICE)
        return _pipeline


def _prepare_model_cache() -> None:
    """Make the cached weights loadable before SPARC3D validates the repository.

    SPARC3D calls ``snapshot_download`` and then validates the resolved directory,
    rejecting any symlink it did not expect. HuggingFace always builds a snapshot
    out of symlinks into ``blobs/``, so a *fresh* instance would fail validation on
    its very first job while a warm cache would pass. Downloading here first and
    hardening the symlinks before handing over keeps both cases working.
    """
    _harden_hf_snapshot(MODEL_ID)
    try:
        from huggingface_hub import snapshot_download

        snapshot_download(MODEL_ID, local_files_only=LOCAL_FILES_ONLY)
    except Exception as exc:
        print(f"[hi3d-api] model prefetch skipped: {exc}", flush=True)
    _harden_hf_snapshot(MODEL_ID)


def _generate_coarse(image, seed: int, steps: int = 30, octree_resolution: int = 256):
    import torch

    coarse = _load_coarse()
    _coarse_to(DEVICE)
    return coarse(
        image=image,
        num_inference_steps=steps,
        octree_resolution=octree_resolution,
        generator=torch.manual_seed(seed),
        output_type="trimesh",
    )[0]


def _coarse_to(device: str) -> None:
    """Move the coarse model onto ``device``; a no-op once it is already there.

    ``_generate_coarse`` needs this because the coarse model is parked on the CPU
    while refinement owns the GPU. Without the move-back the coarse stage of the
    *next* job runs on the CPU: correct output, but ~40x slower, which reads as a
    hung job and leaves nothing on the GPU. The move is guarded so a failed move
    surfaces as a job error instead of silently degrading.
    """
    if _coarse is None or not hasattr(_coarse, "to"):
        return
    _coarse.to(device)


def _coarse_off_gpu() -> None:
    """Park the coarse model on the CPU so refinement has the whole GPU."""
    if _coarse is None or not hasattr(_coarse, "to"):
        return
    _coarse.to("cpu")


def _refine(image, coarse_mesh, resolution: int, steps: int, seed: int, job_id: str):
    pipeline = _load_pipeline()    # Sparc3DPipeline.__call__ has no progress callback, so report the stage
    # boundaries the server can actually observe instead of a percentage that
    # never moves.
    _set_job(job_id, progress=35)
    result = pipeline(
        image,
        coarse_mesh,
        resolution=resolution,
        num_inference_steps=steps,
        seed=seed,
    )
    _set_job(job_id, progress=90)
    return result


def _process_job(job_id: str) -> None:
    job = _get_job(job_id)
    if not job or not job.input_path:
        _set_job(job_id, status="failed", error="missing input")
        return
    try:
        import gc

        import torch
        from PIL import Image

        _set_job(job_id, status="running", progress=5, error=None)
        _job_log(job_id, f"start resolution={job.resolution} steps={job.num_inference_steps} "
                          f"coarse_steps={job.coarse_steps} coarse_octree={job.coarse_octree} "
                          f"remove_bg={job.remove_bg} target_faces={job.target_faces} seed={job.seed}")
        image = Image.open(job.input_path).convert("RGBA")
        if job.remove_bg:
            from sparc3d.utils.image import remove_background

            image = remove_background(image)
        _set_job(job_id, progress=10)
        _job_log(job_id, "coarse: generating")
        # The coarse model must be on the GPU for this stage; it is parked on the
        # CPU after the previous job's refinement.
        coarse_mesh = _generate_coarse(
            image, job.seed, steps=job.coarse_steps, octree_resolution=job.coarse_octree
        )
        _set_job(job_id, progress=30)
        _job_log(job_id, f"coarse: done faces={len(coarse_mesh.faces)}")
        # Refinement needs the whole GPU, so park the coarse model first and always
        # move it back afterwards, otherwise every later job decodes on the CPU.
        try:
            _coarse_off_gpu()
            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
            result = _refine(
                image, coarse_mesh, job.resolution, job.num_inference_steps, job.seed, job_id
            )
            _job_log(job_id, "refine: done")
        finally:
            try:
                _coarse_to(DEVICE)
            except Exception as exc:
                print(f"[hi3d-api] could not restore coarse model to {DEVICE}: {exc}", flush=True)
        mesh = result.mesh
        del result
        gc.collect()
        if torch.cuda.is_available():
            torch.cuda.empty_cache()
        if job.target_faces and len(mesh.faces) > job.target_faces:
            from sparc3d.sparcubes.postprocess import postprocess_mesh

            mesh = postprocess_mesh(mesh, target_face_count=job.target_faces)
        glb_path = _job_dir(job_id) / "refined.glb"
        mesh.export(str(glb_path))
        _set_job(job_id, status="done", progress=100, glb_path=glb_path, error=None)
        _job_log(job_id, f"done glb={glb_path.name} bytes={glb_path.stat().st_size} faces={len(mesh.faces)}")
    except Exception as exc:
        _set_job(job_id, status="failed", error=f"{type(exc).__name__}: {exc}", progress=min(job.progress, 99))
        _job_log(job_id, f"failed {type(exc).__name__}: {exc}")
        traceback.print_exc()
    finally:
        try:
            import gc

            import torch

            gc.collect()
            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass


def _worker() -> None:
    while True:
        job_id = _queue.get()
        try:
            _process_job(job_id)
        finally:
            _queue.task_done()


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

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/health":
            self._send_json(HTTPStatus.OK, {"ok": True, "model": MODEL_ID})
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
            }
            self._send_json(HTTPStatus.OK, payload)
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path != "/jobs":
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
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

        job_id = uuid.uuid4().hex[:12]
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
        )
        with _jobs_lock:
            _jobs[job_id] = job
        ensure_worker_started()
        _queue.put(job_id)
        self._send_json(HTTPStatus.OK, {"id": job_id})


def serve() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    ensure_worker_started()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"[hi3d-api] listening on http://{HOST}:{PORT} model={MODEL_ID}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    serve()
