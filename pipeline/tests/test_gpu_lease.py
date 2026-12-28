import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import trimesh
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import hi3d_api
import run_job
import vast_hi3d


@pytest.fixture(autouse=True)
def _isolate_gpu_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HI3D_VAST_STATE_PATH", str(tmp_path / "gpu-state.sqlite3"))
    monkeypatch.setenv("HI3D_GPU_DAEMON_AUTOSTART", "0")
    # run_job.main() writes this directly; record it so pytest restores it.
    monkeypatch.setenv("HI3D_VAST_GPU", "gb10")


def _glb_bytes():
    body = trimesh.creation.icosphere(subdivisions=2, radius=0.6)
    return body.export(file_type="glb")


class FakePoolDaemon:
    def __init__(self, job_url, token="lease-token-abc", acquire_status=200, acquire_error=""):
        self.job_url = job_url
        self.token = token
        self.acquire_status = acquire_status
        self.acquire_error = acquire_error
        self.calls = {"health": 0, "settings": 0, "acquire": [], "heartbeat": [], "release": []}
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def _handler(self):
        daemon = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, body, status=200):
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self):
                length = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(length) or b"{}")

            def do_GET(self):
                if self.path == "/health":
                    daemon.calls["health"] += 1
                    self._send({"ok": True})
                elif self.path == "/settings":
                    daemon.calls["settings"] += 1
                    self._send({"acquire_timeout_seconds": 60.0, "max_instances": 2})
                else:
                    self._send({"error": "not found"}, 404)

            def do_POST(self):
                body = self._body()
                if self.path == "/acquire":
                    daemon.calls["acquire"].append(body)
                    if daemon.acquire_status != 200:
                        self._send({"error": daemon.acquire_error}, daemon.acquire_status)
                        return
                    self._send(
                        {
                            "jobId": body.get("jobId"),
                            "instanceId": "inst-lease",
                            "gpu": body.get("gpu"),
                            "url": daemon.job_url,
                            "apiToken": daemon.token,
                            "dph": 0.5,
                        }
                    )
                elif self.path == "/heartbeat":
                    daemon.calls["heartbeat"].append(body)
                    self._send({"ok": True})
                elif self.path == "/release":
                    daemon.calls["release"].append(body)
                    self._send({"ok": True})
                else:
                    self._send({"error": "not found"}, 404)

        return Handler


class FakeJobApi:
    def __init__(self, statuses=None):
        self.statuses = list(
            statuses
            or [
                {"status": "running", "progress": 10},
                {"status": "running", "progress": 40},
                {"status": "running", "progress": 70},
                {
                    "status": "done",
                    "progress": 100,
                    "prepare": {"watertight": True, "printReady": True, "windingConsistent": True},
                },
            ]
        )
        self.auth = []
        self.paths = []
        self.final_glb = _glb_bytes()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def _handler(self):
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, content, status=200, ctype="application/json"):
                if isinstance(content, str):
                    content = content.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def _record(self):
                api.auth.append(self.headers.get("Authorization"))
                api.paths.append(self.path)

            def do_POST(self):
                self._record()
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self._send('{"id":"remote-1"}', status=201)

            def do_GET(self):
                self._record()
                if self.path == "/jobs/remote-1/output":
                    self._send(api.final_glb, ctype="application/octet-stream")
                elif self.path == "/jobs/remote-1":
                    status = api.statuses.pop(0) if api.statuses else {"status": "done", "progress": 100}
                    self._send(json.dumps(status))
                else:
                    self._send('{"error":"not found"}', status=404)

        return Handler


@pytest.fixture
def pool():
    api = FakeJobApi()
    daemon = FakePoolDaemon(api.url)
    yield daemon, api
    daemon.close()
    api.close()


def _setup_job(tmp_path, gpu="5090"):
    Image.new("RGB", (48, 48), (30, 90, 160)).save(tmp_path / "input.png")
    (tmp_path / "job.json").write_text(
        json.dumps(
            {
                "id": "lease-job",
                "options": {"engine": "hi3d", "quality": "draft", "hi3dGpu": gpu, "texture": False},
                "source": "input.png",
            }
        )
    )
    return str(tmp_path)


def _pool_env(monkeypatch, daemon_url):
    monkeypatch.setenv("HI3D_GPU_POOL", "1")
    monkeypatch.setenv("HI3D_GPU_DAEMON_URL", daemon_url)
    monkeypatch.setenv("HI3D_GPU_DAEMON_AUTOSTART", "0")
    # run_job.main() writes these directly; set them so pytest restores them.
    monkeypatch.setenv("HI3D_GPU_BACKEND", "")
    monkeypatch.setenv("HI3D_API_URL", "")
    monkeypatch.setenv("HI3D_API_TOKEN", "")
    monkeypatch.delenv("VAST_API_KEY", raising=False)
    monkeypatch.setenv("HI3D_POLL_SECONDS", "0.02")
    monkeypatch.setenv("HI3D_GPU_HEARTBEAT_SECONDS", "0.01")


def _run_main(job_dir, image, resume=False):
    sys.argv = ["run_job.py", "--dir", job_dir, "--image", image, "--stage", "render"]
    if resume:
        sys.argv.append("--resume")
    run_job.main()


def test_lease_url_and_token_come_from_the_payload_and_heartbeat_runs(monkeypatch, tmp_path, pool):
    daemon, api = pool
    job_dir = _setup_job(tmp_path)
    _pool_env(monkeypatch, daemon.url)

    def boom(*args, **kwargs):
        raise AssertionError("pool mode must not call the legacy vast_hi3d lease")

    monkeypatch.setattr(vast_hi3d, "lease_acquire", boom)
    monkeypatch.setattr(vast_hi3d, "lease_release", boom)
    monkeypatch.setattr(vast_hi3d, "ensure_ready", boom)
    monkeypatch.setattr(vast_hi3d, "load_state", boom)

    _run_main(job_dir, os.path.join(job_dir, "input.png"))

    assert len(daemon.calls["acquire"]) == 1
    lease = daemon.calls["acquire"][0]
    assert lease["jobId"] == "lease-job"
    assert lease["gpu"] == "5090d"
    assert lease["timeoutS"] == 60.0
    assert daemon.calls["settings"] >= 1

    assert os.environ["HI3D_API_URL"] == api.url
    assert os.environ["HI3D_API_TOKEN"] == "lease-token-abc"
    assert api.auth, "the job never reached the leased Hi3D workspace"
    assert set(api.auth) == {"Bearer lease-token-abc"}

    assert len(daemon.calls["heartbeat"]) >= 1
    assert [call["jobId"] for call in daemon.calls["release"]] == ["lease-job"]
    assert os.path.exists(os.path.join(job_dir, "model.stl"))

    time.sleep(0.05)
    settled = len(daemon.calls["heartbeat"])
    time.sleep(0.05)
    assert len(daemon.calls["heartbeat"]) == settled


def test_release_runs_when_generation_raises(monkeypatch, tmp_path, pool):
    daemon, api = pool
    job_dir = _setup_job(tmp_path)
    _pool_env(monkeypatch, daemon.url)

    def explode(*args, **kwargs):
        raise RuntimeError("gpu exploded")

    monkeypatch.setattr(hi3d_api, "generate", explode)

    with pytest.raises(SystemExit):
        _run_main(job_dir, os.path.join(job_dir, "input.png"))

    assert len(daemon.calls["acquire"]) == 1
    assert [call["jobId"] for call in daemon.calls["release"]] == ["lease-job"]


def test_reused_checkpoint_skips_acquire(monkeypatch, tmp_path, pool):
    daemon, api = pool
    job_dir = _setup_job(tmp_path)
    _pool_env(monkeypatch, daemon.url)

    _run_main(job_dir, os.path.join(job_dir, "input.png"))
    assert len(daemon.calls["acquire"]) == 1

    monkeypatch.delenv("HI3D_API_URL", raising=False)
    _run_main(job_dir, os.path.join(job_dir, "input.png"), resume=True)
    assert len(daemon.calls["acquire"]) == 1
    assert len(daemon.calls["release"]) == 1


def test_static_api_url_skips_acquire(monkeypatch, tmp_path, pool):
    daemon, api = pool
    job_dir = _setup_job(tmp_path)
    _pool_env(monkeypatch, daemon.url)
    monkeypatch.setenv("HI3D_API_URL", api.url)
    monkeypatch.setenv("HI3D_API_TOKEN", "static-token")

    _run_main(job_dir, os.path.join(job_dir, "input.png"))

    assert daemon.calls["acquire"] == []
    assert daemon.calls["heartbeat"] == []
    assert daemon.calls["release"] == []
    assert api.auth and set(api.auth) == {"Bearer static-token"}


def test_over_cap_timeout_fails_with_a_clear_no_slot_message(monkeypatch, tmp_path, capsys):
    api = FakeJobApi()
    daemon = FakePoolDaemon(
        api.url,
        acquire_status=504,
        acquire_error="No GPU became available for job lease-job in 60s",
    )
    try:
        job_dir = _setup_job(tmp_path)
        _pool_env(monkeypatch, daemon.url)

        with pytest.raises(SystemExit):
            _run_main(job_dir, os.path.join(job_dir, "input.png"))

        output = capsys.readouterr()
        assert "no GPU slot for 5090d" in output.out + output.err
        assert daemon.calls["release"] == []
        assert daemon.calls["heartbeat"] == []
        assert not os.path.exists(os.path.join(job_dir, "model.stl"))
    finally:
        daemon.close()
        api.close()


def test_unreachable_daemon_fails_before_any_gpu_call(monkeypatch, tmp_path, capsys):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()

    job_dir = _setup_job(tmp_path)
    _pool_env(monkeypatch, f"http://127.0.0.1:{dead_port}")

    with pytest.raises(SystemExit):
        _run_main(job_dir, os.path.join(job_dir, "input.png"))

    output = capsys.readouterr()
    assert "GPU manager unreachable" in output.out + output.err
    assert not os.path.exists(os.path.join(job_dir, "model.stl"))
