#!/usr/bin/env python3
"""Submit a Modefy image to a Kaggle-hosted Hi3D workspace over HTTP.

The workspace runs Hi3Dv1.0 (https://github.com/hi3d-official/Hi3Dv1.0) end to end:
coarse geometry is generated internally (Hunyuan3D-2 mini, see demo/image_to_mesh.py),
then refined to high-resolution geometry (demo/refine_mesh.py). This module only speaks
the documented HTTP API that such a workspace exposes:

    POST {HI3D_API_URL}/jobs              multipart: image, resolution, num_inference_steps[, seed]
                                          -> 201 {"id": "..."}
    GET  {HI3D_API_URL}/jobs/{id}         -> {"id","status","progress","error","glb_url"}
                                          status: queued | running | done | failed
    GET  {HI3D_API_URL}/jobs/{id}/output  -> binary refined.glb when done

Auth: a Bearer token is sent when HI3D_API_TOKEN is set. Only the Python standard
library is used, because the Modefy venv has no requests/flask.
"""
from __future__ import annotations

import io
import json
import mimetypes
import os
import sys
import time
import uuid
import urllib.error
import urllib.request

DEFAULT_STEPS = 25


def _record_job_action(action: str, job_id: str, status: str = "ok", detail: str = "") -> None:
    """Record a GPU job-API call. These are sent by the job, not the Vast manager."""
    try:
        from gpu_manager import record_action

        record_action(action, via="job", instance_id=job_id, status=status, detail=detail, managed=False)
    except Exception:
        pass


class Hi3DError(Exception):
    pass


def _base() -> str:
    return (os.environ.get("HI3D_API_URL") or "").rstrip("/")


def _token() -> str:
    return (os.environ.get("HI3D_API_TOKEN") or "").strip()


def _timeout() -> float:
    return float(os.environ.get("HI3D_TIMEOUT_SECONDS", "5400") or 5400)


def _poll() -> float:
    return float(os.environ.get("HI3D_POLL_SECONDS", "20") or 20)


def configured() -> bool:
    return bool(_base())


def _request(url, method="GET", headers=None, data=None):
    headers = dict(headers or {})
    if _token():
        headers["Authorization"] = "Bearer " + _token()
    req = urllib.request.Request(url, method=method, headers=headers, data=data)
    return urllib.request.urlopen(req, timeout=120)


def _json(url):
    with _request(url) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _multipart(fields, files):
    boundary = "----modefyHi3D" + uuid.uuid4().hex
    body = io.BytesIO()
    for name, value in fields:
        body.write(
            (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
             f"{value}\r\n").encode("utf-8")
        )
    for name, (path, filename) in files.items():
        ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        body.write(
            (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
             f"Content-Type: {ctype}\r\n\r\n").encode("utf-8")
        )
        with open(path, "rb") as fh:
            body.write(fh.read())
        body.write(b"\r\n")
    body.write(f"--{boundary}--\r\n".encode("utf-8"))
    return body.getvalue(), "multipart/form-data; boundary=" + boundary


def _submit(image, settings, job_id: str = ""):
    fields = [
        ("resolution", str(settings["resolution"])),
        ("num_inference_steps", str(settings["num_inference_steps"])),
    ]
    seed = settings.get("seed")
    if seed is not None:
        fields.append(("seed", str(int(seed))))
    if "coarse_steps" in settings:
        fields.append(("coarse_steps", str(int(settings["coarse_steps"]))))
    if "coarse_octree" in settings:
        fields.append(("coarse_octree", str(int(settings["coarse_octree"]))))
    if "remove_bg" in settings:
        fields.append(("remove_bg", "1" if settings["remove_bg"] else "0"))
    if "target_faces" in settings:
        fields.append(("target_faces", str(int(settings["target_faces"]))))
    # "heun" (default) or "euler": a first-order integrator halves the forward
    # passes of the refine stage, the stage that dominates a job.
    scheduler = str(settings.get("scheduler") or "").strip().lower()
    if scheduler:
        fields.append(("scheduler", scheduler))
    # Clean, de-plane and decimate on the GPU box so the 4-core host can skip its
    # single-threaded voxel repair when the mesh comes back watertight.
    fields.append(("prepare", "1" if settings.get("prepare", True) else "0"))
    if settings.get("prepare_faces"):
        fields.append(("prepare_faces", str(int(settings["prepare_faces"]))))
    if settings.get("target_mm"):
        fields.append(("target_mm", str(float(settings["target_mm"]))))
    payload, ctype = _multipart(fields, {"image": (image, os.path.basename(image))})
    if job_id:
        # Send our own id so the GPU job is the same object as the Modefy job and
        # a restart can re-attach to it instead of generating a second mesh.
        fields.append(("job_id", job_id))
        payload, ctype = _multipart(fields, {"image": (image, os.path.basename(image))})
    try:
        with _request(_base() + "/jobs", method="POST", headers={"Content-Type": ctype}, data=payload) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        _record_job_action("job-submit", job_id, status="error", detail=f"HTTP {exc.code}: {detail}")
        raise Hi3DError(f"Hi3D submit failed ({exc.code}): {detail}") from exc
    except urllib.error.URLError as exc:
        # The server rejects before it reads the multipart body (a bad token, a
        # full data volume, too many active jobs), so it closes the socket
        # mid-upload and urllib reports a broken pipe instead of that status.
        _record_job_action("job-submit", job_id, status="error", detail=str(exc)[:300])
        if isinstance(exc.reason, (BrokenPipeError, ConnectionResetError)):
            raise Hi3DError(
                "Hi3D GPU closed the connection during upload; the server rejected "
                "the request before reading the body (token, data-volume guard, or "
                f"a starting container), not a network fault: {exc}"
            ) from exc
        raise
    rid = str(body.get("id") or "")
    if not rid:
        _record_job_action("job-submit", job_id, status="error", detail="no job id returned")
        raise Hi3DError("Hi3D submit response had no job id")
    _record_job_action("job-submit", job_id or rid, detail=f"remote={rid}")
    return rid


def _existing(job_id: str):
    """The GPU's record for this job id, or None when it has never seen it."""
    if not job_id:
        return None
    try:
        return _json(_base() + "/jobs/" + job_id)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        if exc.code == 401:
            # Fail here with the real cause: submitting anyway ends in a broken
            # pipe because the server drops the connection mid-upload.
            raise Hi3DError(
                "Hi3D GPU rejected the API token (401); the host token and the "
                "container's HI3D_API_TOKEN do not match"
            ) from exc
        raise


def list_jobs():
    """Every job record on the GPU box, for reconciling against Modefy jobs."""
    body = _json(_base() + "/jobs")
    jobs = body.get("jobs") if isinstance(body, dict) else None
    return [job for job in jobs or [] if isinstance(job, dict)]


def _download(url, dest):
    with _request(url) as resp:
        with open(dest, "wb") as fh:
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                fh.write(chunk)


def generate(image, job_dir, emit, job_id, settings=None):
    if not configured():
        raise Hi3DError(
            "Hi3D Kaggle API is not configured. Add HI3D_API_URL in /etc/modefy/modefy.env."
        )
    settings = settings or {}
    resolution = str(settings.get("resolution", "1024"))
    steps = int(settings.get("num_inference_steps", DEFAULT_STEPS))
    seed = settings.get("seed")

    emit(28, "Submitting to Hi3D GPU")
    status: dict = {}
    state = ""
    try:
        status = _existing(job_id) or {}
        state = str(status.get("status") or "").lower()
    except Hi3DError:
        # A rejected token is not something a submit can work around: fail with
        # the 401 instead of sending a body the server will drop.
        raise
    except Exception as exc:
        print(f"Could not read GPU job {job_id}: {exc}", file=sys.stderr, flush=True)
        status, state = {}, ""

    if state == "done":
        # The GPU already produced this mesh (a previous attempt died during the
        # download, or the instance was stopped before the file came across).
        # Fetching it costs a few MB and no GPU time.
        job = job_id
        _record_job_action("job-attach", job_id, detail="done")
        emit(88, "Fetching the mesh this job already finished on the GPU")
    elif state in {"queued", "running"}:
        job = job_id
        _record_job_action("job-attach", job_id, detail=state)
        emit(30, "Re-attaching to the job already running on the GPU")
    else:
        if state in {"interrupted", "failed"}:
            emit(28, f"Replacing the GPU job that {state} before finishing")
        job = _submit(
            image,
            {**settings, "resolution": resolution, "num_inference_steps": steps},
            job_id=job_id,
        )
        status, state = {}, ""

    started = time.time()
    last = -1
    while state != "done":
        status = _json(_base() + "/jobs/" + job)
        state = str(status.get("status") or "running").lower()
        pct = int(status.get("progress") or 0)
        em_pct = 32 + int(max(0, min(pct, 100)) * 0.52)
        if em_pct != last:
            emit(em_pct, f"Hi3D refinement {pct}%")
            last = em_pct
        if state == "done":
            break
        if state in {"failed", "interrupted"}:
            raise Hi3DError(str(status.get("error") or f"Hi3D job {state}"))
        if time.time() - started > _timeout():
            raise Hi3DError("Hi3D job timed out")
        time.sleep(_poll())

    emit(90, "Downloading refined mesh")
    glb = os.path.join(job_dir, "hi3d_refined.glb")
    url = str(status.get("glb_url") or "").strip()
    try:
        if url:
            _download(url, glb)
        else:
            _download(_base() + "/jobs/" + job + "/output", glb)
    except urllib.error.HTTPError as exc:
        _record_job_action("job-download", job, status="error", detail=f"HTTP {exc.code}")
        raise Hi3DError(f"Hi3D download failed ({exc.code})") from exc
    _record_job_action("job-download", job, detail=glb)
    if not os.path.exists(glb) or os.path.getsize(glb) == 0:
        raise Hi3DError("Hi3D returned an empty GLB")
    try:
        import hashlib

        digest = hashlib.sha256()
        with open(image, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        meta = {"input": digest.hexdigest(), "settings": settings, "id": job, "url": _base() + "/jobs/" + job}
        with open(glb + ".json", "w") as fh:
            json.dump(meta, fh)
    except OSError as exc:
        print(f"Could not write {glb}.json: {exc}", file=sys.stderr, flush=True)
    # The linkage between this Modefy job and the GPU job, kept with the job so a
    # resume can find the remote artifact even without the checkpoint table.
    try:
        with open(os.path.join(job_dir, "hi3d_remote.json"), "w") as fh:
            json.dump(
                {
                    "remote_id": job,
                    "url": _base() + "/jobs/" + job,
                    "base": _base(),
                    "status": "done",
                    "updated": time.time(),
                },
                fh,
                indent=2,
                sort_keys=True,
            )
    except OSError as exc:
        print(f"Could not write hi3d_remote.json: {exc}", file=sys.stderr, flush=True)
    return {
        "glb": glb,
        "id": job,
        "url": _base() + "/jobs/" + job,
        "prepare": status.get("prepare") or {},
        "scheduler": status.get("scheduler") or str((settings or {}).get("scheduler") or ""),
    }