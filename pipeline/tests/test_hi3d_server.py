from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

import pytest

ROOT = Path(__file__).resolve().parents[2]
DOCKER_DIR = ROOT / "docker-hi3d"
if str(DOCKER_DIR) not in sys.path:
    sys.path.insert(0, str(DOCKER_DIR))

import server  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_server_state(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "DATA_DIR", tmp_path / "jobs")
    server.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with server._jobs_lock:
        server._jobs.clear()
    while not server._queue.empty():
        try:
            server._queue.get_nowait()
            server._queue.task_done()
        except Exception:
            break
    yield
    with server._jobs_lock:
        server._jobs.clear()


@pytest.fixture()
def api_server(monkeypatch):
    def fake_process(job_id: str) -> None:
        job = server._get_job(job_id)
        if not job:
            return
        server._set_job(job_id, status="running", progress=10)
        glb_path = server._job_dir(job_id) / "refined.glb"
        glb_path.write_bytes(b"glTF-fake")
        server._set_job(job_id, status="done", progress=100, glb_path=glb_path, error=None)

    monkeypatch.setattr(server, "_process_job", fake_process)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    try:
        yield base
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _multipart(field_name: str, filename: str, content: bytes, content_type: str = "image/png", fields: dict[str, str] | None = None):
    boundary = "----modefytestboundary"
    body = io.BytesIO()
    for key, value in (fields or {}).items():
        body.write(f"--{boundary}\r\n".encode())
        body.write(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode())
        body.write(str(value).encode())
        body.write(b"\r\n")
    body.write(f"--{boundary}\r\n".encode())
    body.write(
        f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'.encode()
    )
    body.write(f"Content-Type: {content_type}\r\n\r\n".encode())
    body.write(content)
    body.write(f"\r\n--{boundary}--\r\n".encode())
    return f"multipart/form-data; boundary={boundary}", body.getvalue()


def _get_json(url: str):
    with urlopen(url, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def test_health(api_server):
    status, payload = _get_json(f"{api_server}/health")
    assert status == 200
    assert payload["ok"] is True


def test_post_and_poll_job(api_server):
    content_type, body = _multipart("image", "in.png", b"pngdata", fields={"resolution": "1024", "num_inference_steps": "20", "seed": "7"})
    req = Request(f"{api_server}/jobs", data=body, headers={"Content-Type": content_type}, method="POST")
    with urlopen(req, timeout=10) as resp:
        created = json.loads(resp.read().decode("utf-8"))
    assert "id" in created
    job_id = created["id"]

    deadline = time.time() + 10
    payload = None
    while time.time() < deadline:
        _, payload = _get_json(f"{api_server}/jobs/{job_id}")
        if payload["status"] in {"done", "failed"}:
            break
        time.sleep(0.05)
    assert payload is not None
    assert payload["status"] == "done"
    assert payload["progress"] == 100
    assert payload["glb_url"].endswith(f"/jobs/{job_id}/output")

    with urlopen(payload["glb_url"], timeout=10) as resp:
        assert resp.status == 200
        assert resp.read() == b"glTF-fake"


def test_missing_image_rejected(api_server):
    content_type, body = _multipart("notimage", "in.png", b"pngdata")
    req = Request(f"{api_server}/jobs", data=body, headers={"Content-Type": content_type}, method="POST")
    with pytest.raises(Exception):
        urlopen(req, timeout=10)
