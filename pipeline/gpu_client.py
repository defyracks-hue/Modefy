"""Client for the local GPU pool daemon."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

DEFAULT_PORT = 7691


class GpuManagerError(RuntimeError):
    """A GPU daemon request failed."""


class GpuManagerUnreachable(GpuManagerError):
    """The daemon could not be reached or did not start."""


class NoGpuSlot(GpuManagerError):
    """The pool did not assign a card within the acquire timeout."""


def base_url() -> str:
    raw = os.environ.get("HI3D_GPU_DAEMON_URL")
    if raw:
        return raw.rstrip("/")
    port = os.environ.get("HI3D_GPU_DAEMON_PORT", str(DEFAULT_PORT))
    return f"http://127.0.0.1:{port}"


def _request(
    path: str,
    payload: dict[str, Any] | None = None,
    method: str | None = None,
    timeout: float = 60,
) -> Any:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    verb = method or ("POST" if data is not None else "GET")
    request = urllib.request.Request(
        base_url() + path,
        data=data,
        method=verb,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:500]
        try:
            message = json.loads(detail).get("error") or detail
        except ValueError:
            message = detail
        if exc.code == 504:
            # The daemon's acquire wait ran out: the pool had no free slot.
            raise NoGpuSlot(message) from exc
        raise GpuManagerError(f"GPU manager {verb} {path} failed ({exc.code}): {message}") from exc
    except (TimeoutError, socket.timeout) as exc:
        raise GpuManagerUnreachable(f"GPU manager timed out at {base_url()}: {exc}") from exc
    except urllib.error.URLError as exc:
        raise GpuManagerUnreachable(f"GPU manager is unreachable at {base_url()}: {exc.reason}") from exc


def health(timeout: float = 2) -> bool:
    try:
        return bool(_request("/health", timeout=timeout).get("ok"))
    except Exception:
        return False


def ensure_daemon(timeout: float = 30) -> str:
    if health():
        return base_url()
    if os.environ.get("HI3D_GPU_DAEMON_AUTOSTART", "1").lower() in {"0", "false", "no"}:
        raise GpuManagerUnreachable(f"GPU manager is not running at {base_url()}")
    log_path = Path(os.environ.get("HI3D_GPU_DAEMON_LOG", "/var/lib/modefy/gpu-daemon.log"))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(log_path, "ab")
    try:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("gpu_daemon.py"))],
            stdout=handle,
            stderr=handle,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
    finally:
        handle.close()
    deadline = time.time() + timeout
    while time.time() < deadline:
        if health():
            return base_url()
        time.sleep(0.25)
    raise GpuManagerUnreachable(f"GPU manager did not start; see {log_path}")


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def configured() -> bool:
    return bool(os.environ.get("HI3D_API_URL")) or bool(os.environ.get("VAST_API_KEY"))


def acquire(
    job_id: str,
    gpu: str = "gb10",
    timeout_s: float | None = None,
    emit: Callable[..., None] | None = None,
) -> dict[str, Any]:
    ensure_daemon()
    if emit:
        emit("step", "Waiting for a GPU", gpu)
    payload: dict[str, Any] = {
        "jobId": str(job_id),
        "gpu": str(gpu),
        "pid": os.getpid(),
        "boot": _boot_id(),
    }
    if timeout_s:
        payload["timeoutS"] = float(timeout_s)
    return _request("/acquire", payload, timeout=(float(timeout_s) if timeout_s else 1800) + 120)


def release(job_id: str) -> dict[str, Any]:
    return _request("/release", {"jobId": str(job_id)})


def heartbeat(job_id: str) -> dict[str, Any]:
    return _request("/heartbeat", {"jobId": str(job_id)})


def status() -> dict[str, Any]:
    return _request("/status", timeout=30)


def actions(limit: int = 50) -> list[dict[str, Any]]:
    """Recent GPU actions, newest first.

    An older daemon without the route, or one whose state DB is missing, answers
    with nothing usable; that is an empty list here, not a job failure.
    """
    try:
        payload = _request(f"/actions?limit={int(limit)}", timeout=30)
    except GpuManagerUnreachable:
        raise
    except GpuManagerError:
        return []
    rows = payload.get("actions") if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return []
    return [row for row in rows if isinstance(row, dict)]


def settings() -> dict[str, Any]:
    return _request("/settings", timeout=30)


def update_settings(patch: dict[str, Any]) -> dict[str, Any]:
    return _request("/settings", patch, method="PUT", timeout=30)


def pool_action(action: str) -> dict[str, Any]:
    return _request(f"/pool/{action}", {}, timeout=30)


def instance_action(instance_id: str, action: str) -> dict[str, Any]:
    return _request(f"/instances/{instance_id}/{action}", {}, timeout=30)
