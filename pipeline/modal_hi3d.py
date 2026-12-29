#!/usr/bin/env python3
"""Run Modefy Hi3D jobs in a one-shot Modal H200 Sandbox.

Run this helper with .venv-modal/bin/python (Python 3.11+, modal==1.7.1). The
SDK is imported lazily so the pure lifecycle helpers also import under the
host .venv's Python 3.9.

    run        uploads the photo to hi3d-jobs/<job-id>/input.*, reuses a verified
               local or remote result without a Sandbox, or creates one Sandbox
               with the named image, gpu="H200", runtime="gvisor", the persistent
               Volume at /data and an explicit timeout. modal-sandbox.json moves
               atomically through creating -> running -> terminated; modal-cancel
               is honored before and after creation; the Sandbox is terminated in
               finally; the remote per-job folder is deleted only after the local
               result or failure log is verified.
    terminate  idempotently stops a job: terminates the recorded Sandbox, or
               writes the modal-cancel marker while the runner is still creating.
    inspect    prints the sidecar, live Sandbox status and remote job folder.
    build-image  builds docker-hi3d/Dockerfile with BAKE_WEIGHTS=0 on linux/amd64
               and publishes the named image modefy-hi3d-runtime.
    seed       runs /app/bake_weights.py in a Python 3.11 CPU Modal function
               against Volume v2 modefy-hi3d-data, verifies and commits it.
    doctor     verifies the image, the Volume, all five weight groups and that
               /opt/hi3d-models/Hi3Dv1.0 is not baked into the image.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_APP_NAME = "modefy-hi3d"
DEFAULT_IMAGE_NAME = "modefy-hi3d-runtime"
DEFAULT_VOLUME_NAME = "modefy-hi3d-data"
DEFAULT_TIMEOUT = 1800
DEFAULT_GPU = "H200"
MODAL_GPU_CHOICES = ("H200", "B300")
DEFAULT_B300_IMAGE = "ghcr.io/defyracks-hue/modefy-hi3d:b300"
WAIT_GRACE_SECONDS = 120
VOLUME_MOUNT = "/data"
JOB_ROOT = "hi3d-jobs"
SANDBOX_JOB_ROOT = f"{VOLUME_MOUNT}/{JOB_ROOT}"
SANDBOX_WEIGHTS_DIR = f"{SANDBOX_JOB_ROOT}/weights"
MANIFEST_PATH = f"{JOB_ROOT}/weights/hy3dgen/bake-manifest.json"
MANIFEST_CONTAINER_PATH = f"{VOLUME_MOUNT}/{MANIFEST_PATH}"
DEFAULT_DOCKERFILE = Path(__file__).resolve().parent.parent / "docker-hi3d" / "Dockerfile"
DEFAULT_CONTEXT_DIR = DEFAULT_DOCKERFILE.parent
BAKE_WEIGHTS_SCRIPT = DEFAULT_CONTEXT_DIR / "bake_weights.py"
SEED_IMAGE_PYTHON = "3.11"
BUILD_PLATFORM = "linux/amd64"
# Modal's builder OOM-kills the flash-attn compile when the Dockerfile default
# MAX_JOBS=64 fans nvcc out across four CUDA architectures; cap it for Modal.
BUILD_ARGS = {"BAKE_WEIGHTS": "0", "FLASH_ATTN_MAX_JOBS": "4"}
SEED_TIMEOUT = 3600
DOCTOR_TIMEOUT = 900
DOCTOR_MARKER = "@@DOCTOR "
BAKED_IMAGE_PATHS = (
    "/opt/hi3d-models/Hi3Dv1.0",
    "/root/.cache/hy3dgen/bake-manifest.json",
    "/opt/u2net-models/u2net.onnx",
)
SPARC3D_FILES = (
    "model_index.json",
    "scheduler/scheduler_config.json",
    "vae/config.json",
    "vae/model.safetensors",
    "transformer_512/config.json",
    "transformer_512/model.safetensors",
    "transformer_1024/config.json",
    "transformer_1024/model.safetensors",
)
COARSE_FILES = (
    "hunyuan3d-dit-v2-mini-turbo/config.yaml",
    "hunyuan3d-dit-v2-mini-turbo/model.fp16.safetensors",
)
ENCODER_FILES = ("config.json", "model.safetensors", "preprocessor_config.json")
WEIGHT_GROUP_SPECS = (
    ("hi3d", "hi3d-official/Hi3Dv1.0", f"{JOB_ROOT}/weights/hi3d", SPARC3D_FILES),
    (
        "coarse",
        "tencent/Hunyuan3D-2mini",
        f"{JOB_ROOT}/weights/hy3dgen/tencent/Hunyuan3D-2mini",
        COARSE_FILES,
    ),
    (
        "dino",
        "facebook/dinov2-large",
        f"{JOB_ROOT}/weights/hy3dgen/local/facebook/dinov2-large",
        ENCODER_FILES,
    ),
    (
        "clip",
        "openai/clip-vit-large-patch14",
        f"{JOB_ROOT}/weights/hy3dgen/local/openai/clip-vit-large-patch14",
        ENCODER_FILES,
    ),
    ("u2net", "rembg/u2net.onnx", f"{JOB_ROOT}/weights/u2net", ("u2net.onnx",)),
)
WEIGHT_GROUP_NAMES = tuple(spec[0] for spec in WEIGHT_GROUP_SPECS)
JOB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
GLB_NAME = "hi3d_refined.glb"
FAILURE_LOG_NAME = "hi3d_modal_failure.log"
REMOTE_RESULT_NAME = "result.json"
REMOTE_GLB_NAME = "refined.glb"
REMOTE_WORKER_LOG = "job.log"
SIDECAR_NAME = "modal-sandbox.json"
CANCEL_NAME = "modal-cancel"
SECRET_ENV_NAMES = ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET")
REDACTED = "[REDACTED]"


class ModalJobError(Exception):
    pass


class _Cancelled(Exception):
    pass


class Redactor:
    """Replace configured token values in anything that may reach a log or file."""

    def __init__(self, secrets: list[str] | None = None):
        values = [secret for secret in (secrets or []) if isinstance(secret, str) and len(secret) >= 4]
        self._secrets = sorted(set(values), key=len, reverse=True)

    def __call__(self, text: Any) -> str:
        result = str(text)
        for secret in self._secrets:
            result = result.replace(secret, REDACTED)
        return result


def redactor_from_env(extra: list[str] | None = None) -> Redactor:
    return Redactor([os.environ.get(name, "") for name in SECRET_ENV_NAMES] + list(extra or []))


def app_name() -> str:
    return (os.environ.get("MODAL_APP_NAME") or DEFAULT_APP_NAME).strip() or DEFAULT_APP_NAME


def image_name() -> str:
    return (os.environ.get("MODAL_IMAGE_NAME") or DEFAULT_IMAGE_NAME).strip() or DEFAULT_IMAGE_NAME


def modal_gpu() -> str:
    raw = (os.environ.get("MODAL_GPU") or DEFAULT_GPU).strip().upper()
    if raw in ("H200", "H200-SXM"):
        return "H200"
    if raw == "B300":
        return "B300"
    raise ModalJobError(
        f"MODAL_GPU={raw!r} is not supported; expected one of {', '.join(MODAL_GPU_CHOICES)}"
    )


def b300_image() -> str:
    return (os.environ.get("MODAL_B300_IMAGE") or DEFAULT_B300_IMAGE).strip() or DEFAULT_B300_IMAGE


_DIGEST_CACHE: dict[str, str | None] = {}


def _ghcr_digest(ref: str) -> str | None:
    import json
    import urllib.request

    if "@sha256:" in ref or not ref.startswith("ghcr.io/"):
        return None
    repo, sep, tag = ref[len("ghcr.io/"):].rpartition(":")
    if not sep or not repo or not tag:
        return None
    token_url = f"https://ghcr.io/token?scope=repository:{repo}:pull&service=ghcr.io"
    with urllib.request.urlopen(token_url, timeout=8) as response:
        token = json.load(response).get("token")
    if not token:
        return None
    request = urllib.request.Request(
        f"https://ghcr.io/v2/{repo}/manifests/{tag}",
        method="HEAD",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.oci.image.index.v1+json,"
            "application/vnd.docker.distribution.manifest.list.v2+json,"
            "application/vnd.docker.distribution.manifest.v2+json",
        },
    )
    with urllib.request.urlopen(request, timeout=8) as response:
        digest = response.headers.get("Docker-Content-Digest")
    return digest.strip() if isinstance(digest, str) and digest.strip() else None


def pinned_b300_image(ref: str) -> str:
    """Pin a GHCR tag to its current digest so Modal's image cache refreshes."""
    if os.environ.get("MODAL_RESOLVE_DIGEST", "1") == "0":
        return ref
    if "@sha256:" in ref:
        return ref
    if ref not in _DIGEST_CACHE:
        try:
            _DIGEST_CACHE[ref] = _ghcr_digest(ref)
        except Exception:
            _DIGEST_CACHE[ref] = None
    digest = _DIGEST_CACHE.get(ref)
    return f"{ref}@{digest}" if digest else ref


def runtime_image(modal, gpu: str, override: str | None = None):
    if gpu == "B300":
        return modal.Image.from_registry(pinned_b300_image(override or b300_image()))
    return modal.Image.from_name(override or image_name())


def volume_name() -> str:
    return (os.environ.get("MODAL_VOLUME_NAME") or DEFAULT_VOLUME_NAME).strip() or DEFAULT_VOLUME_NAME


def sandbox_timeout(override: int | None = None) -> int:
    if override is not None:
        value = int(override)
    else:
        raw = os.environ.get("MODAL_SANDBOX_TIMEOUT", "") or str(DEFAULT_TIMEOUT)
        try:
            value = int(float(raw))
        except ValueError as exc:
            raise ModalJobError(f"MODAL_SANDBOX_TIMEOUT={raw!r} is not a number") from exc
    if value <= 0:
        raise ModalJobError("the Sandbox timeout must be a positive number of seconds")
    return value


def poll_seconds() -> float:
    try:
        value = float(os.environ.get("MODAL_POLL_SECONDS", "2") or 2)
    except ValueError:
        value = 2.0
    return max(0.01, value)


def weights_env() -> dict[str, str]:
    root = f"{SANDBOX_WEIGHTS_DIR}/hy3dgen"
    return {
        "BAKE_ROOT": root,
        "BAKE_SPARC3D_DIR": f"{SANDBOX_WEIGHTS_DIR}/hi3d",
        "HY3DGEN_MODELS": root,
        "U2NET_HOME": f"{SANDBOX_WEIGHTS_DIR}/u2net",
        "HI3D_MODEL": f"{SANDBOX_WEIGHTS_DIR}/hi3d",
        "HI3D_DINO_MODEL": f"{root}/local/facebook/dinov2-large",
        "HI3D_CLIP_MODEL": f"{root}/local/openai/clip-vit-large-patch14",
        "HF_HOME": f"{SANDBOX_WEIGHTS_DIR}/hf",
    }


def seed_env() -> dict[str, str]:
    env = weights_env()
    env.update({"BAKE_PROGRESS": "1", "PYTHONUNBUFFERED": "1"})
    return env


def job_env(gpu: str | None = None) -> dict[str, str]:
    env = weights_env()
    env.update(
        {
            "HI3D_DATA_DIR": SANDBOX_JOB_ROOT,
            "TRITON_CACHE_DIR": f"{SANDBOX_JOB_ROOT}/triton-cache",
            "HI3D_WARM_TRITON": "0",
            "HI3D_LOCAL_FILES_ONLY": "1",
            "HI3D_WEIGHTS_REQUIRED": "1",
            "HI3D_TIMING": "1",
            "TORCHINDUCTOR_CACHE_DIR": f"{SANDBOX_JOB_ROOT}/inductor-cache",
            "PYTHONUNBUFFERED": "1",
        }
    )
    if (gpu or modal_gpu()) == "B300":
        env.setdefault("HI3D_CFG_BATCH", "1")
        env.setdefault("HI3D_SDPA_BACKENDS", "cudnn,flash,efficient,math")
        env.setdefault("HI3D_FP8", os.environ.get("HI3D_FP8", "0"))
        env.setdefault("HI3D_TORCH_COMPILE", os.environ.get("HI3D_TORCH_COMPILE", "0"))
        env.setdefault("HI3D_FAST_LOAD", os.environ.get("HI3D_FAST_LOAD", "1"))
        env.setdefault("HI3D_JOB_OVERLAP", os.environ.get("HI3D_JOB_OVERLAP", "1"))
        env.setdefault("HI3D_JOB_WARMUP", os.environ.get("HI3D_JOB_WARMUP", "1"))
    return env


def validate_job_id(job_id: str) -> str:
    if not JOB_ID_RE.fullmatch(job_id or "") or job_id in {".", ".."}:
        raise ModalJobError(
            "job_id must start with an alphanumeric character, not be a dot segment, "
            "and match [A-Za-z0-9][A-Za-z0-9._-]{0,79}"
        )
    return job_id


def sandbox_name_for(job_id: str) -> str:
    """A unique Modal Sandbox name of at most 63 characters for a job id."""
    validate_job_id(job_id)
    if len(job_id) <= 40:
        return f"modefy-hi3d-{job_id}"
    digest = hashlib.sha256(job_id.encode("utf-8")).hexdigest()[:10]
    return f"modefy-hi3d-{job_id[:40]}-{digest}"


def volume_job_dir(job_id: str) -> str:
    return f"{JOB_ROOT}/{validate_job_id(job_id)}"


def sandbox_job_dir(job_id: str) -> str:
    return f"{SANDBOX_JOB_ROOT}/{validate_job_id(job_id)}"


def remote_input_path(job_id: str, input_path: Path) -> str:
    suffix = Path(input_path).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        suffix = ".png"
    return f"{volume_job_dir(job_id)}/input{suffix}"


def sidecar_path(job_dir: Path) -> Path:
    return Path(job_dir) / SIDECAR_NAME


def cancel_path(job_dir: Path) -> Path:
    return Path(job_dir) / CANCEL_NAME


def atomic_write_text(path: Path, content: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def write_sidecar(
    job_dir: Path,
    *,
    job_id: str,
    state: str,
    sandbox_id: str | None = None,
    sandbox_name: str | None = None,
    timeout: int | None = None,
    error: str | None = None,
    exit_code: int | None = None,
    reused: bool = False,
    started_at: float | None = None,
    cleanup: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = {
        "jobId": job_id,
        "state": state,
        "sandboxId": sandbox_id,
        "sandboxName": sandbox_name,
        "timeout": timeout,
        "exitCode": exit_code,
        "error": error,
        "reused": bool(reused),
        "startedAt": started_at,
        "updatedAt": time.time(),
    }
    if cleanup is not None:
        payload["cleanup"] = cleanup
    atomic_write_json(sidecar_path(job_dir), payload)
    return payload


def read_sidecar(job_dir: Path | None) -> dict[str, Any] | None:
    if not job_dir:
        return None
    try:
        raw = json.loads(sidecar_path(job_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def settings_sha256(settings: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(settings).encode("utf-8")).hexdigest()


def load_settings(raw: str | None) -> dict[str, Any]:
    text = (raw or "").strip()
    if not text:
        return {}
    path = Path(text)
    value: Any
    if text.startswith("{") or not path.is_file():
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise ModalJobError(f"--settings-json must be JSON or a readable file: {exc}") from exc
    else:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ModalJobError(f"--settings-json {path} is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ModalJobError("--settings-json must be a JSON object")
    return value


def modal_url(job_id: str, sandbox_id: str | None) -> str:
    if sandbox_id:
        return f"modal://{app_name()}/sandboxes/{sandbox_id}"
    return f"modal://{app_name()}/jobs/{job_id}"


class _DiscardStream:
    def write(self, text: str) -> int:
        return len(text)

    def flush(self) -> None:
        pass


_DISCARD_STREAM = _DiscardStream()


def _write_protocol_line(line: str, *, stderr: bool = False) -> None:
    """Write one helper protocol line; a closed caller pipe must not abort cleanup."""
    stream = sys.stderr if stderr else sys.stdout
    try:
        print(line, file=stream, flush=True)
    except (BrokenPipeError, OSError):
        # The parent stopped reading (cancel/stall). Drop the dead stream so
        # cleanup can finish and shutdown does not raise EPIPE.
        if stderr:
            sys.stderr = _DISCARD_STREAM
        else:
            sys.stdout = _DISCARD_STREAM


def emit_progress(pct: int, message: str) -> None:
    _write_protocol_line(f"@@PROGRESS {int(pct)} {message}")


def emit_result(payload: dict[str, Any]) -> None:
    _write_protocol_line("@@RESULT " + json.dumps(payload, sort_keys=True))


def emit_error(message: str) -> None:
    _write_protocol_line("@@ERROR " + message)
    _write_protocol_line(message, stderr=True)


def _load_modal():
    try:
        import modal
    except ImportError as exc:
        raise ModalJobError(
            "the Modal SDK is not installed for this interpreter; run this helper "
            "with .venv-modal/bin/python (modal==1.7.1, Python 3.11+)"
        ) from exc
    return modal


def _exception_name(exc: BaseException) -> str:
    return type(exc).__name__


def _is_not_found(exc: BaseException, modal) -> bool:
    exception_mod = getattr(modal, "exception", None)
    not_found = getattr(exception_mod, "NotFoundError", None)
    return _exception_name(exc) == "NotFoundError" or (isinstance(not_found, type) and isinstance(exc, not_found))


def _is_auth_error(exc: BaseException, modal) -> bool:
    exception_mod = getattr(modal, "exception", None)
    auth_error = getattr(exception_mod, "AuthError", None)
    return _exception_name(exc) == "AuthError" or (isinstance(auth_error, type) and isinstance(exc, auth_error))


def _auth_error_message(exc: BaseException, redact: Redactor) -> str:
    return redact(
        "Modal authentication failed: set MODAL_TOKEN_ID and MODAL_TOKEN_SECRET "
        f"(or configure them in Modefy settings). {type(exc).__name__}: {exc}"
    )


def seed_command(volume: str | None = None) -> str:
    name = volume or volume_name()
    command = "python pipeline/modal_hi3d.py seed"
    if name != DEFAULT_VOLUME_NAME:
        command += f" --volume {name}"
    return command


def _volume_missing_message(volume: str) -> str:
    return f"the Modal Volume {volume!r} does not exist; seed it with `{seed_command(volume)}`"


def _manifest_missing_message(volume: str) -> str:
    return (
        f"the Modal Volume {volume!r} has no weight manifest at {MANIFEST_CONTAINER_PATH}; "
        f"seed it with `{seed_command(volume)}`"
    )


def _valid_manifest_entry(files: Any, name: str) -> int | None:
    if not isinstance(files, dict):
        return None
    entry = files.get(name)
    if not isinstance(entry, (list, tuple)) or len(entry) != 2:
        return None
    size, digest = entry
    try:
        size_int = int(size)
    except (TypeError, ValueError):
        return None
    if size_int <= 0 or not isinstance(digest, str) or not digest.strip():
        return None
    return size_int


def manifest_weight_report(manifest: Any) -> dict[str, dict[str, Any]]:
    source = manifest if isinstance(manifest, dict) else {}
    report: dict[str, dict[str, Any]] = {}
    for name, repo, path, files in WEIGHT_GROUP_SPECS:
        entry = source.get(repo)
        recorded = entry.get("files") if isinstance(entry, dict) else None
        missing = [filename for filename in files if _valid_manifest_entry(recorded, filename) is None]
        report[name] = {
            "repo": repo,
            "path": f"{VOLUME_MOUNT}/{path}",
            "files": len(files),
            "present": not missing,
            "missing": missing,
        }
    return report


def _listed_sizes(entries: Any, root: str) -> dict[str, int]:
    sizes: dict[str, int] = {}
    prefix = root.rstrip("/") + "/"
    for entry in entries or []:
        raw = str(getattr(entry, "path", entry)).lstrip("/")
        if raw.startswith(prefix):
            relative = raw[len(prefix) :]
        elif raw == root or raw.startswith(root):
            continue
        else:
            relative = raw
        if not relative:
            continue
        try:
            sizes[relative] = int(getattr(entry, "size", 0) or 0)
        except (TypeError, ValueError):
            continue
    return sizes


def volume_weight_report(volume_obj, manifest: Any) -> dict[str, dict[str, Any]]:
    source = manifest if isinstance(manifest, dict) else {}
    report = manifest_weight_report(source)
    for name, repo, path, files in WEIGHT_GROUP_SPECS:
        group = report[name]
        group["missingInVolume"] = []
        try:
            entries = volume_obj.listdir(path, recursive=True) if volume_obj is not None else []
        except FileNotFoundError:
            entries = []
        sizes = _listed_sizes(entries, path)
        recorded = source.get(repo, {}).get("files") if isinstance(source.get(repo), dict) else None
        missing_volume = []
        for filename in files:
            expected = _valid_manifest_entry(recorded, filename)
            actual = sizes.get(filename)
            if expected is None or actual is None or actual != expected:
                missing_volume.append(filename)
        group["missingInVolume"] = missing_volume
        group["present"] = bool(group["present"] and not missing_volume)
    return report


def _doctor_script() -> str:
    return "\n".join(
        [
            "import json, os, subprocess, sys",
            f"baked = [p for p in {list(BAKED_IMAGE_PATHS)!r} if os.path.exists(p)]",
            f"manifest_exists = os.path.isfile({MANIFEST_CONTAINER_PATH!r})",
            "bake_exists = os.path.isfile('/app/bake_weights.py')",
            "worker_exists = os.path.isfile('/app/modal_job.py')",
            "bg_imports = {}",
            "bg_errors = []",
            "for _module in ('rembg', 'onnxruntime'):",
            "    try:",
            "        __import__(_module)",
            "        bg_imports[_module] = True",
            "    except Exception as _exc:",
            "        bg_imports[_module] = False",
            "        bg_errors.append(f'{_module}: {type(_exc).__name__}: {_exc}')",
            "bg_error = '; '.join(bg_errors)",
            "code = None",
            "out = ''",
            "if manifest_exists and bake_exists:",
            "    proc = subprocess.run([sys.executable, '/app/bake_weights.py', '--verify'], "
            "stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)",
            "    code = proc.returncode",
            "    out = proc.stdout[-8000:]",
            "print(" + repr(DOCTOR_MARKER) + " + json.dumps({'baked_in_image': bool(baked), "
            "'baked_paths': baked, 'manifestExists': manifest_exists, "
            "'bakeScriptExists': bake_exists, 'workerExists': worker_exists, "
            "'backgroundImports': bg_imports, 'backgroundError': bg_error, "
            "'verifyExitCode': code, 'verifyOutput': out}))",
        ]
    ) + "\n"


def _parse_doctor_output(output: str) -> dict[str, Any] | None:
    for line in reversed((output or "").splitlines()):
        line = line.strip()
        if not line.startswith(DOCTOR_MARKER):
            continue
        try:
            value = json.loads(line[len(DOCTOR_MARKER) :])
        except ValueError:
            return None
        return value if isinstance(value, dict) else None
    return None


def _stream_text(stream: Any) -> str:
    if stream is None:
        return ""
    try:
        data = stream.read()
    except Exception:
        return ""
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return str(data)


def open_volume(modal, name: str):
    return modal.Volume.from_name(name, create_if_missing=True, version=2)


def seed_image(modal):
    """A small Python 3.11 CPU image that runs /app/bake_weights.py; Modal
    Functions do not support the Python 3.10 runtime image used by Sandboxes."""
    return (
        modal.Image.debian_slim(python_version=SEED_IMAGE_PYTHON)
        .pip_install("huggingface_hub")
        .add_local_file(str(BAKE_WEIGHTS_SCRIPT), "/app/bake_weights.py", copy=True)
    )


def read_remote_file(volume, path: str) -> bytes | None:
    chunks: list[bytes] = []
    try:
        for chunk in volume.read_file(path):
            chunks.append(chunk)
    except FileNotFoundError:
        return None
    return b"".join(chunks)


def read_remote_json(volume, path: str) -> dict[str, Any] | None:
    data = read_remote_file(volume, path)
    if data is None:
        return None
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def download_remote_file(volume, remote_path: str, dest: Path) -> tuple[int, str]:
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    digest = hashlib.sha256()
    size = 0
    try:
        with tmp.open("wb") as handle:
            for chunk in volume.read_file(remote_path):
                handle.write(chunk)
                digest.update(chunk)
                size += len(chunk)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, dest)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return size, digest.hexdigest()


def _entries_within(entries, remote_dir: str) -> list:
    prefix = remote_dir.rstrip("/") + "/"
    matched = []
    for entry in entries:
        path = getattr(entry, "path", str(entry))
        if path == remote_dir or path.startswith(prefix):
            matched.append(entry)
    return matched


def _is_missing_remote_path(exc: BaseException) -> bool:
    """True when the Volume API says the job folder itself is missing."""
    if isinstance(exc, FileNotFoundError) or getattr(exc, "errno", None) == errno.ENOENT:
        return True
    if type(exc).__name__ != "NotFoundError":
        return False
    lowered = str(exc).lower()
    if "path" in lowered:
        return True
    if "volume" in lowered and ("not found" in lowered or "does not exist" in lowered):
        return False
    return True


def remove_remote_job_dir(volume, job_id: str) -> list[str]:
    """Delete hi3d-jobs/<job-id>; return [] only when it is verifiably gone."""
    remote_dir = volume_job_dir(job_id)
    try:
        volume.remove_file(remote_dir, recursive=True)
    except Exception as exc:
        if not _is_missing_remote_path(exc):
            raise
    try:
        entries = volume.listdir(remote_dir, recursive=True)
    except Exception as exc:
        if not _is_missing_remote_path(exc):
            raise
        entries = []
    return [getattr(entry, "path", str(entry)) for entry in _entries_within(entries, remote_dir)]


def _remote_result_mismatch(result: dict[str, Any], job_id: str, input_sha: str, settings_sha: str) -> str | None:
    if result.get("jobId") != job_id:
        return f"remote result.json belongs to job {result.get('jobId')!r}, not {job_id!r}"
    if result.get("inputSha256") != input_sha:
        return "remote result.json is stale: the input image hash does not match"
    if result.get("settingsSha256") != settings_sha:
        return "remote result.json is stale: the Hi3D settings hash does not match"
    return None


def _verify_and_copy_glb(
    volume,
    remote_dir: str,
    result: dict[str, Any],
    dest: Path,
) -> tuple[int, str]:
    glb_name = str(result.get("glb") or REMOTE_GLB_NAME)
    if not re.fullmatch(r"[A-Za-z0-9._-]+", glb_name) or glb_name in {".", ".."}:
        raise ModalJobError(f"worker result named an unsafe GLB path {glb_name!r}")
    dest = Path(dest)
    try:
        size, digest = download_remote_file(volume, f"{remote_dir}/{glb_name}", dest)
        if size <= 0 or not dest.is_file() or dest.stat().st_size != size:
            raise ModalJobError("the downloaded refined GLB is missing or empty")
        expected_bytes = result.get("glbBytes")
        if expected_bytes is not None:
            try:
                expected_int = int(expected_bytes)
            except (TypeError, ValueError):
                expected_int = -1
            if expected_int != size:
                raise ModalJobError(
                    f"GLB size mismatch: downloaded {size} bytes, worker recorded {expected_bytes}"
                )
        expected_sha = str(result.get("glbSha256") or "")
        if not expected_sha:
            raise ModalJobError(
                "worker result did not record the GLB sha256, so the copy cannot be verified"
            )
        if digest != expected_sha:
            raise ModalJobError("GLB sha256 mismatch after download")
        if sha256_file(dest) != expected_sha:
            raise ModalJobError("GLB sha256 mismatch after writing")
    except Exception:
        try:
            dest.unlink()
        except OSError:
            pass
        raise
    return size, digest


def _write_local_artifacts(
    job_dir: Path,
    *,
    input_sha: str,
    settings: dict[str, Any],
    job_id: str,
    sandbox_id: str | None,
    prepare: Any,
    scheduler: str,
    glb_bytes: int,
    glb_sha: str,
    timings: Any = None,
) -> dict[str, Any]:
    url = modal_url(job_id, sandbox_id)
    meta = {
        "input": input_sha,
        "settings": settings,
        "settingsSha256": settings_sha256(settings),
        "id": job_id,
        "url": url,
        "sandboxId": sandbox_id,
        "prepare": prepare if isinstance(prepare, dict) else {},
        "scheduler": scheduler,
        "timings": timings if isinstance(timings, dict) else None,
        "glbBytes": glb_bytes,
        "glbSha256": glb_sha,
    }
    atomic_write_json(job_dir / f"{GLB_NAME}.json", meta)
    remote = {
        "backend": "modal",
        "remote_id": job_id,
        "base": f"modal://{app_name()}",
        "url": url,
        "sandbox_id": sandbox_id,
        "status": "done",
        "updated": time.time(),
    }
    atomic_write_json(job_dir / "hi3d_remote.json", remote)
    return {
        "glb": str(job_dir / GLB_NAME),
        "id": job_id,
        "url": url,
        "prepare": meta["prepare"],
        "scheduler": scheduler,
        "timings": meta["timings"],
        "sandboxId": sandbox_id,
        "reused": False,
        "bytes": glb_bytes,
        "sha256": glb_sha,
    }


def _local_artifact_match(job_dir: Path, input_sha: str, settings_sha: str) -> dict[str, Any] | None:
    glb = job_dir / GLB_NAME
    if not glb.is_file() or glb.stat().st_size == 0:
        return None
    try:
        meta = json.loads((job_dir / f"{GLB_NAME}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    if meta.get("input") != input_sha or meta.get("settingsSha256") != settings_sha:
        return None
    recorded = str(meta.get("glbSha256") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", recorded):
        return None
    if sha256_file(glb) != recorded:
        return None
    recorded_bytes = meta.get("glbBytes")
    if recorded_bytes is not None:
        try:
            if int(recorded_bytes) != glb.stat().st_size:
                return None
        except (TypeError, ValueError):
            return None
    return meta


def _sandbox_status_fields(sb) -> dict[str, Any]:
    try:
        status = sb.status()
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"}
    state = getattr(status, "state", None)
    return {
        "state": getattr(status, "state_name", None) or (getattr(state, "value", None) or str(state)),
        "exitCode": getattr(status, "exit_code", None),
        "terminationReason": getattr(status, "termination_reason_name", None),
        "message": getattr(status, "message", None),
        "isRunning": bool(getattr(status, "is_running", False)),
    }


def _sandbox_output(sb) -> str:
    parts: list[str] = []
    for stream_name in ("stdout", "stderr"):
        try:
            stream = getattr(sb, stream_name, None)
            if stream is None:
                continue
            data = stream.read()
            if data:
                text = data if isinstance(data, str) else data.decode("utf-8", "replace")
                parts.append(f"--- {stream_name} ---\n{text[-8000:]}")
        except Exception:
            continue
    return "\n".join(parts)


def _write_failure_log(
    job_dir: Path,
    *,
    job_id: str,
    error: str,
    redact: Redactor,
    volume=None,
    remote_dir: str | None = None,
    remote_result: dict[str, Any] | None = None,
    status: dict[str, Any] | None = None,
    sandbox_output: str = "",
) -> Path:
    sections: list[str] = []
    remote_log = None
    if volume is not None and remote_dir:
        try:
            remote_log = read_remote_file(volume, f"{remote_dir}/{REMOTE_WORKER_LOG}")
        except Exception:
            remote_log = None
    if remote_log:
        sections.append("--- remote job.log ---\n" + remote_log.decode("utf-8", "replace"))
    if remote_result is not None:
        sections.append("--- remote result.json ---\n" + json.dumps(remote_result, indent=2, sort_keys=True))
    if sandbox_output and not remote_log:
        sections.append(sandbox_output)
    sections.append(
        "--- lifecycle ---\n"
        f"job={job_id} exit={None if status is None else status.get('exitCode')} "
        f"status={json.dumps(status or {}, sort_keys=True)}"
    )
    sections.append(f"error: {error}")
    content = redact("\n".join(sections).rstrip() + "\n")
    path = job_dir / FAILURE_LOG_NAME
    atomic_write_text(path, content)
    if not path.is_file() or path.stat().st_size <= 0:
        raise ModalJobError(f"failure log {path} was not written")
    return path


def _append_failure_log(path: Path, line: str, redact: Redactor) -> None:
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    atomic_write_text(path, redact(existing + line.rstrip() + "\n"))


def _remove_remote_job(volume, job_id: str, redact: Redactor) -> dict[str, Any]:
    remote_dir = volume_job_dir(job_id)
    try:
        leftover = remove_remote_job_dir(volume, job_id)
    except Exception as exc:
        return {
            "ok": False,
            "path": remote_dir,
            "error": redact(f"remote cleanup failed for {remote_dir}: {type(exc).__name__}: {exc}"),
        }
    if leftover:
        return {
            "ok": False,
            "path": remote_dir,
            "error": redact(f"remote cleanup left {len(leftover)} file(s) under {remote_dir}"),
        }
    return {"ok": True, "path": remote_dir}


def _cleanup_remote(volume, job_id: str, redact: Redactor) -> str | None:
    emit_progress(96, "Cleaning up the Modal job folder")
    status = _remove_remote_job(volume, job_id, redact)
    return None if status["ok"] else status["error"]


def _cleanup_remote_report(modal, job_id: str, redact: Redactor) -> dict[str, Any]:
    remote_dir = volume_job_dir(job_id)
    try:
        modal = modal or _load_modal()
        volume = open_volume(modal, volume_name())
    except Exception as exc:
        return {
            "ok": False,
            "path": remote_dir,
            "error": redact(f"remote cleanup failed for {remote_dir}: {type(exc).__name__}: {exc}"),
        }
    return _remove_remote_job(volume, job_id, redact)


def run_job(
    *,
    job_id: str,
    input_path: Path,
    job_dir: Path,
    settings: dict[str, Any],
    timeout: int | None = None,
    app: str | None = None,
    image: str | None = None,
    volume: str | None = None,
    redact: Redactor | None = None,
) -> int:
    """Run or reuse one Modal H200 job; returns 0 on success and 1 on failure."""
    redact = redact or redactor_from_env()
    validate_job_id(job_id)
    input_path = Path(input_path)
    job_dir = Path(job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)

    app_n = app or app_name()
    gpu = modal_gpu()
    image_n = image or (b300_image() if gpu == "B300" else image_name())
    volume_n = volume or volume_name()
    timeout_s = sandbox_timeout(timeout)
    settings_d = dict(settings or {})
    settings_sha = settings_sha256(settings_d)
    settings_arg = canonical_json(settings_d)
    sandbox_name = sandbox_name_for(job_id)
    remote_dir = volume_job_dir(job_id)
    remote_result_path = f"{remote_dir}/{REMOTE_RESULT_NAME}"
    sandbox_dir = sandbox_job_dir(job_id)
    started_at = time.time()

    prior = read_sidecar(job_dir)
    prior_sandbox_id = str(prior["sandboxId"]).strip() if prior and prior.get("sandboxId") else None
    prior_active = bool(
        prior
        and prior.get("jobId") == job_id
        and prior.get("state") in {"creating", "running"}
        and prior_sandbox_id
    )
    prior_sandbox_name = str(prior.get("sandboxName") or sandbox_name) if prior else sandbox_name
    prior_timeout = prior.get("timeout") if prior else timeout_s
    prior_started_at = prior.get("startedAt") if prior else started_at
    prior_reused = bool(prior.get("reused")) if prior else False
    prior_resolved = not prior_active
    prior_handle = None
    terminated_prior_id: str | None = None

    def cancel_requested() -> bool:
        return cancel_path(job_dir).exists()

    def clear_cancel() -> None:
        try:
            cancel_path(job_dir).unlink()
        except OSError:
            pass

    def resolved_prior_id() -> str | None:
        if terminated_prior_id:
            return terminated_prior_id
        if prior_active and prior_resolved:
            return prior_sandbox_id
        return None

    def cleanup_record(error: str | None) -> dict[str, Any]:
        record: dict[str, Any] = {"ok": error is None, "path": remote_dir}
        if error:
            record["error"] = redact(error)
        return record

    def finish_sidecar(
        *,
        error: str | None,
        exit_code: int | None,
        sandbox_id: str | None = None,
        reused: bool = False,
        state: str = "terminated",
        cleanup: dict[str, Any] | None = None,
    ) -> None:
        if prior_active and not prior_resolved:
            write_sidecar(
                job_dir,
                job_id=job_id,
                state="running",
                sandbox_id=prior_sandbox_id,
                sandbox_name=prior_sandbox_name,
                timeout=prior_timeout if isinstance(prior_timeout, int) else timeout_s,
                error=error,
                exit_code=None,
                reused=prior_reused,
                started_at=prior_started_at
                if isinstance(prior_started_at, (int, float))
                else started_at,
                cleanup=cleanup,
            )
            return
        write_sidecar(
            job_dir,
            job_id=job_id,
            state=state,
            sandbox_id=sandbox_id,
            sandbox_name=sandbox_name,
            timeout=timeout_s,
            error=error,
            exit_code=exit_code,
            reused=reused,
            started_at=started_at,
            cleanup=cleanup,
        )

    def fail_before_start(message: str, *, reused: bool = False) -> int:
        text = redact(message)
        finish_sidecar(
            error=text,
            exit_code=None,
            sandbox_id=resolved_prior_id(),
            reused=reused,
        )
        emit_error(text)
        return 1

    def handle_cancel_before_start() -> int:
        nonlocal prior_resolved, terminated_prior_id
        if not prior_active:
            clear_cancel()
            return fail_before_start("Modal job cancelled before start")
        try:
            cancel_modal = _load_modal()
        except Exception as exc:
            return fail_before_start(
                f"cancel requested but the Modal SDK could not load to terminate prior "
                f"Sandbox {prior_sandbox_id}: {type(exc).__name__}: {exc}"
            )
        try:
            candidate = cancel_modal.Sandbox.from_id(prior_sandbox_id)
            candidate_status = candidate.status()
        except Exception as exc:
            if _is_not_found(exc, cancel_modal):
                prior_resolved = True
                terminated_prior_id = prior_sandbox_id
                clear_cancel()
                return fail_before_start("Modal job cancelled before start")
            return fail_before_start(
                f"cancel requested but prior Sandbox {prior_sandbox_id} could not be "
                f"inspected: {type(exc).__name__}: {exc}"
            )
        if getattr(candidate_status, "is_running", False):
            try:
                candidate.terminate(wait=True)
            except Exception as exc:
                if not _is_not_found(exc, cancel_modal):
                    return fail_before_start(
                        f"cancel requested but prior Sandbox {prior_sandbox_id} could not be "
                        f"terminated: {type(exc).__name__}: {exc}"
                    )
        prior_resolved = True
        terminated_prior_id = prior_sandbox_id
        clear_cancel()
        return fail_before_start("Modal job cancelled before start")

    if not input_path.is_file():
        return fail_before_start(f"input image not found: {input_path}")
    if cancel_requested():
        return handle_cancel_before_start()

    input_sha = sha256_file(input_path)

    try:
        modal = _load_modal()
        volume_obj = open_volume(modal, volume_n)
    except Exception as exc:
        return fail_before_start(f"{type(exc).__name__}: {exc}")

    def terminate_prior() -> str | None:
        nonlocal prior_resolved, prior_handle, terminated_prior_id
        if prior_handle is None:
            return None
        try:
            prior_handle.terminate(wait=True)
        except Exception as exc:
            if not _is_not_found(exc, modal):
                return redact(
                    f"could not terminate prior Sandbox {prior_sandbox_id}: "
                    f"{type(exc).__name__}: {exc}"
                )
        prior_resolved = True
        terminated_prior_id = prior_sandbox_id
        prior_handle = None
        return None

    def fail_after_modal(message: str, *, reused: bool = False) -> int:
        text = message
        if prior_handle is not None:
            prior_error = terminate_prior()
            if prior_error:
                text = f"{text}; {prior_error}" if text else prior_error
        return fail_before_start(text, reused=reused)

    if prior_active:
        try:
            candidate = modal.Sandbox.from_id(prior_sandbox_id)
            candidate_status = candidate.status()
        except Exception as exc:
            if _is_not_found(exc, modal):
                prior_resolved = True
            else:
                return fail_before_start(
                    f"could not inspect prior Sandbox {prior_sandbox_id}: "
                    f"{type(exc).__name__}: {exc}"
                )
        else:
            if getattr(candidate_status, "is_running", False):
                prior_handle = candidate
            else:
                prior_resolved = True

    local_meta = _local_artifact_match(job_dir, input_sha, settings_sha)
    if local_meta is not None:
        if prior_handle is not None:
            prior_error = terminate_prior()
            if prior_error:
                return fail_before_start(prior_error, reused=True)
        cleanup_error = _cleanup_remote(volume_obj, job_id, redact)
        if cleanup_error:
            try:
                _write_failure_log(
                    job_dir,
                    job_id=job_id,
                    error=cleanup_error,
                    redact=redact,
                    volume=volume_obj,
                    remote_dir=remote_dir,
                )
            except Exception:
                pass
            finish_sidecar(
                sandbox_id=resolved_prior_id() or local_meta.get("sandboxId"),
                error=cleanup_error,
                exit_code=None,
                reused=True,
                cleanup=cleanup_record(cleanup_error),
            )
            emit_error(cleanup_error)
            return 1
        prepare = local_meta.get("prepare") if isinstance(local_meta.get("prepare"), dict) else {}
        scheduler = str(local_meta.get("scheduler") or settings_d.get("scheduler") or "heun")
        sandbox_id = resolved_prior_id() or local_meta.get("sandboxId")
        atomic_write_json(
            job_dir / "hi3d_remote.json",
            {
                "backend": "modal",
                "remote_id": job_id,
                "base": f"modal://{app_name()}",
                "url": modal_url(job_id, sandbox_id),
                "sandbox_id": sandbox_id,
                "status": "done",
                "updated": time.time(),
            },
        )
        finish_sidecar(
            sandbox_id=sandbox_id,
            error=None,
            exit_code=0,
            reused=True,
            cleanup=cleanup_record(None),
        )
        emit_progress(100, "Reusing the refined GLB from the last attempt")
        emit_result(
            {
                "glb": str(job_dir / GLB_NAME),
                "id": job_id,
                "url": modal_url(job_id, sandbox_id),
                "prepare": prepare,
                "scheduler": scheduler,
                "sandboxId": sandbox_id,
                "reused": True,
                "bytes": (job_dir / GLB_NAME).stat().st_size,
                "sha256": local_meta.get("glbSha256") or sha256_file(job_dir / GLB_NAME),
            }
        )
        return 0

    try:
        remote_result = read_remote_json(volume_obj, remote_result_path)
    except Exception as exc:
        return fail_after_modal(
            f"could not read the remote result from the Modal Volume: {type(exc).__name__}: {exc}",
            reused=True,
        )
    if remote_result is not None:
        if prior_handle is not None:
            prior_error = terminate_prior()
            if prior_error:
                return fail_before_start(prior_error, reused=True)
        mismatch = _remote_result_mismatch(remote_result, job_id, input_sha, settings_sha)
        if mismatch:
            return fail_before_start(mismatch, reused=True)
        if not remote_result.get("ok"):
            message = redact(str(remote_result.get("error") or "the Modal worker failed"))
            failure_ok = False
            try:
                _write_failure_log(
                    job_dir,
                    job_id=job_id,
                    error=message,
                    redact=redact,
                    volume=volume_obj,
                    remote_dir=remote_dir,
                    remote_result=remote_result,
                )
                failure_ok = True
            except Exception as exc:
                message = redact(
                    f"{message}; could not save the failure log: {type(exc).__name__}: {exc}"
                )
            if failure_ok:
                cleanup_error = _cleanup_remote(volume_obj, job_id, redact)
            else:
                cleanup_error = "kept the remote folder because the failure log could not be saved"
            if cleanup_error:
                message = redact(f"{message}; {cleanup_error}")
                path = job_dir / FAILURE_LOG_NAME
                if path.is_file():
                    _append_failure_log(path, f"cleanup: {cleanup_error}", redact)
            finish_sidecar(
                sandbox_id=resolved_prior_id(),
                error=message,
                exit_code=remote_result.get("exitCode"),
                reused=True,
                cleanup=cleanup_record(cleanup_error),
            )
            emit_error(message)
            return 1
        try:
            emit_progress(70, "Copying the refined GLB from the last attempt")
            glb_bytes, glb_sha = _verify_and_copy_glb(
                volume_obj, remote_dir, remote_result, job_dir / GLB_NAME
            )
            prepare = remote_result.get("prepare") if isinstance(remote_result.get("prepare"), dict) else {}
            scheduler = str(remote_result.get("scheduler") or settings_d.get("scheduler") or "heun")
            payload = _write_local_artifacts(
                job_dir,
                input_sha=input_sha,
                settings=settings_d,
                job_id=job_id,
                sandbox_id=None,
                prepare=prepare,
                scheduler=scheduler,
                glb_bytes=glb_bytes,
                glb_sha=glb_sha,
                timings=remote_result.get("timings"),
            )
            cleanup_error = _cleanup_remote(volume_obj, job_id, redact)
            if cleanup_error:
                _write_failure_log(
                    job_dir,
                    job_id=job_id,
                    error=cleanup_error,
                    redact=redact,
                    volume=volume_obj,
                    remote_dir=remote_dir,
                )
                finish_sidecar(
                    sandbox_id=resolved_prior_id(),
                    error=cleanup_error,
                    exit_code=remote_result.get("exitCode"),
                    reused=True,
                    cleanup=cleanup_record(cleanup_error),
                )
                emit_error(cleanup_error)
                return 1
        except Exception as exc:
            message = redact(f"{type(exc).__name__}: {exc}")
            failure_ok = False
            try:
                _write_failure_log(
                    job_dir,
                    job_id=job_id,
                    error=message,
                    redact=redact,
                    volume=volume_obj,
                    remote_dir=remote_dir,
                    remote_result=remote_result,
                )
                failure_ok = True
            except Exception:
                failure_ok = False
            if failure_ok:
                cleanup_error = _cleanup_remote(volume_obj, job_id, redact)
                if cleanup_error:
                    message = redact(f"{message}; {cleanup_error}")
            else:
                cleanup_error = "kept the remote folder because the failure log could not be saved"
                message = redact(f"{message}; {cleanup_error}")
            finish_sidecar(
                sandbox_id=resolved_prior_id(),
                error=message,
                exit_code=remote_result.get("exitCode"),
                reused=True,
                cleanup=cleanup_record(cleanup_error),
            )
            emit_error(message)
            return 1
        finish_sidecar(
            sandbox_id=resolved_prior_id(),
            error=None,
            exit_code=0,
            reused=True,
            cleanup=cleanup_record(None),
        )
        emit_progress(100, "Reused the Modal result without starting a Sandbox")
        emit_result(
            {
                **payload,
                "reused": True,
                "sandboxId": None,
            }
        )
        return 0

    try:
        manifest = read_remote_file(volume_obj, MANIFEST_PATH)
    except Exception as exc:
        return fail_after_modal(
            f"could not check the weight manifest on the Modal Volume: {type(exc).__name__}: {exc}"
        )
    if not manifest or not manifest.strip():
        return fail_after_modal(
            f"the Modal Volume {volume_n!r} has no weight manifest at {MANIFEST_PATH}; "
            f"seed it with `python pipeline/modal_hi3d.py seed` before creating a {gpu} Sandbox"
        )

    sb = None
    sandbox_id: str | None = None
    adopted = False
    if prior_handle is not None:
        sb = prior_handle
        sandbox_id = prior_sandbox_id
        adopted = True
        prior_resolved = True
        prior_handle = None

    error: str | None = None
    exit_code: int | None = None
    terminate_error: str | None = None
    remote_touched = False
    remote_result_doc: dict[str, Any] | None = None
    status_fields: dict[str, Any] = {}
    success = False
    result_payload: dict[str, Any] | None = None
    cancel_pending = False

    try:
        if adopted:
            write_sidecar(
                job_dir,
                job_id=job_id,
                state="running",
                sandbox_id=sandbox_id,
                sandbox_name=sandbox_name,
                timeout=timeout_s,
                started_at=started_at,
            )
            emit_progress(15, "Adopted the Sandbox already running for this job")
        else:
            write_sidecar(
                job_dir,
                job_id=job_id,
                state="creating",
                sandbox_id=None,
                sandbox_name=sandbox_name,
                timeout=timeout_s,
                started_at=started_at,
            )
            remote_input = remote_input_path(job_id, input_path)
            sandbox_input = f"{VOLUME_MOUNT}/{remote_input}"
            sandbox_output = f"{sandbox_dir}/{REMOTE_GLB_NAME}"
            sandbox_result = f"{sandbox_dir}/{REMOTE_RESULT_NAME}"
            emit_progress(5, "Uploading the input image to the Modal Volume")
            with volume_obj.batch_upload(force=True) as batch:
                batch.put_file(str(input_path), remote_input)
            remote_touched = True
            if cancel_requested():
                cancel_pending = True
                raise _Cancelled("cancelled before Sandbox creation")
            emit_progress(10, f"Starting the Modal {gpu} Sandbox")
            app_obj = modal.App.lookup(app_n, create_if_missing=True)
            image_obj = runtime_image(modal, gpu, image)
            try:
                sb = modal.Sandbox.create(
                    "python3",
                    "/app/modal_job.py",
                    "--job-id",
                    job_id,
                    "--input",
                    sandbox_input,
                    "--output",
                    sandbox_output,
                    "--result",
                    sandbox_result,
                    "--settings-json",
                    settings_arg,
                    app=app_obj,
                    name=sandbox_name,
                    image=image_obj,
                    gpu=gpu,
                    runtime="gvisor",
                    volumes={VOLUME_MOUNT: volume_obj},
                    timeout=timeout_s,
                    env=job_env(gpu),
                    cpu=16.0,
                    memory=32768,
                )
            except Exception as exc:
                if _exception_name(exc) == "AlreadyExistsError":
                    sb = modal.Sandbox.from_name(app_n, sandbox_name)
                else:
                    raise
            sandbox_id = str(getattr(sb, "object_id", None) or getattr(sb, "sandbox_id", None) or "")
            if not sandbox_id:
                raise ModalJobError("Modal returned a Sandbox without an object id")
            write_sidecar(
                job_dir,
                job_id=job_id,
                state="running",
                sandbox_id=sandbox_id,
                sandbox_name=sandbox_name,
                timeout=timeout_s,
                started_at=started_at,
            )
            remote_touched = True
            if cancel_requested():
                cancel_pending = True
                raise _Cancelled("cancelled after Sandbox creation")

        emit_progress(20, f"Waiting for the Modal {gpu} worker")
        deadline = time.monotonic() + timeout_s + WAIT_GRACE_SECONDS
        interval = poll_seconds()
        while True:
            if cancel_requested():
                cancel_pending = True
                raise _Cancelled("cancelled while the Sandbox was running")
            code = sb.poll()
            if code is not None:
                exit_code = int(code)
                break
            if time.monotonic() > deadline:
                raise ModalJobError(
                    f"Sandbox {sandbox_id} did not finish within {timeout_s + WAIT_GRACE_SECONDS}s"
                )
            time.sleep(interval)
        emit_progress(70, "Reading the worker result from the Modal Volume")
        remote_result_doc = read_remote_json(volume_obj, remote_result_path)
    except _Cancelled as exc:
        error = str(exc)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        if sb is not None:
            try:
                sb.terminate(wait=True)
            except Exception as exc:
                terminate_error = redact(f"terminate failed: {type(exc).__name__}: {exc}")
                error = f"{error}; {terminate_error}" if error else terminate_error
            status_fields = _sandbox_status_fields(sb)
            if exit_code is None and status_fields.get("exitCode") is not None:
                exit_code = status_fields.get("exitCode")

    if error is None:
        if remote_result_doc is None:
            error = (
                f"the Modal worker exited {exit_code} without writing result.json "
                f"(state={status_fields.get('state')}, reason={status_fields.get('terminationReason')})"
            )
        else:
            mismatch = _remote_result_mismatch(remote_result_doc, job_id, input_sha, settings_sha)
            if mismatch:
                error = mismatch
            elif not remote_result_doc.get("ok"):
                error = str(remote_result_doc.get("error") or "the Modal worker failed")
            elif exit_code not in (0, None):
                error = f"the Modal worker exited {exit_code} after reporting success"
            else:
                try:
                    emit_progress(75, "Downloading the refined GLB")
                    glb_bytes, glb_sha = _verify_and_copy_glb(
                        volume_obj, remote_dir, remote_result_doc, job_dir / GLB_NAME
                    )
                    emit_progress(90, "Writing local result metadata")
                    prepare = (
                        remote_result_doc.get("prepare")
                        if isinstance(remote_result_doc.get("prepare"), dict)
                        else {}
                    )
                    scheduler = str(
                        remote_result_doc.get("scheduler") or settings_d.get("scheduler") or "heun"
                    )
                    result_payload = _write_local_artifacts(
                        job_dir,
                        input_sha=input_sha,
                        settings=settings_d,
                        job_id=job_id,
                        sandbox_id=sandbox_id,
                        prepare=prepare,
                        scheduler=scheduler,
                        glb_bytes=glb_bytes,
                        glb_sha=glb_sha,
                        timings=remote_result_doc.get("timings"),
                    )
                    success = True
                except FileNotFoundError as exc:
                    error = f"the worker result GLB is missing on the Modal Volume: {exc}"
                except Exception as exc:
                    error = f"{type(exc).__name__}: {exc}"

    error = redact(error) if error else None
    failure_path: Path | None = None
    if not success:
        try:
            emit_progress(95, "Saving the Modal failure log")
            failure_path = _write_failure_log(
                job_dir,
                job_id=job_id,
                error=error or "unknown failure",
                redact=redact,
                volume=volume_obj,
                remote_dir=remote_dir,
                remote_result=remote_result_doc,
                status=status_fields,
                sandbox_output=(
                    _sandbox_output(sb) if sb is not None and terminate_error is None else ""
                ),
            )
        except Exception as exc:
            extra = redact(f"could not write the failure log: {type(exc).__name__}: {exc}")
            error = f"{error}; {extra}" if error else extra
            if remote_touched:
                error = redact(
                    f"{error}; kept the remote folder because the failure log could not be written"
                )

    cleanup_error = None
    cleanup_result: dict[str, Any] | None = None
    if terminate_error is None:
        if success or failure_path is not None:
            cleanup_error = _cleanup_remote(volume_obj, job_id, redact)
            cleanup_result = cleanup_record(cleanup_error)
        elif remote_touched:
            cleanup_result = cleanup_record(
                "kept the remote folder because the failure log could not be written"
            )
    if cleanup_error:
        if success:
            success = False
            result_payload = None
        error = redact(f"{error}; {cleanup_error}" if error else cleanup_error)
        if failure_path is not None and failure_path.is_file():
            _append_failure_log(failure_path, f"cleanup: {cleanup_error}", redact)
        else:
            try:
                _write_failure_log(
                    job_dir,
                    job_id=job_id,
                    error=error,
                    redact=redact,
                    volume=volume_obj,
                    remote_dir=remote_dir,
                    remote_result=remote_result_doc,
                    status=status_fields,
                )
            except Exception:
                pass

    if cancel_pending and terminate_error is None:
        clear_cancel()

    finish_sidecar(
        state="running" if terminate_error else "terminated",
        sandbox_id=sandbox_id,
        error=error,
        exit_code=exit_code,
        reused=adopted,
        cleanup=cleanup_result,
    )

    if success and result_payload is not None:
        emit_progress(100, "Done")
        emit_result(result_payload)
        return 0
    emit_error(error or "Modal job failed")
    return 1


def terminate_job(
    *,
    job_id: str,
    job_dir: Path | None = None,
    sandbox_id: str | None = None,
    redact: Redactor | None = None,
) -> dict[str, Any]:
    """Idempotently stop a Modal job and remove its remote job folder."""
    redact = redact or redactor_from_env()
    validate_job_id(job_id)
    job_dir = Path(job_dir) if job_dir is not None else None
    sidecar = read_sidecar(job_dir)
    explicit_sandbox = sandbox_id is not None
    if sandbox_id is None and sidecar is not None:
        sandbox_id = sidecar.get("sandboxId")
    sandbox_id = str(sandbox_id) if sandbox_id else None
    state = str((sidecar or {}).get("state") or "")
    remote_dir = volume_job_dir(job_id)

    def write_terminated(cleanup: dict[str, Any]) -> None:
        if job_dir is None or sidecar is None:
            return
        sidecar_error = sidecar.get("error")
        sidecar_name = sidecar.get("sandboxName")
        write_sidecar(
            job_dir,
            job_id=job_id,
            state="terminated",
            sandbox_id=sandbox_id,
            sandbox_name=redact(sidecar_name) if sidecar_name else None,
            timeout=sidecar.get("timeout"),
            error=redact(sidecar_error) if sidecar_error else None,
            exit_code=sidecar.get("exitCode"),
            reused=bool(sidecar.get("reused")),
            started_at=sidecar.get("startedAt"),
            cleanup=cleanup,
        )

    recorded_cleanup = (sidecar or {}).get("cleanup")
    cleanup_done = isinstance(recorded_cleanup, dict) and recorded_cleanup.get("ok") is True
    if sidecar is not None and state == "terminated" and not explicit_sandbox:
        cleanup = (
            {"ok": True, "path": remote_dir}
            if cleanup_done
            else _cleanup_remote_report(None, job_id, redact)
        )
        if not cleanup_done:
            write_terminated(cleanup)
        return {
            "jobId": job_id,
            "sandboxId": sandbox_id,
            "terminated": False,
            "reason": "already-terminated",
            "cleanup": cleanup,
        }
    if sidecar is None and sandbox_id is None:
        if job_dir is None:
            return {"jobId": job_id, "sandboxId": None, "terminated": False, "reason": "no-sidecar"}
        atomic_write_json(
            cancel_path(job_dir),
            {"jobId": job_id, "reason": "terminate", "time": time.time()},
        )
        cleanup = _cleanup_remote_report(None, job_id, redact)
        return {
            "jobId": job_id,
            "sandboxId": None,
            "terminated": False,
            "reason": "no-sidecar",
            "cleanup": cleanup,
        }

    if sandbox_id:
        modal = _load_modal()
        try:
            handle = modal.Sandbox.from_id(sandbox_id)
            handle.terminate(wait=True)
        except Exception as exc:
            if not _is_not_found(exc, modal):
                message = redact(f"{type(exc).__name__}: {exc}")
                return {
                    "jobId": job_id,
                    "sandboxId": sandbox_id,
                    "terminated": False,
                    "reason": "error",
                    "error": message,
                    "cleanup": {
                        "ok": False,
                        "skipped": True,
                        "path": remote_dir,
                        "error": redact("kept the remote job folder because Sandbox termination failed"),
                    },
                }
        cleanup = _cleanup_remote_report(modal, job_id, redact)
        write_terminated(cleanup)
        return {
            "jobId": job_id,
            "sandboxId": sandbox_id,
            "terminated": True,
            "reason": "terminated",
            "cleanup": cleanup,
        }

    if job_dir is None:
        return {"jobId": job_id, "sandboxId": None, "terminated": False, "reason": "no-job-dir"}
    atomic_write_json(
        cancel_path(job_dir),
        {"jobId": job_id, "reason": "terminate", "time": time.time()},
    )
    cleanup = _cleanup_remote_report(None, job_id, redact)
    return {
        "jobId": job_id,
        "sandboxId": None,
        "terminated": False,
        "reason": "cancel-marker-written",
        "cleanup": cleanup,
    }


def inspect_job(
    *,
    job_id: str,
    job_dir: Path | None = None,
    sandbox_id: str | None = None,
    redact: Redactor | None = None,
) -> dict[str, Any]:
    """Return the sidecar, live Sandbox status and remote job folder as JSON."""
    redact = redact or redactor_from_env()
    validate_job_id(job_id)
    sidecar = read_sidecar(Path(job_dir) if job_dir is not None else None)
    if sandbox_id is None and sidecar is not None:
        sandbox_id = sidecar.get("sandboxId")
    redacted_sidecar = json.loads(redact(json.dumps(sidecar, sort_keys=True))) if sidecar else None
    report: dict[str, Any] = {
        "jobId": job_id,
        "sidecar": redacted_sidecar,
        "sandbox": None,
        "remote": None,
    }
    modal = None
    if sandbox_id:
        try:
            modal = _load_modal()
            status = modal.Sandbox.from_id(str(sandbox_id)).status()
            report["sandbox"] = {
                "id": str(sandbox_id),
                "state": getattr(status, "state_name", None)
                or str(getattr(status, "state", "")),
                "exitCode": getattr(status, "exit_code", None),
                "terminationReason": getattr(status, "termination_reason_name", None),
                "isRunning": bool(getattr(status, "is_running", False)),
                "message": getattr(status, "message", None),
            }
        except Exception as exc:
            report["sandbox"] = {
                "id": str(sandbox_id),
                "error": redact(f"{type(exc).__name__}: {exc}"),
            }
    try:
        modal = modal or _load_modal()
        volume_obj = open_volume(modal, volume_name())
        remote_dir = volume_job_dir(job_id)
        try:
            entries = _entries_within(volume_obj.listdir(remote_dir, recursive=True), remote_dir)
        except FileNotFoundError:
            entries = []
        report["remote"] = {
            "dir": remote_dir,
            "exists": bool(entries),
            "files": [
                {
                    "path": getattr(entry, "path", str(entry)),
                    "size": getattr(entry, "size", None),
                }
                for entry in entries
            ],
        }
    except Exception as exc:
        report["remote"] = {
            "dir": volume_job_dir(job_id),
            "error": redact(f"{type(exc).__name__}: {exc}"),
        }
    return report


def build_image(
    *,
    image: str | None = None,
    dockerfile: Path | None = None,
    context_dir: Path | None = None,
    redact: Redactor | None = None,
) -> dict[str, Any]:
    """Build docker-hi3d/Dockerfile with BAKE_WEIGHTS=0 and publish the named image."""
    redact = redact or redactor_from_env()
    modal = _load_modal()
    dockerfile_p = Path(dockerfile) if dockerfile is not None else DEFAULT_DOCKERFILE
    context_dir_p = Path(context_dir) if context_dir is not None else DEFAULT_CONTEXT_DIR
    image_n = image or image_name()
    if not dockerfile_p.is_file():
        raise ModalJobError(f"Dockerfile not found: {dockerfile_p}")
    if not context_dir_p.is_dir():
        raise ModalJobError(f"Docker build context not found: {context_dir_p}")
    build_args = dict(BUILD_ARGS)
    try:
        image_obj = modal.Image.from_dockerfile(
            str(dockerfile_p),
            context_dir=str(context_dir_p),
            build_args=build_args,
            platform=BUILD_PLATFORM,
        )
        with modal.enable_output():
            built = image_obj.build() or image_obj
            built.publish(image_n)
    except Exception as exc:
        if _is_auth_error(exc, modal):
            raise ModalJobError(_auth_error_message(exc, redact)) from exc
        raise ModalJobError(
            redact(f"building or publishing image {image_n!r} failed: {type(exc).__name__}: {exc}")
        ) from exc
    return {
        "ok": True,
        "image": image_n,
        "imageId": str(getattr(built, "object_id", "")),
        "dockerfile": str(dockerfile_p),
        "contextDir": str(context_dir_p),
        "buildArgs": build_args,
        "platform": BUILD_PLATFORM,
    }


def seed_volume(
    *,
    volume: str | None = None,
    redact: Redactor | None = None,
) -> tuple[int, dict[str, Any]]:
    """Seed the persistent Modal Volume with Hi3D weights from a CPU Modal function."""
    redact = redact or redactor_from_env()
    volume_n = volume or volume_name()
    report: dict[str, Any] = {
        "ok": False,
        "seedPython": SEED_IMAGE_PYTHON,
        "volume": volume_n,
        "manifest": MANIFEST_CONTAINER_PATH,
        "manifest_present": False,
        "downloaded": False,
        "verify": {"ok": False, "output": ""},
        "weight_groups": manifest_weight_report(None),
        "errors": [],
    }
    errors: list[str] = report["errors"]
    try:
        modal = _load_modal()
    except Exception as exc:
        errors.append(redact(f"{type(exc).__name__}: {exc}"))
        return 1, report
    try:
        volume_obj = open_volume(modal, volume_n)
        volume_obj.listdir("", recursive=False)
    except Exception as exc:
        if _is_auth_error(exc, modal):
            errors.append(_auth_error_message(exc, redact))
        else:
            errors.append(redact(f"could not open the Modal Volume {volume_n!r}: {type(exc).__name__}: {exc}"))
        return 1, report

    existing_manifest = None
    try:
        existing_manifest = read_remote_json(volume_obj, MANIFEST_PATH)
    except Exception:
        existing_manifest = None
    existing_groups = (
        volume_weight_report(volume_obj, existing_manifest)
        if existing_manifest
        else manifest_weight_report(None)
    )
    already_complete = bool(existing_manifest) and all(
        existing_groups[name]["present"] for name in WEIGHT_GROUP_NAMES
    )

    env = seed_env()
    app = modal.App(app_name())
    image_obj = seed_image(modal)

    @app.function(
        image=image_obj,
        volumes={VOLUME_MOUNT: volume_obj},
        env=env,
        timeout=SEED_TIMEOUT,
        cpu=4.0,
        memory=4096,
        serialized=True,
    )
    def seed_weights(download: bool) -> dict[str, Any]:
        import subprocess
        import sys

        def run_bake(args):
            proc = subprocess.Popen(
                [sys.executable, "/app/bake_weights.py", *args],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
            )
            lines = []
            if proc.stdout is not None:
                for line in proc.stdout:
                    print(line, end="", flush=True)
                    lines.append(line)
            return proc.wait(), "".join(lines)

        if not download:
            code, output = run_bake(["--verify"])
            if code == 0:
                volume_obj.commit()
                return {"downloaded": False, "verifyExitCode": 0, "verifyOutput": output[-8000:]}
        code, output = run_bake([])
        if code != 0:
            raise RuntimeError(f"bake_weights.py failed with exit code {code}:\n{output[-4000:]}")
        verify_code, verify_output = run_bake(["--verify"])
        if verify_code != 0:
            raise RuntimeError(
                f"bake_weights.py --verify failed with exit code {verify_code}:\n{verify_output[-4000:]}"
            )
        volume_obj.commit()
        return {
            "downloaded": True,
            "verifyExitCode": verify_code,
            "verifyOutput": verify_output[-8000:],
        }

    try:
        with modal.enable_output():
            with app.run():
                result = seed_weights.remote(download=not already_complete)
    except Exception as exc:
        if _is_auth_error(exc, modal):
            errors.append(_auth_error_message(exc, redact))
        else:
            errors.append(redact(f"Modal seed failed: {type(exc).__name__}: {exc}"))
        return 1, report

    try:
        verify_volume = open_volume(modal, volume_n)
        manifest = read_remote_json(verify_volume, MANIFEST_PATH)
        groups = volume_weight_report(verify_volume, manifest) if manifest else manifest_weight_report(None)
        report["weight_groups"] = groups
        report["manifest_present"] = bool(manifest)
        if not manifest:
            errors.append(_manifest_missing_message(volume_n))
        else:
            missing_groups = [name for name in WEIGHT_GROUP_NAMES if not groups[name]["present"]]
            if missing_groups:
                errors.append(
                    f"the weight manifest on Volume {volume_n!r} is missing weight group(s) "
                    f"{', '.join(missing_groups)} after seeding; rerun `{seed_command(volume_n)}`"
                )
        result_doc = result if isinstance(result, dict) else {}
        verify_code = result_doc.get("verifyExitCode")
        verify_output = str(result_doc.get("verifyOutput") or "")
        report["downloaded"] = bool(result_doc.get("downloaded"))
        groups_present = bool(manifest) and all(groups[name]["present"] for name in WEIGHT_GROUP_NAMES)
        verify_ok = groups_present and verify_code == 0
        report["verify"] = {"ok": verify_ok, "output": redact(verify_output[-4000:])}
        if not verify_ok and manifest:
            errors.append(
                f"bake_weights.py --verify did not confirm Volume {volume_n!r}; "
                f"rerun `{seed_command(volume_n)}`"
            )
        errors[:] = list(dict.fromkeys(errors))
        report["ok"] = verify_ok
        return (0 if verify_ok else 1), report
    except Exception as exc:
        errors.append(redact(f"could not verify the seeded Modal Volume: {type(exc).__name__}: {exc}"))
        errors[:] = list(dict.fromkeys(errors))
        return 1, report


def doctor(
    *,
    image: str | None = None,
    volume: str | None = None,
    redact: Redactor | None = None,
) -> tuple[int, dict[str, Any]]:
    """Check the named image, Volume manifest, five weight groups and baked paths."""
    redact = redact or redactor_from_env()
    gpu = modal_gpu()
    image_n = image or (b300_image() if gpu == "B300" else image_name())
    volume_n = volume or volume_name()
    report: dict[str, Any] = {
        "ok": False,
        "gpu": gpu,
        "image": image_n,
        "image_present": False,
        "image_id": None,
        "worker_present": None,
        "background_removal_present": None,
        "background_removal_error": None,
        "volume": volume_n,
        "volume_present": False,
        "manifest": {"path": MANIFEST_CONTAINER_PATH, "present": False, "valid": False},
        "weight_groups": manifest_weight_report(None),
        "all_weight_groups_verified": False,
        "baked_in_image": None,
        "verify": {"ok": False, "exitCode": None, "output": ""},
        "errors": [],
    }
    errors: list[str] = report["errors"]
    try:
        modal = _load_modal()
    except Exception as exc:
        errors.append(redact(f"{type(exc).__name__}: {exc}"))
        return 1, report

    try:
        candidate = runtime_image(modal, gpu, image)
        candidate.build()
        report["image_present"] = True
        report["image_id"] = getattr(candidate, "object_id", None)
    except Exception as exc:
        if _is_auth_error(exc, modal):
            errors.append(_auth_error_message(exc, redact))
            return 1, report
        if _is_not_found(exc, modal):
            hint = (
                "push it to GHCR with the hi3d-image-b300 workflow"
                if gpu == "B300"
                else "build it with `python pipeline/modal_hi3d.py build-image`"
            )
            errors.append(f"the Modal image {image_n!r} does not exist; {hint}")
        else:
            errors.append(redact(f"could not check the Modal image {image_n!r}: {type(exc).__name__}: {exc}"))

    volume_obj = None
    try:
        volume_obj = modal.Volume.from_name(volume_n, create_if_missing=False, version=2)
        volume_obj.listdir("", recursive=False)
        report["volume_present"] = True
    except Exception as exc:
        if _is_auth_error(exc, modal):
            errors.append(_auth_error_message(exc, redact))
            return 1, report
        if _is_not_found(exc, modal):
            errors.append(_volume_missing_message(volume_n))
        else:
            errors.append(redact(f"could not check the Modal Volume {volume_n!r}: {type(exc).__name__}: {exc}"))
        volume_obj = None

    manifest: dict[str, Any] | None = None
    if volume_obj is not None:
        try:
            loaded = read_remote_json(volume_obj, MANIFEST_PATH)
        except Exception as exc:
            errors.append(
                redact(f"could not read the weight manifest from the Modal Volume: {type(exc).__name__}: {exc}")
            )
            loaded = None
        if isinstance(loaded, dict) and loaded:
            manifest = loaded
            report["manifest"]["present"] = True
            report["manifest"]["valid"] = True
        else:
            errors.append(_manifest_missing_message(volume_n))

    groups = volume_weight_report(volume_obj, manifest) if manifest else manifest_weight_report(None)
    report["weight_groups"] = groups
    host_groups_ok = bool(manifest) and all(groups[name]["present"] for name in WEIGHT_GROUP_NAMES)
    if manifest:
        missing_groups = [name for name in WEIGHT_GROUP_NAMES if not groups[name]["present"]]
        if missing_groups:
            errors.append(
                f"the weight manifest on Volume {volume_n!r} is missing weight group(s) "
                f"{', '.join(missing_groups)}; seed it with `{seed_command(volume_n)}`"
            )

    if report["image_present"]:
        sandbox = None
        try:
            app_obj = modal.App.lookup(app_name(), create_if_missing=True)
            volumes = {VOLUME_MOUNT: volume_obj} if volume_obj is not None else {}
            sandbox = modal.Sandbox.create(
                "python3",
                "-c",
                _doctor_script(),
                app=app_obj,
                image=runtime_image(modal, gpu, image),
                volumes=volumes,
                timeout=DOCTOR_TIMEOUT,
                env=weights_env(),
                cpu=2.0,
            )
            deadline = time.monotonic() + DOCTOR_TIMEOUT + WAIT_GRACE_SECONDS
            interval = poll_seconds()
            exit_code = None
            while True:
                code = sandbox.poll()
                if code is not None:
                    exit_code = int(code)
                    break
                if time.monotonic() > deadline:
                    raise ModalJobError(
                        f"the doctor Sandbox did not finish within "
                        f"{DOCTOR_TIMEOUT + WAIT_GRACE_SECONDS}s"
                    )
                time.sleep(interval)
            stdout_text = _stream_text(getattr(sandbox, "stdout", None))
            parsed = _parse_doctor_output(stdout_text)
            report["verify"]["exitCode"] = exit_code
            if parsed is None:
                errors.append(
                    f"the doctor Sandbox exited {exit_code} without a result marker: "
                    f"{redact(_sandbox_output(sandbox)[-2000:])}"
                )
            else:
                baked = parsed.get("baked_in_image")
                baked_paths = parsed.get("baked_paths")
                if isinstance(baked, bool):
                    report["baked_in_image"] = baked
                else:
                    errors.append("the doctor Sandbox did not report baked_in_image as a boolean")
                if baked is True:
                    found = ", ".join(str(path) for path in (baked_paths or [])) or "/opt/hi3d-models/Hi3Dv1.0"
                    errors.append(
                        f"the image {image_n!r} contains baked weights ({found}); rebuild it with "
                        "`python pipeline/modal_hi3d.py build-image`"
                    )
                worker = parsed.get("workerExists")
                if isinstance(worker, bool):
                    report["worker_present"] = worker
                else:
                    errors.append("the doctor Sandbox did not report workerExists as a boolean")
                if worker is False:
                    errors.append(
                        f"the image {image_n!r} has no /app/modal_job.py worker; rebuild it with "
                        "`python pipeline/modal_hi3d.py build-image`"
                    )
                bg_imports = parsed.get("backgroundImports")
                bg_error = redact(str(parsed.get("backgroundError") or ""))
                if isinstance(bg_imports, dict) and all(
                    isinstance(bg_imports.get(module), bool) for module in ("rembg", "onnxruntime")
                ):
                    bg_ok = bg_imports["rembg"] and bg_imports["onnxruntime"]
                    report["background_removal_present"] = bool(bg_ok)
                    if not bg_ok:
                        report["background_removal_error"] = bg_error or "rembg or onnxruntime import failed"
                        errors.append(
                            f"the image {image_n!r} cannot import background removal dependencies "
                            f"(rembg, onnxruntime): {report['background_removal_error']}; rebuild it with "
                            "`python pipeline/modal_hi3d.py build-image`"
                        )
                else:
                    errors.append("the doctor Sandbox did not report backgroundImports as booleans")
                verify_code = parsed.get("verifyExitCode")
                verify_output = redact(str(parsed.get("verifyOutput") or "")[-4000:])
                bake_script_exists = bool(parsed.get("bakeScriptExists"))
                sandbox_manifest = bool(parsed.get("manifestExists"))
                verify_ok = (
                    exit_code == 0
                    and verify_code == 0
                    and bake_script_exists
                    and sandbox_manifest
                )
                report["verify"] = {
                    "ok": verify_ok,
                    "exitCode": verify_code,
                    "sandboxExitCode": exit_code,
                    "output": verify_output,
                }
                if not verify_ok:
                    if volume_obj is not None and not sandbox_manifest:
                        errors.append(_manifest_missing_message(volume_n))
                    elif not bake_script_exists:
                        errors.append(f"the image {image_n!r} has no /app/bake_weights.py; rebuild it")
                    elif verify_code is not None and verify_code != 0:
                        errors.append(
                            f"bake_weights.py --verify failed in the doctor Sandbox (exit {verify_code}); "
                            f"seed the Volume with `{seed_command(volume_n)}`"
                        )
                    elif volume_obj is not None:
                        errors.append(f"the doctor Sandbox exited {exit_code} without confirming the weights")
                report["all_weight_groups_verified"] = (
                    host_groups_ok and verify_ok and report["baked_in_image"] is False
                )
        except Exception as exc:
            if _is_auth_error(exc, modal):
                errors.append(_auth_error_message(exc, redact))
            else:
                errors.append(redact(f"the doctor Sandbox failed: {type(exc).__name__}: {exc}"))
        finally:
            if sandbox is not None:
                try:
                    sandbox.terminate(wait=True)
                except Exception as exc:
                    errors.append(
                        redact(f"could not terminate the doctor Sandbox: {type(exc).__name__}: {exc}")
                    )

    report["ok"] = (
        report["image_present"]
        and report["volume_present"]
        and report["manifest"]["present"]
        and host_groups_ok
        and report["verify"]["ok"]
        and report["worker_present"] is True
        and report["background_removal_present"] is True
        and report["baked_in_image"] is False
        and not errors
    )
    errors[:] = list(dict.fromkeys(errors))
    return (0 if report["ok"] else 1), report



def prewarm(
    *,
    image: str | None = None,
    volume: str | None = None,
    timeout: int = 600,
    redact: Redactor | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pre-pull the runtime image and warm the Triton cache on a GPU (no job).

    This pays the image pull and JIT compilation once so the first real job
    starts fast. For B300 it also runs /app/b300_selftest.py, which probes the
    FP8 linear wrapper and the SDPA shim against a live device.
    """
    redact = redact or redactor_from_env()
    gpu = modal_gpu()
    image_n = image or (b300_image() if gpu == "B300" else image_name())
    volume_n = volume or volume_name()
    report: dict[str, Any] = {
        "ok": False,
        "gpu": gpu,
        "image": image_n,
        "volume": volume_n,
        "exitCode": None,
        "output": "",
        "errors": [],
    }
    errors: list[str] = report["errors"]
    try:
        modal = _load_modal()
    except Exception as exc:
        errors.append(redact(f"{type(exc).__name__}: {exc}"))
        return 1, report
    sandbox = None
    try:
        runtime_image(modal, gpu, image).build()
        volume_obj = modal.Volume.from_name(volume_n, create_if_missing=False, version=2)
        volume_obj.listdir("", recursive=False)
        app_obj = modal.App.lookup(app_name(), create_if_missing=True)
        env = job_env(gpu)
        env["TRITON_CACHE_DIR"] = f"{SANDBOX_JOB_ROOT}/triton-cache"
        script = "/app/b300_selftest.py" if gpu == "B300" else "/app/warm_triton.py"
        sandbox = modal.Sandbox.create(
            "python3",
            script,
            app=app_obj,
            image=runtime_image(modal, gpu, image),
            gpu=gpu,
            runtime="gvisor",
            volumes={VOLUME_MOUNT: volume_obj},
            timeout=timeout,
            env=env,
            cpu=2.0,
            memory=4096,
        )
        deadline = time.monotonic() + timeout + WAIT_GRACE_SECONDS
        exit_code = None
        while True:
            code = sandbox.poll()
            if code is not None:
                exit_code = int(code)
                break
            if time.monotonic() > deadline:
                raise ModalJobError(
                    f"the prewarm Sandbox did not finish within {timeout + WAIT_GRACE_SECONDS}s"
                )
            time.sleep(poll_seconds())
        output = redact(_sandbox_output(sandbox)[-4000:])
        report["exitCode"] = exit_code
        report["output"] = output
        ok = exit_code == 0 and (gpu != "B300" or "SELFTEST_OK" in output)
        report["ok"] = ok
        if not ok:
            errors.append(f"prewarm self-test failed (exit {exit_code})")
    except Exception as exc:
        if _is_auth_error(exc, modal):
            errors.append(_auth_error_message(exc, redact))
        else:
            errors.append(redact(f"prewarm failed: {type(exc).__name__}: {exc}"))
    finally:
        if sandbox is not None:
            try:
                sandbox.terminate(wait=True)
            except Exception as exc:
                errors.append(redact(f"could not terminate the prewarm Sandbox: {type(exc).__name__}: {exc}"))
    return (0 if report["ok"] else 1), report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Modefy Hi3D Modal H200 runner (one-shot Sandboxes)")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="run or reuse one Modal H200 Hi3D job")
    run_p.add_argument("--job-id", required=True)
    run_p.add_argument("--input", required=True)
    run_p.add_argument("--job-dir", required=True)
    run_p.add_argument("--settings-json", default="{}")
    run_p.add_argument("--timeout", type=int, default=None)
    run_p.add_argument("--app", default=None)
    run_p.add_argument("--image", default=None)
    run_p.add_argument("--volume", default=None)

    term_p = sub.add_parser("terminate", help="idempotently stop a Modal H200 job")
    term_p.add_argument("--job-id", required=True)
    term_p.add_argument("--job-dir", default=None)
    term_p.add_argument("--sandbox-id", default=None)

    insp_p = sub.add_parser("inspect", help="print sidecar, Sandbox status and remote folder")
    insp_p.add_argument("--job-id", required=True)
    insp_p.add_argument("--job-dir", default=None)
    insp_p.add_argument("--sandbox-id", default=None)

    build_p = sub.add_parser("build-image", help="build and publish the no-bake Modal image")
    build_p.add_argument("--image", default=None)

    seed_p = sub.add_parser("seed", help="seed and verify the Hi3D weights on the Modal Volume")
    seed_p.add_argument("--volume", default=None)

    doctor_p = sub.add_parser("doctor", help="verify the Modal image, Volume and weight groups")
    doctor_p.add_argument("--image", default=None)
    doctor_p.add_argument("--volume", default=None)

    prewarm_p = sub.add_parser("prewarm", help="pre-pull the image and warm the Triton cache on the GPU")
    prewarm_p.add_argument("--image", default=None)
    prewarm_p.add_argument("--volume", default=None)
    prewarm_p.add_argument("--timeout", type=int, default=600)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    redact = redactor_from_env()
    try:
        if args.command == "run":
            settings = load_settings(args.settings_json)
            return run_job(
                job_id=args.job_id,
                input_path=Path(args.input),
                job_dir=Path(args.job_dir),
                settings=settings,
                timeout=args.timeout,
                app=args.app,
                image=args.image,
                volume=args.volume,
                redact=redact,
            )
        if args.command == "terminate":
            report = terminate_job(
                job_id=args.job_id,
                job_dir=Path(args.job_dir) if args.job_dir else None,
                sandbox_id=args.sandbox_id,
                redact=redact,
            )
            print(json.dumps(report, indent=2, sort_keys=True))
            cleanup = report.get("cleanup")
            cleanup_failed = isinstance(cleanup, dict) and cleanup.get("ok") is False
            return 1 if report.get("reason") == "error" or cleanup_failed else 0
        if args.command == "build-image":
            report = build_image(image=args.image, redact=redact)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0
        if args.command == "seed":
            code, report = seed_volume(volume=args.volume, redact=redact)
            print(json.dumps(report, indent=2, sort_keys=True))
            if code != 0:
                for error in report.get("errors", []):
                    print(f"seed: {error}", file=sys.stderr)
            return code
        if args.command == "doctor":
            code, report = doctor(image=args.image, volume=args.volume, redact=redact)
            print(json.dumps(report, indent=2, sort_keys=True))
            if code != 0:
                for error in report.get("errors", []):
                    print(f"doctor: {error}", file=sys.stderr)
            return code
        if args.command == "prewarm":
            code, report = prewarm(
                image=args.image, volume=args.volume, timeout=args.timeout, redact=redact
            )
            print(json.dumps(report, indent=2, sort_keys=True))
            if code != 0:
                for error in report.get("errors", []):
                    print(f"prewarm: {error}", file=sys.stderr)
            return code
        report = inspect_job(
            job_id=args.job_id,
            job_dir=Path(args.job_dir) if args.job_dir else None,
            sandbox_id=args.sandbox_id,
            redact=redact,
        )
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    except Exception as exc:
        message = redact(f"{type(exc).__name__}: {exc}")
        emit_error(message)
        return 1


if __name__ == "__main__":
    sys.exit(main())
