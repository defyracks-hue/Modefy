#!/usr/bin/env python3
"""Run one Hi3D job inside a one-shot Modal H200 Sandbox.

The Sandbox mounts the persistent Volume at /data and starts this script as its
entrypoint (the image's long-lived HTTP server is never started). The job runs
the same coarse, refine and print-prep path as the server (``server.run_one_job``)
and writes the GLB plus a result JSON carrying the prepare report and scheduler.

``sync /data`` is always run before exit: it is the documented Volume v2 commit
for a Sandbox, so both the result and any failure log reach the host before the
container disappears. Any failure exits 1.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import server

JOB_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
SYNC_TARGET = os.environ.get("HI3D_SYNC_TARGET", "/data")


def _log(message: str) -> None:
    print(f"[modal-job] {message}", flush=True)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _parse_settings(raw: str | None) -> dict[str, Any]:
    """Parse ``--settings-json``, accepting inline JSON or a path to a file."""
    text = (raw or "").strip() or "{}"
    if text.startswith("{"):
        value = json.loads(text)
    else:
        path = Path(text)
        if path.is_file():
            value = json.loads(path.read_text(encoding="utf-8"))
        else:
            try:
                value = json.loads(text)
            except ValueError as exc:
                raise ValueError(f"--settings-json must be JSON or a readable file: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError("--settings-json must be a JSON object")
    return value


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _sync_data() -> int:
    """Commit the Volume v2 mount; ``sync /data`` is the documented Sandbox call."""
    try:
        result = subprocess.run(["sync", SYNC_TARGET], check=False)
        return int(result.returncode or 0)
    except OSError as exc:
        _log(f"sync {SYNC_TARGET} failed: {exc}")
        return 1


def run_worker(
    job_id: str,
    input_path: Path,
    output_path: Path,
    settings: dict[str, Any],
) -> dict[str, Any]:
    """Run the shared Hi3D pipeline for one job and return the result document."""
    input_path = Path(input_path)
    output_path = Path(output_path)
    settings_sha = hashlib.sha256(_canonical_json(settings).encode("utf-8")).hexdigest()
    input_sha = _sha256_file(input_path) if input_path.is_file() else None
    started = time.time()

    job = server.job_from_settings(job_id, input_path, settings)
    with server._jobs_lock:
        server._jobs[job_id] = job
    try:
        os.environ["HI3D_ONE_SHOT"] = "1"
        try:
            job = server.run_one_job(job, output_path=output_path)
        finally:
            os.environ.pop("HI3D_ONE_SHOT", None)
    except Exception as exc:
        # run_one_job records pipeline failures itself; anything raised outside
        # its try block must still leave a failure record on the Volume.
        server._set_job(job_id, status="failed", error=f"{type(exc).__name__}: {exc}")
        server._job_log(job_id, f"failed {type(exc).__name__}: {exc}")
        job = server._get_job(job_id) or job

    glb_exists = output_path.is_file()
    glb_bytes = output_path.stat().st_size if glb_exists else 0
    ok = job.status == "done" and glb_exists and glb_bytes > 0
    error = None if ok else (job.error or f"job ended with status {job.status}")
    if job.status == "done" and not ok:
        error = "output GLB is missing or empty"
    if not ok:
        server._job_log(job_id, f"error: {error}")

    result: dict[str, Any] = {
        "schema": 1,
        "jobId": job_id,
        "ok": ok,
        "error": error,
        "inputSha256": input_sha,
        "settingsSha256": settings_sha,
        "settings": settings,
        "glb": output_path.name if ok else None,
        "glbBytes": glb_bytes if ok else 0,
        "glbSha256": _sha256_file(output_path) if ok else None,
        "prepare": job.prepare_report if isinstance(job.prepare_report, dict) else None,
        "timings": getattr(job, "timings", None),
        "scheduler": job.scheduler,
        "startedAt": started,
        "updated": time.time(),
    }
    return result


def _failure_result(job_id: str, input_path: Path, raw_settings: str | None, error: str) -> dict[str, Any]:
    """Best-effort result document for a failure before the pipeline starts."""
    input_sha = None
    try:
        if input_path.is_file():
            input_sha = _sha256_file(input_path)
    except OSError:
        pass
    settings: dict[str, Any] | None = None
    settings_sha = None
    try:
        parsed = _parse_settings(raw_settings)
        settings = parsed
        settings_sha = hashlib.sha256(_canonical_json(parsed).encode("utf-8")).hexdigest()
    except Exception:
        pass
    return {
        "schema": 1,
        "jobId": job_id,
        "ok": False,
        "error": error,
        "inputSha256": input_sha,
        "settingsSha256": settings_sha,
        "settings": settings,
        "glb": None,
        "glbBytes": 0,
        "glbSha256": None,
        "prepare": None,
        "scheduler": str((settings or {}).get("scheduler") or "heun"),
        "startedAt": time.time(),
        "updated": time.time(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run one Hi3D job inside a Modal Sandbox")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--input", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--result", required=True)
    parser.add_argument("--settings-json", default="{}")
    args = parser.parse_args(argv)

    input_path = Path(args.input)
    output_path = Path(args.output)
    result_path = Path(args.result)

    error: str | None = None
    result: dict[str, Any]
    try:
        if not JOB_ID_RE.fullmatch(args.job_id) or args.job_id in {".", ".."}:
            raise ValueError(
                "job_id must start with an alphanumeric character, not be a dot segment, "
                "and match [A-Za-z0-9][A-Za-z0-9._-]{0,79}"
            )
        settings = _parse_settings(args.settings_json)
        result = run_worker(args.job_id, input_path, output_path, settings)
    except Exception as exc:
        traceback.print_exc()
        error = f"{type(exc).__name__}: {exc}"
        result = _failure_result(args.job_id, input_path, args.settings_json, error)

    wrote = False
    try:
        _atomic_write_json(result_path, result)
        wrote = True
    except Exception as exc:
        error = error or f"could not write result {result_path}: {type(exc).__name__}: {exc}"
        _log(error)

    sync_code = _sync_data()
    if sync_code != 0:
        error = error or f"sync {SYNC_TARGET} exited {sync_code}"
        _log(error)

    ok = bool(result.get("ok")) and wrote and sync_code == 0
    if not ok and result.get("ok"):
        # The job finished but the result could not be committed; record the
        # failure so the host never reads a stale "ok": true.
        result["ok"] = False
        result["error"] = error or "could not commit the result to the Volume"
        try:
            _atomic_write_json(result_path, result)
            _sync_data()
        except Exception as exc:
            _log(f"could not rewrite result after sync failure: {type(exc).__name__}: {exc}")
    _log(
        f"job={args.job_id} ok={bool(ok)} "
        f"glb={output_path.name if ok else '-'} bytes={result.get('glbBytes') or 0}"
    )
    return 0 if ok else 1


if __name__ == "__main__":
    code = main()
    # The result and sync are complete before main() returns. Vendor CUDA/ONNX
    # destructors can abort during Python teardown after a successful job, so
    # flush and exit immediately instead of running interpreter finalizers.
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    finally:
        os._exit(code)
