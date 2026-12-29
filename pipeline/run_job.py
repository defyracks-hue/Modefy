#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "pipeline", "shim"))
sys.path.insert(0, os.path.join(ROOT, "TripoSR"))

import numpy as np
import trimesh
from PIL import Image

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except Exception:
    pass

WEIGHTS = os.path.join(ROOT, "weights")
RESOLUTIONS = {"draft": 96, "balanced": 128, "fine": 160, "high": 256}
PRINT_TARGET_FACES = 300000
# Hi3D refines to ~2M faces at 1536. The ceiling is how many triangles the print
# export may keep; raise MODEFY_HI3D_FACE_CEILING to keep more of the model's output.
HI3D_FACE_CEILING_DEFAULT = 300_000
# trimesh's winding traversal costs ~0.4 ms per face (measured 15.5 min on the
# 2M-face refinement of job mxf502f8wv5uf), so it only runs on a small mesh.
WINDING_TRAVERSAL_FACE_LIMIT = 100_000


def hi3d_face_ceiling() -> int:
    """The most triangles a Hi3D job may keep (env: MODEFY_HI3D_FACE_CEILING)."""
    try:
        value = int(float(os.environ.get("MODEFY_HI3D_FACE_CEILING") or HI3D_FACE_CEILING_DEFAULT))
    except (TypeError, ValueError):
        value = HI3D_FACE_CEILING_DEFAULT
    return max(1, value)
HUNYUAN_PRESETS = {
    "draft": {"steps": 30, "octree_resolution": 256, "max_faces": 40000},
    "balanced": {"steps": 40, "octree_resolution": 320, "max_faces": 100000},
    "fine": {"steps": 50, "octree_resolution": 384, "max_faces": 150000},
    "high": {"steps": 50, "octree_resolution": 384, "max_faces": 300000},
    "portrait": {"steps": 50, "octree_resolution": 384, "max_faces": 200000},
}
PORTRAIT_TEXTURE_VIEWS = 8
PORTRAIT_TEXTURE_RESOLUTION = 1024
HI3D_PRESETS = {"draft": 512, "balanced": 1024, "fine": 1536, "high": 1536, "portrait": 1024}
HI3D_FACE_DEFAULT = 0  # 0 = keep Hi3D's own per-resolution face target
# Pool mode leases the GPU (URL + per-instance token) from the local GPU pool
# daemon instead of renting through the legacy single-instance Vast path. It is
# the documented default; set HI3D_GPU_POOL=0 to fall back to vast_hi3d. Leases
# are kept alive with a heartbeat, 30 s apart (HI3D_GPU_HEARTBEAT_SECONDS tunes
# it for tests or a tighter cap).
GPU_HEARTBEAT_SECONDS_DEFAULT = 30.0

# One explicit Hi3D GPU provider contract shared with server.ts. An explicit
# HI3D_GPU_BACKEND wins; unset keeps the historic precedence (static when
# HI3D_API_URL is set, else vast). Malformed values fail instead of guessing.
HI3D_GPU_BACKENDS = ("static", "vast", "modal")


def resolve_hi3d_gpu_backend(environ=None) -> str:
    """Return the Hi3D GPU backend: static, vast or modal."""
    env = os.environ if environ is None else environ
    raw = env.get("HI3D_GPU_BACKEND")
    explicit = (raw or "").strip().lower()
    if explicit:
        if explicit in HI3D_GPU_BACKENDS:
            return explicit
        raise ValueError(
            f"Invalid HI3D_GPU_BACKEND={raw!r}; expected static, vast or modal."
        )
    return "static" if env.get("HI3D_API_URL") else "vast"

# Mid-pipeline stages persist their result here so a job killed after one finished
# (an OOM kill, a service restart, a crash during export) can pick up from that
# stage instead of paying for the GPU run again. Each file stores the fingerprint
# of the inputs that produced it, so a changed source photo, engine or setting
# never reuses a stale artifact.
CHECKPOINT_NAME = "checkpoint.json"
# Voxel repair is the one step whose memory grows with the voxel grid, and the
# host has 7 GB. Keep the grid under this many cells; a finer request is coarsened.
VOXEL_CELL_BUDGET = int(os.environ.get("MODEFY_VOXEL_CELL_BUDGET", "12000000") or 12_000_000)


def _opt_float(opts: dict, key: str, fallback: float, low: float, high: float) -> float:
    try:
        value = float(opts.get(key, fallback))
    except (TypeError, ValueError):
        return fallback
    return max(low, min(high, value))


def hi3d_settings(opts: dict) -> dict:
    quality = str(opts.get("quality", "balanced")).lower()
    steps = int(_opt_float(opts, "hi3dSteps", float(os.environ.get("HI3D_STEPS", "25") or 25), 1, 80))
    settings = {
        "resolution": HI3D_PRESETS.get(quality, 1024),
        "num_inference_steps": steps,
        "coarse_steps": int(_opt_float(opts, "hi3dCoarseSteps", 30, 1, 80)),
        "coarse_octree": int(_opt_float(opts, "hi3dCoarseOctree", 256, 64, 512)),
        "remove_bg": bool(opts.get("hi3dRemoveBg", True)),
        "target_faces": int(_opt_float(opts, "hi3dTargetFaces", HI3D_FACE_DEFAULT, 0, 5_000_000)),
    }
    seed = opts.get("hi3dSeed")
    if seed in (None, ""):
        seed = os.environ.get("HI3D_SEED")
    if seed not in (None, ""):
        settings["seed"] = int(seed)
    scheduler = str(opts.get("hi3dScheduler") or os.environ.get("HI3D_SCHEDULER") or "").strip().lower()
    if scheduler in {"heun", "euler"}:
        settings["scheduler"] = scheduler
    settings["fast_start"] = bool(opts.get("hi3dFastStart", False))
    settings["prepare"] = bool(opts.get("hi3dPrepare", True))
    settings["target_mm"] = float(opts.get("heightMm", 100) or 100)
    if settings["prepare"]:
        # Keep the surface at the job's budget on the GPU so the host's own
        # _cap_faces stays a no-op. The base cut re-triangulates a few faces after
        # this, so ask for a little less than the cap.
        cap = int(settings["target_faces"]) or hi3d_face_ceiling()
        settings["prepare_faces"] = max(1, int(cap * 0.95))
    return settings


def hunyuan_detail_settings(opts: dict) -> dict:
    quality = str(opts.get("quality", "balanced")).lower()
    preset = HUNYUAN_PRESETS.get(quality, HUNYUAN_PRESETS["balanced"])
    detail = min(2.0, max(0.2, float(opts.get("detail", 0.6) or 0.6)))
    scale = 0.5 + detail * 0.5
    max_faces = preset["max_faces"] if quality in ("high", "portrait") else int(
        min(PRINT_TARGET_FACES, max(40000, preset["max_faces"] * scale))
    )
    return {
        "steps": preset["steps"],
        "guidance_scale": 5.0,
        "octree_resolution": preset["octree_resolution"],
        "num_chunks": 8000,
        "max_faces": max_faces,
        "texture": bool(opts.get("texture", True)),
        # 6 views @512 peaks at 13.4 GB and fits a 16 GB T4; 8 views peaks over 14 GB and OOMs.
        # A 24 GB card can raise these through the environment.
        "texture_views": int(os.environ.get("HY3D_TEXTURE_VIEWS", PORTRAIT_TEXTURE_VIEWS if quality == "portrait" else 6)),
        "texture_resolution": int(
            os.environ.get("HY3D_TEXTURE_RESOLUTION", PORTRAIT_TEXTURE_RESOLUTION if quality == "portrait" else 512)
        ),
        # High and portrait keep the baked 4096 atlas; other presets halve it to keep the GLB small.
        "texture_downsample": quality not in ("high", "portrait"),
    }


api = None  # set in main() when --server-url/--job-id are provided


def emit(pct: float, msg: str, stage: Optional[str] = None, phase: Optional[str] = None) -> None:
    print(f"@@PROGRESS {int(pct)} {msg}", flush=True)
    if api is not None:
        try:
            api.progress(int(pct), stage=stage, phase=phase, message=msg)
        except Exception as exc:
            print(f"Warning: API progress call failed: {exc}", file=sys.stderr, flush=True)


CHECKPOINT_VERSION = 1

# The refine key must hash only what defines the GPU geometry. Presentation and
# print settings (prepare, prepare_faces, target_mm, target_faces) are applied
# around the cached GLB, so changing one must never strand a finished rental.
REFINE_KEY_FIELDS = (
    "resolution",
    "num_inference_steps",
    "seed",
    "coarse_steps",
    "coarse_octree",
    "remove_bg",
    "scheduler",
    "fast_start",
)
HUNYUAN_KEY_FIELDS = (
    "steps",
    "guidance_scale",
    "octree_resolution",
    "num_chunks",
    "max_faces",
    "texture_views",
    "texture_resolution",
)


def _file_digest(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _generation_settings(settings: dict) -> dict:
    return {k: settings[k] for k in REFINE_KEY_FIELDS if k in settings}


def _refine_key(settings: dict, inputs: list[str]) -> str:
    return _fingerprint("hi3d-refine", {"engine": "hi3d", "settings": _generation_settings(settings)}, inputs)


def _fingerprint(stage: str, settings: dict, inputs: list[str]) -> str:
    payload = {
        "v": CHECKPOINT_VERSION,
        "stage": stage,
        "settings": settings,
        "inputs": [_file_digest(p) if os.path.isfile(p) else None for p in inputs],
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _generation_settings(settings: dict) -> dict:
    return {k: settings[k] for k in REFINE_KEY_FIELDS if k in settings}


def _refine_key(settings: dict, inputs: list[str]) -> str:
    return _fingerprint("hi3d-refine", {"engine": "hi3d", "settings": _generation_settings(settings)}, inputs)


def _refine_key_candidates(settings: dict, inputs: list[str]) -> list[str]:
    """Keys to try when resuming: the stable one first, then older formats.

    Checkpoints written before the key was restricted, or while presentation
    settings were still hashed in, must keep resuming instead of re-renting.
    """
    keys = [_refine_key(settings, inputs)]
    stripped = {k: v for k, v in settings.items() if k not in {"prepare", "prepare_faces", "target_mm"}}
    # The release before prepare_faces was sent hashed every other key, including
    # prepare and target_mm, so that shape has to keep matching too.
    without_faces = {k: v for k, v in settings.items() if k != "prepare_faces"}
    for variant in (stripped, without_faces, settings):
        keys.append(_fingerprint("hi3d-refine", {"engine": "hi3d", "settings": variant}, inputs))
    return list(dict.fromkeys(keys))


def _checkpoints(job_dir: str) -> dict:
    try:
        with open(os.path.join(job_dir, CHECKPOINT_NAME)) as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _checkpoint_get(job_dir: str, stage: str, key: str | list[str]) -> dict | None:
    keys = [key] if isinstance(key, str) else list(key)
    # Try API first if available
    if api is not None:
        try:
            keys = keys if isinstance(keys, list) else [keys]
            result = api.checkpoint_get(stage, keys)
            if result:
                return result
        except Exception as exc:
            print(f"Warning: API checkpoint_get failed: {exc}", file=sys.stderr, flush=True)
    # Fallback to local checkpoint.json
    keys = [key] if isinstance(key, str) else list(key)
    entries = _checkpoints(job_dir)
    entry = None
    for candidate in keys:
        found = entries.get(stage)
        if isinstance(found, dict) and found.get("key") == candidate:
            entry = found
            break
    if not isinstance(entry, dict):
        return None
    name = entry.get("file")
    path = os.path.join(job_dir, os.path.basename(str(name or "")))
    if not name or not os.path.isfile(path) or os.path.getsize(path) == 0:
        return None
    if entry.get("digest") and entry["digest"] != _file_digest(path):
        print(f"Checkpoint {stage} no longer matches its file; regenerating", file=sys.stderr, flush=True)
        return None
    return {**entry, "path": path}


def _checkpoint_put(job_dir: str, stage: str, key: str, path: str, **extra) -> None:
    # Try API first if available
    if api is not None:
        try:
            meta = {k: v for k, v in extra.items() if k != "file"}
            api.checkpoint_put(stage, key, path, meta)
            return
        except Exception as exc:
            print(f"Warning: API checkpoint_put failed: {exc}", file=sys.stderr, flush=True)
    # Fallback to local checkpoint.json
    data = _checkpoints(job_dir)
    data[stage] = {
        "key": key,
        "file": os.path.basename(path),
        "digest": _file_digest(path),
        "bytes": os.path.getsize(path),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        **extra,
    }
    target = os.path.join(job_dir, CHECKPOINT_NAME)
    try:
        with open(target + ".tmp", "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
        os.replace(target + ".tmp", target)
    except OSError as exc:
        print(f"Could not write {CHECKPOINT_NAME}: {exc}", file=sys.stderr, flush=True)


def fail(msg: str) -> None:
    print(f"@@ERROR {msg}", flush=True)
    print(msg, file=sys.stderr, flush=True)
    sys.exit(1)


MODAL_HELPER = os.path.join(ROOT, "pipeline", "modal_hi3d.py")
MODAL_PY_DEFAULT = os.path.join(ROOT, ".venv-modal", "bin", "python")
MODAL_KEEPALIVE_SECONDS_DEFAULT = 30.0


class ModalRunError(Exception):
    pass


def _modal_keepalive_seconds() -> float:
    raw = os.environ.get("MODEFY_MODAL_KEEPALIVE_SECONDS", "")
    try:
        value = float(raw) if raw.strip() else MODAL_KEEPALIVE_SECONDS_DEFAULT
    except ValueError:
        value = MODAL_KEEPALIVE_SECONDS_DEFAULT
    return max(0.01, value)


def _modal_helper_python() -> str:
    """Return the Python 3.11+ interpreter that runs the Modal helper."""
    python = (os.environ.get("MODAL_PY") or "").strip() or MODAL_PY_DEFAULT
    if not os.path.isfile(python) or not os.access(python, os.X_OK):
        raise ModalRunError(
            "Hi3D_GPU_BACKEND=modal requires MODAL_PY to point at an executable "
            f"Python 3.11+ interpreter for the Modal SDK (got {python!r}). "
            "Run install.sh to create .venv-modal or set MODAL_PY in /etc/modefy/modefy.env."
        )
    return python


def _modal_refine(image: str, job_dir: str, emit, job_id: str, settings: dict) -> dict:
    """Run one confirmed Hi3D job through the Modal helper.

    The helper owns the Sandbox, the sidecar and remote cleanup. Its progress
    lines are relayed so the server's stall timer keeps moving, and a missing or
    failed helper is fatal: Modal mode never falls back to Vast or a static API.
    """
    python = _modal_helper_python()
    if not os.path.isfile(MODAL_HELPER):
        raise ModalRunError(f"Modal helper not found at {MODAL_HELPER}; reinstall Modefy.")
    argv = [
        python,
        MODAL_HELPER,
        "run",
        "--job-id",
        str(job_id),
        "--input",
        str(image),
        "--job-dir",
        str(job_dir),
        "--settings-json",
        json.dumps(settings, sort_keys=True, separators=(",", ":")),
    ]
    emit(20, "Starting the Modal H200 job")
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
    except OSError as exc:
        raise ModalRunError(
            f"Could not start MODAL_PY {python!r}: {exc}. "
            "Run install.sh to create .venv-modal or set MODAL_PY in /etc/modefy/modefy.env."
        ) from exc
    result = None
    error = ""
    parse_error = ""
    diagnostics: list[str] = []
    assert proc.stdout is not None
    out_lines: queue.Queue = queue.Queue()
    keepalive_seconds = _modal_keepalive_seconds()
    last_progress = 20

    def read_stdout() -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                out_lines.put(raw)
        finally:
            out_lines.put(None)

    reader = threading.Thread(target=read_stdout, daemon=True, name="modal-stdout-reader")
    reader.start()
    while True:
        try:
            raw_line = out_lines.get(timeout=keepalive_seconds)
        except queue.Empty:
            # The helper polls a Sandbox silently after its initial progress
            # lines. Keep the server's stall timer alive without losing place.
            emit(last_progress, "Modal H200 job still running")
            continue
        if raw_line is None:
            break
        line = raw_line.rstrip("\r\n")
        if not line:
            continue
        if line.startswith("@@PROGRESS "):
            match = re.match(r"^@@PROGRESS (\d+) (.*)$", line)
            if match:
                pct = max(0, min(100, int(match.group(1))))
                message = match.group(2)
                if pct >= 100:
                    message = "Modal H200 job finished"
                last_progress = max(last_progress, 20 + int(pct * 0.65))
                emit(last_progress, message)
        elif line.startswith("@@RESULT "):
            try:
                parsed = json.loads(line[len("@@RESULT "):])
            except ValueError as exc:
                parse_error = str(exc)
            else:
                if isinstance(parsed, dict):
                    result = parsed
        elif line.startswith("@@ERROR "):
            error = line[len("@@ERROR "):].strip()
        else:
            diagnostics.append(line)
            print(line, file=sys.stderr, flush=True)
    reader.join(timeout=1.0)
    code = proc.wait()
    if parse_error:
        raise ModalRunError(f"Modal helper emitted invalid @@RESULT JSON: {parse_error}")
    if code != 0:
        detail = error or "\n".join(diagnostics[-6:]).strip() or f"helper exited {code}"
        raise ModalRunError(f"Modal Hi3D job failed: {detail}")
    if result is None:
        detail = error or "\n".join(diagnostics[-6:]).strip() or "no output"
        raise ModalRunError(f"Modal helper exited 0 without a @@RESULT payload ({detail}).")
    if result.get("ok") is False:
        detail = str(result.get("error") or "helper reported ok=false")
        raise ModalRunError(f"Modal Hi3D job failed: {detail}")
    glb = result.get("glb")
    if not isinstance(glb, str) or not glb.strip():
        raise ModalRunError("Modal helper returned no refined GLB path.")
    glb_path = glb if os.path.isabs(glb) else os.path.join(job_dir, glb)
    if not os.path.isfile(glb_path) or os.path.getsize(glb_path) <= 0:
        raise ModalRunError(f"Modal helper reported a refined GLB that is missing or empty: {glb_path}")
    prepare = result.get("prepare")
    return {
        "glb": glb_path,
        "id": str(result.get("id") or job_id),
        "url": str(result.get("url") or "modal://modefy-hi3d/jobs/" + str(job_id)),
        "prepare": prepare if isinstance(prepare, dict) else {},
        "scheduler": str(result.get("scheduler") or settings.get("scheduler") or ""),
        "sandboxId": result.get("sandboxId"),
        "reused": bool(result.get("reused")),
    }


def _register_artifact(filename: str, rel_path: str, size_bytes: int, mime: str, stage: str) -> None:
    """Register an artifact with the API if available, otherwise no-op."""
    if api is not None:
        try:
            api.artifact_register(filename, rel_path, size_bytes, mime, stage)
        except Exception as exc:
            print(f"Warning: API artifact_register failed: {exc}", file=sys.stderr, flush=True)


def _gpu_pool_enabled() -> bool:
    """Whether this job leases its GPU from the local pool daemon.

    Pool mode is the default: the daemon is the only owner of rentals. Set
    HI3D_GPU_POOL=0 to keep the legacy single-instance vast_hi3d path.
    """
    value = os.environ.get("HI3D_GPU_POOL", "1").strip().lower()
    return value not in {"0", "false", "no", "off"}


def _gpu_heartbeat_seconds() -> float:
    try:
        return max(0.01, float(os.environ.get("HI3D_GPU_HEARTBEAT_SECONDS") or GPU_HEARTBEAT_SECONDS_DEFAULT))
    except (TypeError, ValueError):
        return GPU_HEARTBEAT_SECONDS_DEFAULT


def _pool_acquire(job_id: str, gpu: str) -> dict:
    """Acquire one GPU lease from the local daemon for this job.

    The wait comes from the daemon's acquire_timeout_seconds, so a job never
    outlives the operator's cap. A pool with no free slot and an unreachable
    daemon fail with different, actionable messages.
    """
    import gpu_client

    try:
        gpu_client.ensure_daemon()
        config = gpu_client.settings()
        timeout_s = float(config.get("acquire_timeout_seconds") or 1800)
        return gpu_client.acquire(job_id, gpu=gpu, timeout_s=timeout_s)
    except Exception as exc:
        if isinstance(exc, gpu_client.NoGpuSlot):
            fail(f"no GPU slot for {gpu}: {exc}")
        if isinstance(exc, gpu_client.GpuManagerUnreachable):
            fail(f"GPU manager unreachable: {exc}")
        if isinstance(exc, TimeoutError):
            fail(f"GPU manager unreachable: timed out waiting for {gpu}: {exc}")
        fail(f"GPU manager error: {exc}")
    return {}


def _start_gpu_heartbeat(job_id: str) -> threading.Event:
    """Heartbeat the lease every 30 s until the returned event is set."""
    import gpu_client

    stop = threading.Event()
    interval = _gpu_heartbeat_seconds()

    def beat() -> None:
        while not stop.wait(interval):
            try:
                gpu_client.heartbeat(job_id)
            except Exception as exc:
                print(f"GPU heartbeat failed: {exc}", file=sys.stderr, flush=True)

    threading.Thread(target=beat, daemon=True, name=f"gpu-heartbeat-{job_id}").start()
    return stop


def _release_pool_gpu(job_id: str) -> None:
    """Return the lease; a release failure must not mask the job's own error."""
    import gpu_client

    try:
        gpu_client.release(job_id)
    except Exception as exc:
        print(f"GPU release failed: {exc}", file=sys.stderr, flush=True)


def _segment_distance(points: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:
    ab = b - a
    denom = float(np.dot(ab, ab))
    if denom < 1e-12:
        return np.linalg.norm(points - a, axis=1)
    t = np.clip(((points - a) @ ab) / denom, 0.0, 1.0)
    closest = a + t[:, None] * ab
    return np.linalg.norm(points - closest, axis=1)


def _bone_layout(vertices: np.ndarray) -> list[dict]:
    lo, hi = vertices.min(axis=0), vertices.max(axis=0)
    extent = hi - lo
    h = float(extent[1]) or 1.0
    w = float(extent[0]) or 1.0
    d = float(extent[2]) or 1.0
    x = 0.0
    y0 = 0.0

    def p(xf, yf, zf=0.0):
        return np.array([x + xf * w, y0 + yf * h, zf * d], dtype=np.float64)

    bones = [
        dict(name="root", parent=None, head=p(0, 0.0), tail=p(0, 0.52)),
        dict(name="hips", parent="root", head=p(0, 0.52), tail=p(0, 0.62)),
        dict(name="spine", parent="hips", head=p(0, 0.62), tail=p(0, 0.74)),
        dict(name="chest", parent="spine", head=p(0, 0.74), tail=p(0, 0.84)),
        dict(name="neck", parent="chest", head=p(0, 0.84), tail=p(0, 0.9)),
        dict(name="head", parent="neck", head=p(0, 0.9), tail=p(0, 1.0)),
    ]
    for side, sign in (("L", 1), ("R", -1)):
        bones += [
            dict(name=f"shoulder_{side}", parent="chest", head=p(sign * 0.02, 0.84), tail=p(sign * 0.14, 0.84)),
            dict(name=f"upper_arm_{side}", parent=f"shoulder_{side}", head=p(sign * 0.14, 0.84), tail=p(sign * 0.24, 0.68)),
            dict(name=f"forearm_{side}", parent=f"upper_arm_{side}", head=p(sign * 0.24, 0.68), tail=p(sign * 0.32, 0.54)),
            dict(name=f"hand_{side}", parent=f"forearm_{side}", head=p(sign * 0.32, 0.54), tail=p(sign * 0.35, 0.48)),
            dict(name=f"upper_leg_{side}", parent="hips", head=p(sign * 0.06, 0.52), tail=p(sign * 0.07, 0.28)),
            dict(name=f"lower_leg_{side}", parent=f"upper_leg_{side}", head=p(sign * 0.07, 0.28), tail=p(sign * 0.07, 0.05)),
            dict(name=f"foot_{side}", parent=f"lower_leg_{side}", head=p(sign * 0.07, 0.05), tail=p(sign * 0.07, 0.01, 0.09)),
        ]
    return bones


def _is_humanoid(vertices: np.ndarray) -> bool:
    extent = vertices.max(axis=0) - vertices.min(axis=0)
    h = float(extent[1]) or 1.0
    w = float(extent[0]) or 1.0
    d = float(extent[2]) or 1.0
    return h > 1.05 * max(w, d) and 0.12 < w / h < 0.8 and d / h < 0.52


def _skin_weights(vertices: np.ndarray, bones: list[dict]) -> tuple[np.ndarray, np.ndarray]:
    count = len(bones)
    dist = np.empty((len(vertices), count), dtype=np.float64)
    for i, b in enumerate(bones):
        dist[:, i] = _segment_distance(vertices, b["head"], b["tail"])
    weights = 1.0 / np.power(dist + 1e-4, 4.0)
    keep = min(4, count)
    top = np.argpartition(weights, -keep, axis=1)[:, -keep:]
    mask = np.zeros_like(weights)
    np.put_along_axis(mask, top, 1.0, axis=1)
    weights *= mask
    weights /= weights.sum(axis=1, keepdims=True)
    joints = np.zeros((len(vertices), 4), dtype=np.uint8)
    vals = np.zeros((len(vertices), 4), dtype=np.float32)
    order = np.argsort(weights, axis=1)[:, -keep:][:, ::-1]
    for k in range(keep):
        joints[:, k] = order[:, k]
        vals[:, k] = np.take_along_axis(weights, order[:, k : k + 1], axis=1)[:, 0]
    s = vals.sum(axis=1, keepdims=True)
    vals /= np.where(s == 0, 1, s)
    return joints, vals


def _pad4(data: bytes) -> bytes:
    return data + b"\x00" * ((4 - len(data) % 4) % 4)


def export_rigged_glb(mesh: trimesh.Trimesh, path: str, mode: str) -> str:
    from pygltflib import (
        Accessor,
        Asset,
        Buffer,
        BufferView,
        GLTF2,
        Mesh,
        Node,
        Primitive,
        Scene,
        Skin,
        Attributes,
        Material,
        PbrMetallicRoughness,
    )

    vertices = np.asarray(mesh.vertices, dtype=np.float32)
    faces = np.asarray(mesh.faces, dtype=np.uint32)
    normals = np.asarray(mesh.vertex_normals, dtype=np.float32)

    if mode == "auto" and not _is_humanoid(vertices):
        mode = "prop"

    if mode == "prop":
        lo, hi = vertices.min(axis=0), vertices.max(axis=0)
        bones = [dict(name="root", parent=None, head=np.array([0, lo[1], 0]), tail=np.array([0, hi[1], 0]))]
    else:
        bones = _bone_layout(vertices)

    joints, weights = _skin_weights(vertices, bones)

    blob = bytearray()
    views = []
    accessors = []

    def add_accessor(arr: np.ndarray, comp_type: int, type_str: str, target, minmax: bool = False) -> int:
        nonlocal blob
        raw = _pad4(np.ascontiguousarray(arr).tobytes())
        offset = len(blob)
        blob += raw
        views.append(BufferView(buffer=0, byteOffset=offset, byteLength=len(raw), target=target))
        kwargs = {}
        if minmax:
            kwargs["min"] = arr.min(axis=0).tolist()
            kwargs["max"] = arr.max(axis=0).tolist()
        accessors.append(
            Accessor(
                bufferView=len(views) - 1,
                componentType=comp_type,
                count=int(arr.shape[0]),
                type=type_str,
                **kwargs,
            )
        )
        return len(accessors) - 1

    pos_acc = add_accessor(vertices, 5126, "VEC3", 34962, True)
    norm_acc = add_accessor(normals, 5126, "VEC3", 34962)
    idx_acc = add_accessor(faces.reshape(-1, 1), 5125, "SCALAR", 34963)
    joint_acc = add_accessor(joints.astype(np.uint8), 5121, "VEC4", 34962)
    weight_acc = add_accessor(weights.astype(np.float32), 5126, "VEC4", 34962)

    colors = None
    try:
        if mesh.visual.kind == "vertex":
            c = np.asarray(mesh.visual.vertex_colors, dtype=np.float64)[:, :3] / 255.0
            if len(c) == len(vertices):
                colors = np.asarray(c, dtype=np.float32)
    except Exception:
        colors = None
    color_acc = add_accessor(colors, 5126, "VEC3", 34962) if colors is not None else None

    ibm = np.zeros((len(bones), 16), dtype=np.float32)
    for i, b in enumerate(bones):
        m = np.eye(4, dtype=np.float32)
        m[:3, 3] = -np.asarray(b["head"], dtype=np.float32)
        ibm[i] = m.T.reshape(16)
    ibm_acc = add_accessor(ibm, 5126, "MAT4", None)

    nodes: list[Node] = []
    name_to_idx: dict[str, int] = {}
    for b in bones:
        name_to_idx[b["name"]] = len(nodes)
        parent = b["parent"]
        local = b["head"] - (bones[name_to_idx[parent]]["head"] if parent else np.zeros(3))
        nodes.append(Node(name=b["name"], translation=[float(v) for v in local], children=[]))
    for b in bones:
        if b["parent"]:
            parent_idx = name_to_idx[b["parent"]]
            nodes[parent_idx].children.append(name_to_idx[b["name"]])

    armature_idx = len(nodes)
    nodes.append(Node(name="Armature", children=[name_to_idx["root"]]))
    mesh_idx = len(nodes)
    nodes.append(Node(name="ModefyMesh", mesh=0, skin=0))

    attrs = {
        "POSITION": pos_acc,
        "NORMAL": norm_acc,
        "JOINTS_0": joint_acc,
        "WEIGHTS_0": weight_acc,
    }
    if color_acc is not None:
        attrs["COLOR_0"] = color_acc

    gltf = GLTF2(
        asset=Asset(version="2.0", generator="Modefy"),
        scene=0,
        scenes=[Scene(nodes=[armature_idx, mesh_idx])],
        nodes=nodes,
        meshes=[Mesh(name="ModefyMesh", primitives=[Primitive(attributes=Attributes(**attrs), indices=idx_acc, material=0)])],
        skins=[Skin(joints=[name_to_idx[b["name"]] for b in bones], skeleton=name_to_idx["root"], inverseBindMatrices=ibm_acc)],
        accessors=accessors,
        bufferViews=views,
        buffers=[Buffer(byteLength=len(blob))],
        materials=[
            Material(
                name="Clay",
                pbrMetallicRoughness=PbrMetallicRoughness(
                    baseColorFactor=[1, 1, 1, 1] if colors is not None else [0.82, 0.84, 0.86, 1],
                    metallicFactor=0.0,
                    roughnessFactor=0.72,
                ),
            )
        ],
    )
    gltf.set_binary_blob(bytes(blob))
    gltf.save_binary(path)
    return "Humanoid 20-bone" if mode != "prop" else "Single bone"


def export_static_glb(mesh: trimesh.Trimesh, path: str) -> None:
    from pygltflib import (
        Accessor,
        Asset,
        Attributes,
        Buffer,
        BufferView,
        GLTF2,
        Material,
        Mesh,
        Node,
        PbrMetallicRoughness,
        Primitive,
        Scene,
    )

    vertices = np.asarray(mesh.vertices, dtype=np.float32)
    normals = np.asarray(mesh.vertex_normals, dtype=np.float32)
    faces = np.asarray(mesh.faces, dtype=np.uint32)
    blob = bytearray()
    views = []
    accessors = []

    def add(arr: np.ndarray, comp: int, kind: str, target, minmax: bool = False) -> int:
        nonlocal blob
        raw = _pad4(np.ascontiguousarray(arr).tobytes())
        offset = len(blob)
        blob += raw
        views.append(BufferView(buffer=0, byteOffset=offset, byteLength=len(raw), target=target))
        extra = {}
        if minmax:
            extra = {"min": arr.min(axis=0).tolist(), "max": arr.max(axis=0).tolist()}
        accessors.append(Accessor(bufferView=len(views) - 1, componentType=comp, count=int(arr.shape[0]), type=kind, **extra))
        return len(accessors) - 1

    pos = add(vertices, 5126, "VEC3", 34962, True)
    nor = add(normals, 5126, "VEC3", 34962)
    idx = add(faces.reshape(-1, 1), 5125, "SCALAR", 34963)
    attrs = {"POSITION": pos, "NORMAL": nor}
    colors = None
    try:
        if mesh.visual.kind == "vertex":
            c = np.asarray(mesh.visual.vertex_colors, dtype=np.float64)[:, :3] / 255.0
            if len(c) == len(vertices):
                colors = np.asarray(c, dtype=np.float32)
    except Exception:
        colors = None
    if colors is not None:
        attrs["COLOR_0"] = add(colors, 5126, "VEC3", 34962)

    gltf = GLTF2(
        asset=Asset(version="2.0", generator="Modefy"),
        scene=0,
        scenes=[Scene(nodes=[0])],
        nodes=[Node(name="ModefyMesh", mesh=0)],
        meshes=[Mesh(name="ModefyMesh", primitives=[Primitive(attributes=Attributes(**attrs), indices=idx, material=0)])],
        accessors=accessors,
        bufferViews=views,
        buffers=[Buffer(byteLength=len(blob))],
        materials=[
            Material(
                name="Clay",
                pbrMetallicRoughness=PbrMetallicRoughness(
                    baseColorFactor=[1, 1, 1, 1] if colors is not None else [0.82, 0.84, 0.86, 1], metallicFactor=0.0, roughnessFactor=0.72
                ),
            )
        ],
    )
    gltf.set_binary_blob(bytes(blob))
    gltf.save_binary(path)


def bake_front_colors(mesh: trimesh.Trimesh, front_path: str) -> None:
    image = Image.open(front_path).convert("RGB")
    pixels = np.asarray(image)
    if pixels.size == 0:
        return
    corners = np.concatenate([pixels[:8, :8].reshape(-1, 3), pixels[:8, -8:].reshape(-1, 3)])
    background = np.median(corners, axis=0)
    mask = np.linalg.norm(pixels.astype(np.int16) - background, axis=2) > 18
    rows = np.where(mask.any(axis=1))[0]
    cols = np.where(mask.any(axis=0))[0]
    if not len(rows) or not len(cols):
        return
    lo, hi = mesh.bounds
    span_x = max(1e-9, float(hi[0] - lo[0]))
    span_z = max(1e-9, float(hi[2] - lo[2]))
    u = np.clip((mesh.vertices[:, 0] - lo[0]) / span_x, 0.0, 1.0)
    v = np.clip((hi[2] - mesh.vertices[:, 2]) / span_z, 0.0, 1.0)
    px = np.clip(cols.min() + u * (cols.max() - cols.min()), 0, pixels.shape[1] - 1).astype(np.int32)
    py = np.clip(rows.min() + v * (rows.max() - rows.min()), 0, pixels.shape[0] - 1).astype(np.int32)
    colors = pixels[py, px]
    alpha = np.full((len(colors), 1), 255, dtype=np.uint8)
    mesh.visual.vertex_colors = np.hstack([colors, alpha])


def _gpu_postprocess():
    """Load docker-hi3d/postprocess.py, the mesh prep the GPU image ships.

    It is not a host package, so it is loaded by path. It imports only numpy and
    trimesh, and the host reuses its vectorised winding fix for meshes made before
    the GPU started orienting them itself.
    """
    global _GPU_POSTPROCESS, _GPU_POSTPROCESS_LOADED
    if _GPU_POSTPROCESS_LOADED:
        return _GPU_POSTPROCESS
    _GPU_POSTPROCESS_LOADED = True
    path = os.path.join(ROOT, "docker-hi3d", "postprocess.py")
    try:
        import importlib.util

        spec = importlib.util.spec_from_file_location("modefy_gpu_postprocess", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _GPU_POSTPROCESS = module
    except Exception as exc:
        print(f"GPU print postprocess unavailable ({exc})", file=sys.stderr, flush=True)
    return _GPU_POSTPROCESS


_GPU_POSTPROCESS = None
_GPU_POSTPROCESS_LOADED = False


def _fix_winding(mesh: trimesh.Trimesh) -> None:
    """Orient the faces, without trimesh's per-face-pair traversal.

    trimesh's own fix_normals walks the face graph in Python; the GPU prep now
    returns an oriented mesh, so this is the safety net for an artifact made before
    that. orient_faces also flips a solid that ended up inside out.
    """
    gpu = _gpu_postprocess()
    if gpu is not None:
        gpu.orient_faces(mesh)
        return
    if len(mesh.faces) <= WINDING_TRAVERSAL_FACE_LIMIT:
        mesh.fix_normals()
        return
    print(
        f"Winding repair skipped for {len(mesh.faces)} faces: trimesh's "
        "traversal would take minutes on this host.",
        file=sys.stderr,
        flush=True,
    )


def clean_mesh(mesh: trimesh.Trimesh) -> trimesh.Trimesh:
    mesh = mesh.copy()
    mesh.merge_vertices()
    mesh.update_faces(mesh.nondegenerate_faces())
    mesh.update_faces(mesh.unique_faces())
    mesh.remove_unreferenced_vertices()
    _fix_winding(mesh)
    try:
        trimesh.repair.fill_holes(mesh)
    except Exception:
        pass
    return mesh


def flatten_base(mesh: trimesh.Trimesh, target_mm: float, base_cut_mm: float | None = None) -> trimesh.Trimesh:
    lo, hi = mesh.bounds
    cut_mm = max(0.4, float(base_cut_mm)) if base_cut_mm is not None else min(1.0, max(0.4, target_mm * 0.006))
    cut_z = float(lo[2]) + cut_mm
    try:
        keep = trimesh.creation.box(extents=[hi[0] - lo[0] + 20, hi[1] - lo[1] + 20, hi[2] - lo[2] + 20])
        keep.apply_translation([(lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2, cut_z + (hi[2] - lo[2] + 20) / 2])
        sliced = trimesh.boolean.intersection([mesh, keep], engine="manifold")
        if sliced is not None and len(sliced.faces) > 0 and sliced.is_watertight:
            return sliced
    except Exception as exc:
        print(f"Base cut skipped: {exc}", file=sys.stderr, flush=True)
    return mesh


def _filter_planes(mesh: trimesh.Trimesh) -> trimesh.Trimesh:
    labels = trimesh.graph.connected_component_labels(mesh.face_adjacency, node_count=len(mesh.faces))
    lo, hi = mesh.bounds
    ext = hi - lo
    keep = np.ones(len(mesh.faces), dtype=bool)
    for label in set(labels.tolist()):
        faces = labels == label
        points = mesh.vertices[np.unique(mesh.faces[faces])]
        size = points.max(axis=0) - points.min(axis=0)
        if size[2] < 0.02 * ext[2] and size[0] > 0.5 * ext[0] and size[1] > 0.5 * ext[1]:
            keep[faces] = False
        elif size[1] < 0.02 * ext[1] and size[0] > 0.5 * ext[0] and size[2] > 0.5 * ext[2]:
            keep[faces] = False
    if keep.all():
        return mesh
    return mesh.submesh([np.where(keep)[0]], append=True)


def _cap_faces(mesh: trimesh.Trimesh, target: int = PRINT_TARGET_FACES) -> trimesh.Trimesh:
    if target <= 0 or len(mesh.faces) <= target:
        return mesh
    try:
        import pymeshlab

        ms = pymeshlab.MeshSet()
        ms.add_mesh(pymeshlab.Mesh(vertex_matrix=mesh.vertices, face_matrix=mesh.faces))
        ms.apply_filter(
            "meshing_decimation_quadric_edge_collapse",
            targetfacenum=int(target),
            preserveboundary=True,
            preservenormal=True,
        )
        out = ms.current_mesh()
        simplified = trimesh.Trimesh(vertices=out.vertex_matrix(), faces=out.face_matrix(), process=True)
        simplified = clean_mesh(simplified)
        if len(simplified.faces) > 0 and simplified.is_watertight:
            return simplified
        print("Face cap produced a non-watertight mesh; keeping the repaired mesh.", file=sys.stderr, flush=True)
    except Exception as exc:
        print(f"Face cap skipped: {exc}", file=sys.stderr, flush=True)
    try:
        # pymeshlab is optional on this host; fast_simplification ships wheels for
        # CPython 3.9 and lands within the same memory budget on a 2M-face mesh.
        import numpy as _np
        import fast_simplification

        reduction = 1.0 - float(target) / float(len(mesh.faces))
        verts, faces = fast_simplification.simplify(
            _np.asarray(mesh.vertices, dtype=_np.float32),
            _np.asarray(mesh.faces, dtype=_np.int32),
            target_reduction=min(0.99, max(0.01, reduction)),
        )
        if len(faces) > 0:
            simplified = trimesh.Trimesh(vertices=verts, faces=faces, process=True)
            # Decimation reorders and merges vertices, so per-vertex colours can no
            # longer be carried over; the export falls back to clay grey.
            if len(simplified.faces) < len(mesh.faces):
                return clean_mesh(simplified)
    except Exception as exc:
        print(f"Fast decimation skipped: {exc}", file=sys.stderr, flush=True)
    return mesh


def _fit_voxel_pitch(extent, requested: float, budget: int | None = None) -> float | None:
    """Coarsen a voxel pitch until the grid fits the memory budget."""
    budget = VOXEL_CELL_BUDGET if budget is None else budget
    pitch = float(requested)
    while pitch <= 64:
        grid = [max(1, int(round(float(x) / pitch))) for x in extent]
        if grid[0] * grid[1] * grid[2] <= budget:
            return pitch
        pitch *= 1.15
    return None


def _repair_print_mesh(mesh: trimesh.Trimesh, target_mm: float, detail: float = 1.0) -> trimesh.Trimesh:
    mesh = _filter_planes(mesh)
    mesh = clean_mesh(mesh)
    if mesh.is_watertight and mesh.is_winding_consistent:
        return mesh
    requested = max(0.2, min(0.6, target_mm / 200.0 / max(0.5, float(detail))))
    pitch = _fit_voxel_pitch(mesh.extents, requested)
    if pitch is None:
        print("Voxel print repair skipped: mesh needs an impractically coarse grid", file=sys.stderr, flush=True)
        return mesh
    if pitch > requested:
        print(f"Voxel pitch coarsened to {pitch:.2f} mm to fit {VOXEL_CELL_BUDGET} cells", file=sys.stderr, flush=True)
    try:
        voxels = mesh.voxelized(pitch=pitch).fill()
        remeshed = voxels.marching_cubes
        remeshed = trimesh.Trimesh(vertices=remeshed.vertices, faces=remeshed.faces, process=True)
        if len(remeshed.faces) > 100:
            return clean_mesh(remeshed)
    except Exception as exc:
        print(f"Voxel print repair skipped: {exc}", file=sys.stderr, flush=True)
    return mesh


def _glb_root_transform(src: str, dst: str, scale: float, tx: float, ty: float, tz: float, z_up: bool = False) -> None:
    from pygltflib import GLTF2, Node

    gltf = GLTF2().load(src)
    scene = gltf.scenes[gltf.scene or 0]
    roots = list(scene.nodes or [])
    if z_up:
        matrix = [scale, 0, 0, 0, 0, 0, -scale, 0, 0, scale, 0, 0, tx, ty, tz, 1]
    else:
        matrix = [scale, 0, 0, 0, 0, scale, 0, 0, 0, 0, scale, 0, tx, ty, tz, 1]
    index = len(gltf.nodes)
    gltf.nodes.append(Node(name="ModefyRoot", matrix=matrix, children=roots))
    scene.nodes = [index]
    gltf.save_binary(dst)


def process_hunyuan(
    glb_path: str,
    outdir: str,
    target_mm: float,
    base: bool,
    emit,
    flux_note: str,
    started: float,
    detail: float = 1.0,
    base_cut_mm: float | None = None,
    with_texture: bool = True,
    resumed: bool = False,
    kaggle_url: str = "",
) -> tuple[dict, dict]:
    loaded = trimesh.load(glb_path, force="scene")
    if isinstance(loaded, trimesh.Trimesh):
        mesh = loaded.copy()
    else:
        parts = [g for g in loaded.geometry.values() if len(g.faces)]
        if not parts:
            fail("Hunyuan produced an empty model")
        mesh = trimesh.util.concatenate(parts)

    textured = _filter_planes(mesh.copy())
    mesh = textured.copy()
    ext = mesh.extents
    height_axis = 1
    if ext[1] < 0.55 * max(ext[0], ext[2]):
        height_axis = 2
    if height_axis == 1:
        mesh.apply_transform(np.array([[1, 0, 0, 0], [0, 0, -1, 0], [0, 1, 0, 0], [0, 0, 0, 1]], dtype=np.float64))

    mesh = clean_mesh(mesh)
    if float(mesh.extents[2]) <= 1e-9:
        fail("Hunyuan produced an empty model")
    mesh.apply_scale(target_mm / float(mesh.extents[2]))
    mb = mesh.bounds
    mesh.apply_translation([-(mb[0][0] + mb[1][0]) / 2, -(mb[0][1] + mb[1][1]) / 2, -mb[0][2]])

    emit(88, "Preparing textured print model")
    mesh_print = _repair_print_mesh(mesh.copy(), target_mm, detail)
    if base:
        mesh_print = flatten_base(mesh_print, target_mm, base_cut_mm)
    if abs(float(mesh_print.extents[2]) - target_mm) > 0.5:
        mesh_print.apply_scale(target_mm / float(mesh_print.extents[2]))
    b = mesh_print.bounds
    mesh_print.apply_translation([-(b[0][0] + b[1][0]) / 2, -(b[0][1] + b[1][1]) / 2, -b[0][2]])
    mesh_print = _cap_faces(mesh_print)

    mesh_print.export(os.path.join(outdir, "model.stl"))
    mesh_print.export(os.path.join(outdir, "model.obj"))
    files = {"model.stl": "model.stl", "model.obj": "model.obj"}

    try:
        if not with_texture:
            raise RuntimeError("geometry-only run")
        textured.apply_scale(target_mm / float(textured.extents[1]) / 1000.0)
        tb = textured.bounds
        textured.apply_translation([-(tb[0][0] + tb[1][0]) / 2, -tb[0][1], -(tb[0][2] + tb[1][2]) / 2])
        textured.export(os.path.join(outdir, "model.glb"))
        files["model.glb"] = "model.glb"
    except Exception as exc:
        if with_texture:
            print(f"Textured GLB export failed: {exc}", file=sys.stderr, flush=True)
        glb_mesh = mesh_print.copy()
        glb_mesh.apply_transform(np.array([[0, 1, 0, 0], [0, 0, 1, 0], [1, 0, 0, 0], [0, 0, 0, 1]], dtype=np.float64))
        glb_mesh.apply_scale(0.001)
        gb = glb_mesh.bounds
        glb_mesh.apply_translation([-(gb[0][0] + gb[1][0]) / 2, -gb[0][1], -(gb[0][2] + gb[1][2]) / 2])
        export_static_glb(glb_mesh, os.path.join(outdir, "model.glb"))
        files["model.glb"] = "model.glb"

    ext = mesh_print.extents
    stats = {
        "widthMm": round(float(ext[0]), 1),
        "depthMm": round(float(ext[1]), 1),
        "heightMm": round(float(ext[2]), 1),
        "triangles": int(len(mesh_print.faces)),
        "vertices": int(len(mesh_print.vertices)),
        "watertight": bool(mesh_print.is_watertight),
        "windingConsistent": bool(mesh_print.is_winding_consistent),
        "volumeCm3": round(abs(float(mesh_print.volume)) / 1000.0, 2),
        "rig": "None (textured Hunyuan)" if with_texture else "None (geometry only)",
        "texture": with_texture,
        "flux": flux_note or "off",
        "resolution": "Kaggle T4",
        "seconds": round(time.time() - started, 1),
        "resumed": resumed,
        "kaggle": kaggle_url,
    }
    return stats, files


def _finalize_export(
    mesh, opts, outdir, target_mm, base, detail, base_cut_mm, started, resolution, flux_note, engine_label, files, views=None, high_style=False, extra=None, precleaned=False, skip_host_clean=False, face_cap: int | None = None
):
    emit(82, "Preparing print geometry")
    raw_extent = mesh.extents
    if raw_extent[2] <= 1e-9:
        fail("Generated mesh is empty")
    scale_mm = target_mm / float(raw_extent[2])
    mesh.apply_scale(scale_mm)
    mb = mesh.bounds
    mesh.apply_translation([-(mb[0][0] + mb[1][0]) / 2, -(mb[0][1] + mb[1][1]) / 2, -mb[0][2]])

    if precleaned and skip_host_clean:
        # The GPU already cleaned, filled and oriented this surface; running the
        # host clean again is the last removable mesh pass.
        mesh_print = mesh.copy()
    elif precleaned:
        # The GPU already produced a watertight solid, so the voxel repair is
        # skipped; the exporter's own face cap still applies below.
        mesh_print = clean_mesh(mesh.copy())
    else:
        mesh_print = _repair_print_mesh(mesh.copy(), target_mm, detail)

    if base:
        mesh_print = flatten_base(mesh_print, target_mm, base_cut_mm)

    if abs(float(mesh_print.extents[2]) - target_mm) > 0.5:
        mesh_print.apply_scale(target_mm / float(mesh_print.extents[2]))
    b = mesh_print.bounds
    mesh_print.apply_translation([-(b[0][0] + b[1][0]) / 2, -(b[0][1] + b[1][1]) / 2, -b[0][2]])

    if views:
        try:
            from visual_hull import constrain

            mesh_print, hull_info = constrain(
                mesh_print, views["front"], views["left"], views["back"], views.get("right"), resolution=96
            )
            if abs(float(mesh_print.extents[2]) - target_mm) > 0.5:
                mesh_print.apply_scale(target_mm / float(mesh_print.extents[2]))
            hb = mesh_print.bounds
            mesh_print.apply_translation([-(hb[0][0] + hb[1][0]) / 2, -(hb[0][1] + hb[1][1]) / 2, -hb[0][2]])
            flux_note = f"4 FLUX views; hull {hull_info}"
        except Exception as exc:
            flux_note = f"3 FLUX views; hull skipped: {exc}"
            print(flux_note, file=sys.stderr, flush=True)

    if high_style:
        try:
            trimesh.smoothing.filter_humphrey(mesh_print, alpha=0.1, beta=0.35, iterations=6)
            hb2 = mesh_print.bounds
            mesh_print.apply_translation([0, 0, -hb2[0][2]])
        except Exception as exc:
            print(f"High-mode smoothing skipped: {exc}", file=sys.stderr, flush=True)
        if views and bool(opts.get("texture", True)):
            try:
                bake_front_colors(mesh_print, views["front"])
                flux_note += "; colour bake"
            except Exception as exc:
                print(f"Colour bake skipped: {exc}", file=sys.stderr, flush=True)

    emit(88, "Writing STL and OBJ")
    print_mesh = _cap_faces(mesh_print.copy(), PRINT_TARGET_FACES if face_cap is None else int(face_cap))
    print_mesh.export(os.path.join(outdir, "model.stl"))
    files["model.stl"] = "model.stl"
    print_mesh.export(os.path.join(outdir, "model.obj"))
    files["model.obj"] = "model.obj"

    emit(91, "Writing GLB")
    glb_mesh = mesh_print.copy()
    glb_mesh.apply_transform(np.array([[0, 1, 0, 0], [0, 0, 1, 0], [1, 0, 0, 0], [0, 0, 0, 1]], dtype=np.float64))
    glb_mesh.apply_scale(0.001)
    gb = glb_mesh.bounds
    glb_mesh.apply_translation([-(gb[0][0] + gb[1][0]) / 2, -gb[0][1], -(gb[0][2] + gb[1][2]) / 2])
    export_static_glb(glb_mesh, os.path.join(outdir, "model.glb"))
    files["model.glb"] = "model.glb"

    rig_label = "None"
    rig_mode = str(opts.get("rig", "auto"))
    if rig_mode != "none":
        emit(95, "Building armature and skin")
        try:
            rig_label = export_rigged_glb(glb_mesh, os.path.join(outdir, "model-rigged.glb"), rig_mode)
            if os.path.exists(os.path.join(outdir, "model-rigged.glb")):
                files["model-rigged.glb"] = "model-rigged.glb"
        except Exception as exc:
            print(f"Rig export failed: {exc}", file=sys.stderr, flush=True)
            rig_label = "None"

    ext = print_mesh.extents
    stats = {
        "widthMm": round(float(ext[0]), 1),
        "depthMm": round(float(ext[1]), 1),
        "heightMm": round(float(ext[2]), 1),
        "triangles": int(len(print_mesh.faces)),
        "vertices": int(len(print_mesh.vertices)),
        "watertight": bool(print_mesh.is_watertight),
        "windingConsistent": bool(print_mesh.is_winding_consistent),
        "volumeCm3": round(abs(float(print_mesh.volume)) / 1000.0, 2),
        "rig": rig_label,
        "texture": bool(opts.get("texture", True)),
        "flux": flux_note or "off",
        "resolution": resolution,
        "seconds": round(time.time() - started, 1),
    }
    stats.update(extra or {})
    print("@@RESULT " + json.dumps({"stats": stats, "files": files, "engine": engine_label}), flush=True)
    emit(100, "Ready", stage=engine_label, phase="render")
    # Register model artifacts
    for filename, rel_path in files.items():
        path = os.path.join(outdir, rel_path)
        if os.path.exists(path):
            size = os.path.getsize(path)
            mime = "application/octet-stream"
            if filename.endswith(".stl"):
                mime = "model/stl"
            elif filename.endswith(".obj"):
                mime = "model/obj"
            elif filename.endswith(".glb"):
                mime = "model/gltf-binary"
            elif filename.endswith(".png"):
                mime = "image/png"
            _register_artifact(filename, rel_path, size, mime, "render")
    return stats, files


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--image", required=True)
    ap.add_argument("--stage", choices=("views", "render", "restyle"), default="render")
    ap.add_argument("--views", default="left,right,back")
    ap.add_argument(
        "--resume",
        action="store_true",
        help="Reuse mid-pipeline checkpoints (e.g. a finished GPU refine) instead of re-running every stage.",
    )
    ap.add_argument("--server-url", help="Modefy server base URL (e.g., http://127.0.0.1:7690/Modefy)")
    ap.add_argument("--job-id", help="Job ID for API calls")
    args = ap.parse_args()

    started = time.time()
    
    # Load job metadata: from stdin JSON (new API mode) or job.json (backward compat)
    job: Dict[str, Any]
    global api
    api = None
    if args.server_url and args.job_id:
        # New API mode: read job metadata from stdin JSON
        try:
            stdin_data = sys.stdin.read()
            if stdin_data.strip():
                job = json.loads(stdin_data)
            else:
                # Fallback to job.json if stdin empty
                job_file = os.path.join(args.dir, "job.json")
                with open(job_file) as f:
                    job = json.load(f)
        except (json.JSONDecodeError, OSError):
            # Fallback to job.json on any error
            job_file = os.path.join(args.dir, "job.json")
            with open(job_file) as f:
                job = json.load(f)
        # Initialize API client
        os.environ["MODEFY_API_URL"] = args.server_url
        os.environ["MODEFY_JOB_ID"] = args.job_id
        try:
            from api import ModefyAPI
            api = ModefyAPI(base_url=args.server_url, job_id=args.job_id)
        except Exception as exc:
            print(f"Warning: Failed to initialize API client: {exc}", file=sys.stderr, flush=True)
            api = None
    else:
        # Backward compatibility: read job.json from disk
        job_file = os.path.join(args.dir, "job.json")
        with open(job_file) as f:
            job = json.load(f)
        api = None

    started = time.time()
    opts = job.get("options", {})
    resolution = RESOLUTIONS.get(str(opts.get("quality", "balanced")), 128)
    target_mm = float(opts.get("heightMm", 100))
    rig_mode = str(opts.get("rig", "auto"))
    base = bool(opts.get("base", True))
    detail = min(2.0, max(0.2, float(opts.get("detail", 0.6) or 0.6)))
    base_cut_mm = opts.get("baseCutMm")
    base_cut_mm = float(base_cut_mm) if base_cut_mm is not None else None
    engine = str(opts.get("engine") or "triposr").lower()
    path_mode = str(opts.get("path") or ("multiview" if opts.get("useFlux") else "direct"))
    style_prompt = str(opts.get("stylePrompt") or "")[:800]
    change_strength = min(1.0, max(0.0, float(opts.get("changeStrength", 0.5) or 0.5)))
    source_rel = str(job.get("source") or os.path.basename(args.image))
    views = {}
    flux_note = ""
    files = {}

    emit(3, "Preparing image")
    image = Image.open(args.image).convert("RGB")
    max_side = 1400
    if max(image.size) > max_side:
        image.thumbnail((max_side, max_side), Image.LANCZOS)
    prepared = os.path.join(args.dir, "source.png")
    image.save(prepared)
    if os.path.basename(prepared) != source_rel:
        source_rel = os.path.basename(prepared)
    mesh_input = prepared

    if args.stage == "restyle":
        emit(6, "Restyling the source photo with FLUX")
        style_prompt_restyle = str(opts.get("restylePrompt") or style_prompt)[:800]
        try:
            from flux_views import generate_restyle

            out_path = os.path.join(args.dir, "restyled.png")
            raw_strength = opts.get("restyleStrength", change_strength)
            if raw_strength is None:
                raw_strength = change_strength
            provider, note = generate_restyle(
                prepared,
                out_path,
                style_prompt_restyle,
                strength=min(1.0, max(0.0, float(raw_strength))),
                portrait=bool(opts.get("portrait")),
            )
        except Exception as exc:
            fail(f"FLUX restyle failed: {exc}")
        print("@@RESTYLE " + json.dumps({"image": "restyled.png", "provider": provider, "note": note}), flush=True)
        emit(100, "Restyled image ready", stage="restyle", phase="restyle")
        # Register restyled image artifact
        restyled_path = os.path.join(args.dir, "restyled.png")
        if os.path.exists(restyled_path):
            size = os.path.getsize(restyled_path)
            _register_artifact("restyled.png", "restyled.png", size, "image/png", "restyle")
        return

    if args.stage == "views":
        requested = [v.strip() for v in args.views.split(",") if v.strip() in ("front", "left", "right", "back")]
        if not requested:
            fail("No known views requested")
        existing = {k: v for k, v in (job.get("views") or {}).items() if isinstance(v, str)}
        emit(6, f"Generating {', '.join(requested)} view{'s' if len(requested) > 1 else ''} with FLUX")
        try:
            from flux_views import generate_views

            generated, provider = generate_views(
                prepared, args.dir, style_prompt, emit, views=requested, strength=change_strength
            )
        except Exception as exc:
            fail(f"FLUX view generation failed: {exc}")
        for name, generated_path in generated.items():
            existing[name] = os.path.basename(generated_path)
        if "front" not in generated:
            existing.setdefault("front", source_rel)
        existing.setdefault("front", source_rel)
        payload = {
            "views": {k: existing[k] for k in ("front", "left", "right", "back") if existing.get(k)},
            "provider": provider,
            "prompt": style_prompt,
            "strength": change_strength,
        }
        print("@@VIEWS " + json.dumps(payload), flush=True)
        emit(100, "Views ready for review", stage="views", phase="views")
        # Register view artifacts
        for name, generated_path in generated.items():
            filename = os.path.basename(generated_path)
            path = os.path.join(args.dir, filename)
            if os.path.exists(path):
                size = os.path.getsize(path)
                _register_artifact(filename, filename, size, "image/png", "views")
        return

    if path_mode == "multiview":
        stored = job.get("views") or {}
        for name in ("front", "left", "right", "back"):
            rel = stored.get(name)
            if isinstance(rel, str):
                candidate = os.path.join(args.dir, os.path.basename(rel))
                if os.path.isfile(candidate):
                    views[name] = candidate
        if "front" not in views:
            views["front"] = prepared
        if any(name not in views for name in ("left", "right", "back")):
            fail("The reviewed views are missing. Regenerate the FLUX views before confirming.")
        mesh_input = views["front"]
        for name in ("front", "left", "right", "back"):
            files[f"view-{name}.png"] = os.path.basename(views[name])
        flux_note = "3 FLUX views (reviewed)"

    if engine == "hunyuan":
        portrait = bool(opts.get("portrait"))
        face_restored = None
        identity = None
        if portrait:
            from face_prep import prepare as face_prepare

            face_dir = os.path.join(args.dir, "face")
            prep = face_prepare(prepared, face_dir, os.environ.get("MODEFY_FACE_MODEL_DIR", "weights-hunyuan"))
            face_restored = prep.restored
            identity = os.path.join(face_dir, "identity.npy")
            mesh_input = prep.restored
            files["face-restored.png"] = os.path.basename(prep.restored)
            emit(32, "Face prepared for likeness")
        settings = hunyuan_detail_settings({**opts, "quality": "portrait"} if portrait else opts)
        # Kaggle is slow and billed by the minute; keep its GLB so a job killed in
        # the local export stage resumes there instead of renting the GPU again.
        # Hash only what Kaggle actually consumes; print-side keys in settings
        # (texture, prepare, target_mm) are applied locally to the cached GLB.
        kaggle_key = _fingerprint(
            "hunyuan-kaggle",
            {"engine": "hunyuan", "portrait": portrait,
             "settings": {k: settings[k] for k in HUNYUAN_KEY_FIELDS if k in settings},
             "views": {k: os.path.basename(v) for k, v in sorted(views.items())}},
            [mesh_input, prepared],
        )
        reused = _checkpoint_get(args.dir, "hunyuan-kaggle", kaggle_key)
        if reused:
            emit(84, "Reusing the Kaggle result from the last run")
            print(f"Resuming from {reused['path']}", file=sys.stderr, flush=True)
            kaggle = {"glb": reused["path"], "url": str(reused.get("url") or "")}
        else:
            emit(30, "Submitting to Kaggle GPU")
            from hunyuan_kaggle import generate as hunyuan_generate

            try:
                kaggle = hunyuan_generate(
                    mesh_input,
                    args.dir,
                    emit,
                    job.get("id", os.path.basename(args.dir)),
                    settings=settings,
                    paint_image=prepared,
                    views={k: views[k] for k in ("front", "left", "right", "back") if views.get(k)} if views else None,
                )
            except Exception as exc:
                fail(f"Hunyuan3D via Kaggle failed: {exc}")
            _checkpoint_put(args.dir, "hunyuan-kaggle", kaggle_key, kaggle["glb"], url=kaggle.get("url", ""))
        stats, model_files = process_hunyuan(
            kaggle["glb"],
            args.dir,
            target_mm,
            base,
            emit,
            flux_note,
            started,
            detail,
            base_cut_mm,
            with_texture=bool(opts.get("texture", True)),
            resumed=bool(reused),
            kaggle_url=kaggle.get("url", ""),
        )
        files.update(model_files)
        if portrait and opts.get("comfy"):
            from portrait_post import run as portrait_run
            from comfy_post import ComfyClient

            comfy_url = opts.get("comfyUrl") or ""
            if opts.get("comfyServer") == "vast" and not comfy_url:
                fail("The Vast ComfyUI URL is not set. Add it in the Modefy settings panel, or choose a different ComfyUI finish.")
            client = ComfyClient(comfy_url) if comfy_url else ComfyClient()
            post = portrait_run(kaggle["glb"], face_restored, identity, args.dir, client=client)
            stats["likeness"] = post["likeness"]
            for path in post["files"]:
                files[os.path.basename(path)] = os.path.basename(path)
            emit(96, f"Likeness {post['likeness']['best']['cosine']:.2f}")
        print("@@RESULT " + json.dumps({"stats": stats, "files": files, "engine": "Hunyuan3D 2.1"}), flush=True)
        emit(100, "Ready")
        return

    if engine == "hi3d":
        from hi3d_api import configured as hi3d_api_configured, generate as hi3d_generate
        from vast_hi3d import (
            configured as vast_hi3d_configured,
            ensure_ready as vast_hi3d_ensure_ready,
            lease_acquire as vast_hi3d_lease_acquire,
            lease_release as vast_hi3d_lease_release,
            load_state as vast_hi3d_load_state,
            static_url as vast_hi3d_static_url,
        )

        settings = hi3d_settings(opts)
        # The GPU choice is a rental decision, not a generation setting: it must
        # not enter the refine key. vast_hi3d reads it per call.
        # The review screen may send the card as "5090d" or "5090"; normalize
        # here exactly like gpu_choice() so the selected target is what is searched
        # and rented. Anything else falls back to the GB10 profile.
        gpu_choice = str(opts.get("hi3dGpu") or "").strip().lower()
        gpu_target = "5090d" if gpu_choice in {"5090d", "5090", "rtx5090", "rtx 5090", "sm120"} else "gb10"
        os.environ["HI3D_VAST_GPU"] = gpu_target
        # The refine GLB is the expensive half of the job (the GPU rental). Reuse a
        # finished one when the source photo and the generation settings are the
        # same, so a job killed during local export resumes without a new rental.
        refine_key = _refine_key(settings, [mesh_input])
        reused = _checkpoint_get(args.dir, "hi3d-refine", _refine_key_candidates(settings, [mesh_input]))
        if not reused:
            # A refine GLB left by an older run has no checkpoint. Its .json sidecar
            # records the input digest and the generation settings it was produced
            # with, so adopt it only when both match; otherwise the GPU runs again.
            sidecar = os.path.join(args.dir, "hi3d_refined.glb.json")
            legacy = os.path.join(args.dir, "hi3d_refined.glb")
            try:
                with open(sidecar) as fh:
                    meta = json.load(fh)
            except (OSError, ValueError):
                meta = {}
            if (
                os.path.isfile(legacy)
                and os.path.getsize(legacy) > 0
                and meta.get("input") == _file_digest(mesh_input)
                and _generation_settings(meta.get("settings") or {}) == _generation_settings(settings)
            ):
                legacy_prepare = meta.get("prepare") if isinstance(meta.get("prepare"), dict) else None
                reused = {"path": legacy, "url": str(meta.get("url") or ""), "prepare": legacy_prepare}
                legacy_checkpoint = {"url": meta.get("url", "")}
                if legacy_prepare:
                    legacy_checkpoint["prepare"] = legacy_prepare
                _checkpoint_put(args.dir, "hi3d-refine", refine_key, legacy, **legacy_checkpoint)
        try:
            backend = resolve_hi3d_gpu_backend()
        except ValueError as exc:
            fail(str(exc))
        pool_enabled = _gpu_pool_enabled() if backend == "vast" else False
        static_api = hi3d_api_configured() if backend == "static" else False
        if not reused:
            if backend == "static" and not static_api:
                fail("HI3D_GPU_BACKEND=static requires HI3D_API_URL in /etc/modefy/modefy.env.")
            if backend == "vast":
                # Explicit vast must not borrow a static HI3D_API_URL that happens
                # to sit in the environment; the pool or the rental owns the URL.
                inherited_static = os.environ.pop("HI3D_API_URL", None)
                try:
                    vast_configured = vast_hi3d_configured()
                finally:
                    if inherited_static is not None:
                        os.environ["HI3D_API_URL"] = inherited_static
                if not (vast_configured or pool_enabled):
                    fail("Hi3D API is not configured. Set HI3D_API_URL or VAST_API_KEY+HI3D_VAST_IMAGE in /etc/modefy/modefy.env.")
        hi3d_url = ""
        if reused:
            emit(86, "Reusing the refined mesh from the last run")
            print(f"Resuming from {reused['path']}", file=sys.stderr, flush=True)
            refined_glb = reused["path"]
            hi3d_url = str(reused.get("url") or "")
        else:
            if args.resume:
                emit(26, "The refined mesh is gone; running the GPU again")
            lease_job = job.get("id", os.path.basename(args.dir))
            if backend == "modal":
                try:
                    out = _modal_refine(mesh_input, args.dir, emit, lease_job, settings)
                except ModalRunError as exc:
                    fail(str(exc))
            elif backend == "static":
                # The configured API URL is the whole provider; no Vast state or
                # lease is touched in static mode.
                emit(20, "Using the configured Hi3D API")
                try:
                    out = hi3d_generate(mesh_input, args.dir, emit, lease_job, settings=settings)
                except Exception as exc:
                    fail(f"Hi3D generation failed: {exc}")
            elif pool_enabled:
                # The pool daemon is the only owner of rentals. It reuses or starts
                # a matching card before renting and hands this job that instance's
                # URL and per-instance token; the single legacy state token is not
                # copied here, and vast_hi3d is never called in pool mode.
                os.environ.pop("HI3D_API_URL", None)
                emit(20, f"Waiting for a {gpu_target} GPU from the pool")
                payload = _pool_acquire(lease_job, gpu_target)
                pool_url = str(payload.get("url") or "")
                if not pool_url:
                    fail(f"GPU manager returned no URL for the {gpu_target} lease of job {lease_job}")
                os.environ["HI3D_API_URL"] = pool_url
                # Always take the token from this lease: an inherited operator
                # token must never be sent to a different instance.
                os.environ["HI3D_API_TOKEN"] = str(payload.get("apiToken") or "")
                stop_beat = _start_gpu_heartbeat(lease_job)
                try:
                    emit(26, "Submitting to Hi3D GPU")
                    try:
                        out = hi3d_generate(mesh_input, args.dir, emit, lease_job, settings=settings)
                    except Exception as exc:
                        fail(f"Hi3D generation failed: {exc}")
                finally:
                    stop_beat.set()
                    _release_pool_gpu(lease_job)
            else:
                # Legacy Vast rental. Explicit vast ignores an inherited static
                # HI3D_API_URL, so ensure_ready rents instead of reusing that URL.
                if backend == "vast":
                    os.environ.pop("HI3D_API_URL", None)
                emit(20, "Ensuring Hi3D GPU is ready")
                # Hold a lease for the whole GPU section: start, submit, poll,
                # download. Sweep never stops an instance while a lease is held,
                # and the lease dies with this process, so a crashed job cannot
                # pin the GPU.
                vast_hi3d_lease_acquire(lease_job)
                try:
                    static_gpu = bool(vast_hi3d_static_url())
                    try:
                        hi3d_url = vast_hi3d_ensure_ready(emit=lambda level, msg, detail=None: emit(22, msg))
                    except Exception as exc:
                        fail(f"Hi3D GPU unavailable: {exc}")
                    os.environ["HI3D_API_URL"] = hi3d_url
                    # The GPU API rejects anything without the per-rental token, so
                    # the client has to carry it too. A static HI3D_API_URL keeps
                    # its own operator token; a Vast token belongs to one instance
                    # and must never be sent to another server.
                    if not static_gpu:
                        _token = vast_hi3d_load_state().api_token
                        if _token:
                            os.environ["HI3D_API_TOKEN"] = _token
                    emit(26, "Submitting to Hi3D GPU")
                    try:
                        out = hi3d_generate(mesh_input, args.dir, emit, lease_job, settings=settings)
                    except Exception as exc:
                        fail(f"Hi3D generation failed: {exc}")
                finally:
                    vast_hi3d_lease_release(lease_job)
            refined_glb = out["glb"]
            hi3d_url = str(out.get("url") or "")
            _checkpoint_put(
                args.dir, "hi3d-refine", refine_key, refined_glb, url=hi3d_url,
                # Resuming must not lose what the GPU already did: without this a
                # resumed job falls back to the host's coarse voxel repair.
                prepare=(out or {}).get("prepare"),
            )
        emit(86, "Loading refined geometry")
        mesh = trimesh.load(refined_glb, force="mesh", process=False)
        if isinstance(mesh, trimesh.Scene):
            geoms = [g for g in mesh.geometry.values() if isinstance(g, trimesh.Trimesh)]
            if not geoms:
                fail("Hi3D GLB contains no mesh geometry")
            mesh = geoms[0] if len(geoms) == 1 else trimesh.util.concatenate(geoms)
        if len(mesh.vertices) == 0:
            fail("Hi3D returned an empty mesh")
        # Hi3D appears to export Y-up (glTF's convention) while the print pipeline
        # works Z-up; measured widths per axis on real meshes show the legs -> waist
        # -> shoulders -> head profile along Y. The default stays "z" (unchanged
        # behaviour); set HI3D_UP_AXIS=y or the hi3dUpAxis option to correct it.
        if (os.environ.get("HI3D_UP_AXIS") or str(opts.get("hi3dUpAxis") or "z")).lower() == "y":
            mesh = mesh.copy()
            mesh.apply_transform(
                np.array([[1, 0, 0, 0], [0, 0, -1, 0], [0, 1, 0, 0], [0, 0, 0, 1]], dtype=np.float64)
            )
        prepared_report = (out or {}).get("prepare") if not reused else (reused.get("prepare") or None)
        if reused and not prepared_report:
            print("No GPU print-prep report in the checkpoint; the host repairs the mesh.", file=sys.stderr, flush=True)
        # The GPU reports printReady when its print prep finished, whatever route it
        # took; `watertight` alone is False for an in-place repair, which would send
        # the detail-preserving surface to the host's coarser voxel repair.
        precleaned = bool(
            prepared_report
            and (prepared_report.get("printReady") or prepared_report.get("watertight"))
        )
        if prepared_report and not precleaned:
            print(
                "GPU print prep did not finish ("
                f"{prepared_report.get('closure') or prepared_report.get('error') or 'unknown'}); "
                "the host repairs it at its own budget.",
                file=sys.stderr,
                flush=True,
            )
        if settings.get("target_faces") and len(mesh.faces) > settings["target_faces"]:
            mesh = _cap_faces(mesh, int(settings["target_faces"]))
        stats, files = _finalize_export(
            mesh, opts, args.dir, target_mm, base, detail, base_cut_mm, started,
            int(settings["resolution"]), flux_note or "Hi3D geometry refinement", "Hi3D v1.0", files,
            extra={"hi3d": hi3d_url, "resumed": bool(reused), "precleaned": precleaned,
                   "hi3dBoxJob": (out or {}).get("id") if not reused else None,
                   "gpuPrepare": prepared_report or {}},
            precleaned=precleaned,
            skip_host_clean=bool(
                prepared_report
                and (prepared_report.get("hostClean") is False or prepared_report.get("windingConsistent"))
            ),
            face_cap=int(settings["target_faces"]) or hi3d_face_ceiling(),
        )
        return

    emit(14 if not views else 22, "Removing background")
    image = Image.open(mesh_input).convert("RGB")
    if max(image.size) > max_side:
        image.thumbnail((max_side, max_side), Image.LANCZOS)
    import rembg
    from tsr.utils import remove_background, resize_foreground

    session = rembg.new_session("u2netp")
    cut = remove_background(image, session)
    cut = resize_foreground(cut, 0.85)
    arr = np.array(cut).astype(np.float32) / 255.0
    arr = arr[:, :, :3] * arr[:, :, 3:4] + (1 - arr[:, :, 3:4]) * 0.5
    input_img = Image.fromarray((arr * 255.0).astype(np.uint8))

    emit(14, "Loading TripoSR model")
    import torch
    from tsr.system import TSR

    torch.set_num_threads(max(1, min(4, os.cpu_count() or 1)))
    model = TSR.from_pretrained(WEIGHTS, config_name="config.yaml", weight_name="model.ckpt")
    model.renderer.set_chunk_size(4096 if resolution >= 224 else 16384 if resolution <= 128 else 8192)
    model.to("cpu")
    model.eval()

    emit(24, "Reconstructing 3D shape")
    with torch.inference_mode():
        scene_codes = model([input_img], device="cpu")

    emit(56, f"Extracting mesh ({resolution}³)")
    with torch.inference_mode():
        meshes = model.extract_mesh(scene_codes, True, resolution=resolution)
    mesh = meshes[0]
    emit(78, "Repairing mesh")
    mesh = clean_mesh(mesh)

    stats, files = _finalize_export(
        mesh, opts, args.dir, target_mm, base, detail, base_cut_mm, started, resolution, flux_note, "TripoSR", files, views or None, resolution >= 224
    )
    return


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        import traceback

        traceback.print_exc()
        fail(f"{type(exc).__name__}: {exc}")
