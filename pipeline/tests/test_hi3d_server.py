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
    # These tests exercise job handling on a local box, not the auth boundary
    # (test_hi3d_server_auth.py covers that), so run the server in its
    # documented local mode instead of minting a token per request.
    monkeypatch.setattr(server, "API_TOKEN", "")
    monkeypatch.setattr(server, "ALLOW_NO_TOKEN", True)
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


def test_post_accepts_scheduler_and_prepare_fields(api_server):
    content_type, body = _multipart(
        "image",
        "in.png",
        b"pngdata",
        fields={"resolution": "1024", "scheduler": "euler", "prepare": "1", "prepare_faces": "250000"},
    )
    req = Request(f"{api_server}/jobs", data=body, headers={"Content-Type": content_type}, method="POST")
    with urlopen(req, timeout=10) as resp:
        job_id = json.loads(resp.read().decode("utf-8"))["id"]

    job = server._get_job(job_id)
    assert job.scheduler == "euler"
    assert job.prepare is True
    assert job.prepare_faces == 250000

    deadline = time.time() + 10
    while time.time() < deadline:
        _, payload = _get_json(f"{api_server}/jobs/{job_id}")
        if payload["status"] in {"done", "failed"}:
            break
        time.sleep(0.05)
    assert payload["scheduler"] == "euler"
    assert "prepare" in payload


def test_unknown_scheduler_falls_back_to_heun(api_server):
    content_type, body = _multipart("image", "in.png", b"pngdata", fields={"scheduler": "dopey"})
    req = Request(f"{api_server}/jobs", data=body, headers={"Content-Type": content_type}, method="POST")
    with urlopen(req, timeout=10) as resp:
        job_id = json.loads(resp.read().decode("utf-8"))["id"]
    assert server._get_job(job_id).scheduler == "heun"


def test_missing_image_rejected(api_server):
    content_type, body = _multipart("notimage", "in.png", b"pngdata")
    req = Request(f"{api_server}/jobs", data=body, headers={"Content-Type": content_type}, method="POST")
    with pytest.raises(Exception):
        urlopen(req, timeout=10)


class _FakeModel:
    """Stands in for a torch model: records every ``to()`` and is callable."""

    def __init__(self):
        self.devices: list[str] = []
        self.calls = 0

    def to(self, device):
        self.devices.append(device)
        return self

    def __call__(self, *args, **kwargs):
        self.calls += 1
        return [_MeshStub()]


class _MeshStub:
    faces = [0, 0, 0]

    def export(self, path):
        Path(path).write_bytes(b"glTF")


@pytest.fixture()
def fake_torch(monkeypatch):
    """The server imports torch lazily; the test venv has no CUDA build."""
    import types

    mod = types.ModuleType("torch")
    mod.cuda = types.SimpleNamespace(
        is_available=lambda: False, empty_cache=lambda: None
    )

    def manual_seed(seed):
        return seed

    mod.manual_seed = manual_seed
    monkeypatch.setitem(sys.modules, "torch", mod)
    return mod


def _job(job_id: str = "job1", input_path: Path | None = None, remove_bg: bool = False) -> str:
    with server._jobs_lock:
        server._jobs[job_id] = server.Job(
            id=job_id,
            status="running",
            input_path=input_path or Path("in.png"),
            remove_bg=remove_bg,
        )
    return job_id


def _write_png(path: Path) -> Path:
    from PIL import Image

    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGBA", (8, 8), (255, 0, 0, 255)).save(path)
    return path


def test_process_job_returns_coarse_model_to_gpu(monkeypatch, tmp_path, fake_torch):
    """Regression: job 2+ must not decode on the CPU.

    ``_process_job`` parks the coarse model on the CPU so refinement has the GPU,
    and used to leave it there. Every later job then ran the coarse stage on the
    CPU (~40x slower, GPU idle) which presented as a hung job. The model must be
    back on the GPU before the next job's coarse stage runs.
    """
    job_id = _job(input_path=_write_png(tmp_path / "in.png"))
    coarse = _FakeModel()
    monkeypatch.setattr(server, "_coarse", coarse)
    monkeypatch.setattr(server, "_load_coarse", lambda: coarse)
    monkeypatch.setattr(server, "DEVICE", "cuda")
    monkeypatch.setattr(server, "_load_pipeline", lambda: _FakeModel())
    monkeypatch.setattr(server, "REMOVE_BG", False)

    calls: list[str] = []

    class _Mesh:
        faces = [0, 0, 0]

        def export(self, path):
            Path(path).write_bytes(b"glTF")

    class _Result:
        mesh = _Mesh()

    class _Result:
        mesh = _MeshStub()

    def fake_pipeline(*args, **kwargs):
        calls.append("refine")
        return _Result()

    monkeypatch.setattr(server, "_pipeline", fake_pipeline)
    monkeypatch.setattr(server, "_load_pipeline", lambda: fake_pipeline)
    monkeypatch.setattr(server, "_get_job", lambda jid: server._jobs[jid])
    monkeypatch.setattr(server, "_job_dir", lambda jid: tmp_path / jid)
    (tmp_path / job_id).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "_generate_coarse", lambda *a, **k: _MeshStub())

    server._process_job(job_id)

    # The coarse model must end up back on the GPU, not stranded on the CPU.
    assert coarse.devices[-1] == "cuda"
    assert "cpu" in coarse.devices
    assert calls == ["refine"]
    assert server._jobs[job_id].status == "done"


def test_generate_coarse_moves_model_to_device(monkeypatch, fake_torch):
    coarse = _FakeModel()
    monkeypatch.setattr(server, "_coarse", coarse)
    monkeypatch.setattr(server, "DEVICE", "cuda")
    monkeypatch.setattr(server, "_load_coarse", lambda: coarse)
    server._generate_coarse(image=None, seed=0)
    assert coarse.devices == ["cuda"]


def test_harden_hf_snapshot_replaces_symlinks(tmp_path, monkeypatch):
    """SPARC3D refuses to load a repo containing symlinks, so the cache is hardened."""
    hub = tmp_path / "hub"
    repo = hub / "models--org--model"
    (repo / "blobs").mkdir(parents=True)
    snap = repo / "snapshots" / "rev1" / "vae"
    snap.mkdir(parents=True)
    blob = repo / "blobs" / "abc123"
    blob.write_text("config")
    link = snap / "config.json"
    link.symlink_to(blob)

    monkeypatch.setenv("HF_HOME", str(tmp_path))
    server._harden_hf_snapshot("org/model")

    assert not link.is_symlink()
    assert link.read_text() == "config"
    # Same inode as the blob: no duplicated disk.
    assert link.stat().st_ino == blob.stat().st_ino


def test_process_job_writes_job_log(monkeypatch, tmp_path, fake_torch):
    """A job that dies must leave a trace on the volume, not only on stdout."""
    job_id = _job(input_path=_write_png(tmp_path / "in.png"))
    monkeypatch.setattr(server, "_get_job", lambda jid: server._jobs[jid])
    monkeypatch.setattr(server, "_job_dir", lambda jid: tmp_path / jid)
    (tmp_path / job_id).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(server, "_coarse", None)
    monkeypatch.setattr(server, "REMOVE_BG", False)

    def boom(*a, **k):
        raise RuntimeError("simulated GPU fault")

    monkeypatch.setattr(server, "_generate_coarse", boom)
    server._process_job(job_id)

    log = (tmp_path / job_id / "job.log").read_text()
    assert "simulated GPU fault" in log
    assert server._jobs[job_id].status == "failed"


def test_cancel_marks_the_job_and_stops_at_the_next_step(api_server):
    """A cancel must stop a running job, not just record it.

    Modefy kills its own process and walks away, but the box keeps a single
    worker thread: an orphaned job blocks every later job until it finishes.
    """
    content_type, body = _multipart(
        "image", "in.png", b"pngdata", fields={"resolution": "1024", "num_inference_steps": "20"}
    )
    req = Request(f"{api_server}/jobs", data=body, headers={"Content-Type": content_type}, method="POST")
    with urlopen(req, timeout=10) as resp:
        job_id = json.loads(resp.read().decode("utf-8"))["id"]

    cancel = Request(f"{api_server}/jobs/{job_id}/cancel", data=b"", method="POST")
    with urlopen(cancel, timeout=10) as resp:
        assert resp.status == 200
        assert json.loads(resp.read().decode("utf-8"))["cancelled"] is True

    assert server._get_job(job_id).cancelled is True
    with pytest.raises(server._JobCancelled):
        server._check_cancel(job_id)


def test_cancel_unknown_job_is_404(api_server):
    cancel = Request(f"{api_server}/jobs/nosuchjob01/cancel", data=b"", method="POST")
    try:
        urlopen(cancel, timeout=10)
    except Exception as exc:
        assert getattr(exc, "code", None) == 404, exc
    else:
        raise AssertionError("cancelling an unknown job must 404")


def test_cancelled_before_start_never_touches_the_gpu(tmp_path, monkeypatch):
    """The pre-flight cancel must short-circuit before the coarse model is loaded."""
    monkeypatch.setattr(server, "DATA_DIR", tmp_path / "jobs2")
    server.DATA_DIR.mkdir(parents=True, exist_ok=True)
    job_dir = server._job_dir("cancelled01")
    (job_dir / "input.png").write_bytes(b"pngdata")
    job = server.Job(id="cancelled01", status="queued", input_path=job_dir / "input.png", remove_bg=False)
    with server._jobs_lock:
        server._jobs["cancelled01"] = job

    def boom(*a, **k):
        raise AssertionError("a cancelled job must not run the pipeline")

    monkeypatch.setattr(server, "_generate_coarse", boom)
    with server._jobs_lock:
        server._jobs["cancelled01"].cancelled = True
    server._process_job("cancelled01")
    assert server._get_job("cancelled01").status == "cancelled"
    assert "cancelled before start" in (job_dir / "job.log").read_text()


def test_ensure_weights_runs_the_bake_and_logs_progress(tmp_path, monkeypatch):
    manifest = tmp_path / "weights" / "bake-manifest.json"
    monkeypatch.setattr(server, "WEIGHTS_MANIFEST", manifest)
    job_dir = server._job_dir("weights01")
    job_dir.mkdir(parents=True, exist_ok=True)
    calls = []

    class FakeProcess:
        stdout = iter(["[bake] weights 20% (2.6 / 13.0 GB)\n", "fetching model\n"])

        def wait(self):
            return 0

    def fake_popen(args, **kwargs):
        calls.append((args, kwargs))
        return FakeProcess()

    monkeypatch.setattr(server.subprocess, "Popen", fake_popen)
    server._ensure_weights("weights01")

    assert calls and calls[0][0][-1] == "/app/bake_weights.py"
    assert calls[0][1]["env"]["BAKE_PROGRESS"] == "1"
    log = (job_dir / "job.log").read_text()
    assert "weights 20%" in log
    assert "fetching model" not in log


def test_ensure_weights_skips_when_the_manifest_exists(tmp_path, monkeypatch):
    manifest = tmp_path / "weights" / "bake-manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("{}")
    monkeypatch.setattr(server, "WEIGHTS_MANIFEST", manifest)

    def boom(*_args, **_kwargs):
        raise AssertionError("weights are present; nothing to download")

    monkeypatch.setattr(server.subprocess, "Popen", boom)
    server._ensure_weights("present01")


def test_ensure_weights_fails_the_job_when_the_bake_exits_nonzero(tmp_path, monkeypatch):
    manifest = tmp_path / "weights" / "bake-manifest.json"
    monkeypatch.setattr(server, "WEIGHTS_MANIFEST", manifest)
    job_dir = server._job_dir("weights02")
    job_dir.mkdir(parents=True, exist_ok=True)

    class FakeProcess:
        stdout = iter(["[bake] weights 20% (2.6 / 13.0 GB)\n"])

        def wait(self):
            return 3

    monkeypatch.setattr(server.subprocess, "Popen", lambda *a, **k: FakeProcess())
    with pytest.raises(RuntimeError, match="weight download failed"):
        server._ensure_weights("weights02")
