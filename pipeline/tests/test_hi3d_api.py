import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import trimesh

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import hi3d_api
import gpu_manager
import run_job


@pytest.fixture(autouse=True)
def _isolate_gpu_state(tmp_path, monkeypatch):
    """Keep recorded GPU actions out of the real state database."""
    monkeypatch.setenv("HI3D_VAST_STATE_PATH", str(tmp_path / "gpu-state.json"))


def _glb_bytes():
    return trimesh.creation.box(extents=[1.0, 1.0, 1.0]).export(file_type="glb")


class FakeWorkspace:
    def __init__(self, statuses=None):
        self.lock = threading.Lock()
        self.posts = []
        self.statuses = list(statuses or [])
        self.final_glb = _glb_bytes()
        self.fail_submit = False
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"

    def _handler(self):
        ws = self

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

            def do_POST(self):
                ws.posts.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "content_type": self.headers.get("Content-Type"),
                        "body": self.rfile.read(int(self.headers.get("Content-Length", 0))),
                    }
                )
                if ws.fail_submit:
                    self._send('{"error":"boom"}', status=500)
                    return
                self._send('{"id":"job-1"}', status=201)

            def do_GET(self):
                if self.path == "/jobs/job-1":
                    status = ws.statuses.pop(0) if ws.statuses else {"status": "running", "progress": 0}
                    self._send(json.dumps(status))
                elif self.path == "/jobs/job-1/output":
                    self._send(ws.final_glb, ctype="application/octet-stream")
                else:
                    self._send('{"error":"not found"}', status=404)

        return Handler

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def workspace(tmp_path):
    ws = FakeWorkspace()
    yield ws
    ws.close()


def _write_image(tmp_path):
    img = tmp_path / "input.png"
    img.write_bytes(b"imagedata")
    return str(img)


def test_unconfigured_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("HI3D_API_URL", raising=False)
    assert hi3d_api.configured() is False
    with pytest.raises(hi3d_api.Hi3DError):
        hi3d_api.generate(_write_image(tmp_path), str(tmp_path), lambda *a: None, "j")


def test_submit_polls_downloads_and_sends_fields(tmp_path, monkeypatch, workspace):
    workspace.statuses = [{"status": "running", "progress": 10}, {"status": "done", "progress": 100}]
    monkeypatch.setenv("HI3D_API_URL", workspace.url)
    monkeypatch.setenv("HI3D_API_TOKEN", "hunter2")
    monkeypatch.setenv("HI3D_POLL_SECONDS", "0.05")
    emits = []

    out = hi3d_api.generate(
        _write_image(tmp_path), str(tmp_path), lambda p, m: emits.append((p, m)), "j",
        settings={"resolution": 1536, "num_inference_steps": 30, "seed": 7},
    )

    assert out["id"] == "job-1"
    assert out["url"] == workspace.url + "/jobs/job-1"
    with open(out["glb"], "rb") as fh:
        assert fh.read() == workspace.final_glb
    assert len(workspace.posts) == 1
    post = workspace.posts[0]
    assert post["auth"] == "Bearer hunter2"
    body = post["body"].decode("utf-8", "replace")
    assert 'name="resolution"' in body and "1536" in body
    assert 'name="num_inference_steps"' in body and "30" in body
    assert 'name="seed"' in body and "7" in body
    assert any("Hi3D refinement 10%" in m for _, m in emits)
    assert any("Downloading refined mesh" in m for _, m in emits)


def test_generate_records_gpu_job_actions(tmp_path, monkeypatch, workspace):
    workspace.statuses = [{"status": "done", "progress": 100}]
    monkeypatch.setenv("HI3D_API_URL", workspace.url)
    monkeypatch.setenv("HI3D_POLL_SECONDS", "0.05")

    hi3d_api.generate(_write_image(tmp_path), str(tmp_path), lambda *a: None, "job-actions")

    actions = {row["action"]: row for row in gpu_manager.list_actions(20)}
    assert actions["job-submit"]["managed"] == 0
    assert actions["job-submit"]["via"] == "job"
    assert actions["job-download"]["managed"] == 0


def test_no_glb_url_falls_back_to_output_endpoint(tmp_path, monkeypatch, workspace):
    workspace.statuses = [{"status": "done", "progress": 100}]
    monkeypatch.setenv("HI3D_API_URL", workspace.url)
    monkeypatch.setenv("HI3D_POLL_SECONDS", "0.05")

    out = hi3d_api.generate(_write_image(tmp_path), str(tmp_path), lambda *a: None, "j")

    with open(out["glb"], "rb") as fh:
        assert fh.read() == workspace.final_glb


def test_failed_status_raises(tmp_path, monkeypatch, workspace):
    workspace.statuses = [{"status": "failed", "error": "refinement blew up"}]
    monkeypatch.setenv("HI3D_API_URL", workspace.url)
    monkeypatch.setenv("HI3D_POLL_SECONDS", "0.05")

    with pytest.raises(hi3d_api.Hi3DError, match="refinement blew up"):
        hi3d_api.generate(_write_image(tmp_path), str(tmp_path), lambda *a: None, "j")


def test_timeout_raises(tmp_path, monkeypatch, workspace):
    workspace.statuses = [{"status": "running", "progress": 0}]
    monkeypatch.setenv("HI3D_API_URL", workspace.url)
    monkeypatch.setenv("HI3D_POLL_SECONDS", "0.01")
    monkeypatch.setenv("HI3D_TIMEOUT_SECONDS", "0.2")

    with pytest.raises(hi3d_api.Hi3DError, match="timed out"):
        hi3d_api.generate(_write_image(tmp_path), str(tmp_path), lambda *a: None, "j")


def test_submit_error_raises(tmp_path, monkeypatch, workspace):
    workspace.fail_submit = True
    monkeypatch.setenv("HI3D_API_URL", workspace.url)

    with pytest.raises(hi3d_api.Hi3DError, match="submit failed"):
        hi3d_api.generate(_write_image(tmp_path), str(tmp_path), lambda *a: None, "j")


def test_hi3d_settings_resolution_maps_quality():
    assert run_job.hi3d_settings({"quality": "draft"})["resolution"] == 512
    assert run_job.hi3d_settings({"quality": "balanced"})["resolution"] == 1024
    assert run_job.hi3d_settings({"quality": "fine"})["resolution"] == 1536
    assert run_job.hi3d_settings({"quality": "high"})["resolution"] == 1536
    assert run_job.hi3d_settings({"quality": "portrait"})["resolution"] == 1024
    assert run_job.hi3d_settings({"quality": "nonsense"})["resolution"] == 1024
    assert run_job.hi3d_settings({"quality": "fine"})["num_inference_steps"] == 25


def test_hi3d_settings_env_steps_and_seed(monkeypatch):
    monkeypatch.setenv("HI3D_STEPS", "40")
    monkeypatch.setenv("HI3D_SEED", "99")
    settings = run_job.hi3d_settings({"quality": "high"})
    assert settings["num_inference_steps"] == 40
    assert settings["seed"] == 99


def test_finalize_export_writes_exports(tmp_path):
    mesh = trimesh.creation.box(extents=[5.0, 5.0, 10.0])
    files = {}

    stats, files = run_job._finalize_export(
        mesh, {"rig": "auto", "texture": False}, str(tmp_path), 100, True, 0.8, None,
        time.time(), 128, "", "Hi3D v1.0", files,
    )

    for name in ("model.stl", "model.obj", "model.glb"):
        assert os.path.exists(os.path.join(tmp_path, name))
    assert stats["heightMm"] == pytest.approx(100.0, abs=1.0)
    assert stats["watertight"] is True
    assert stats["resolution"] == 128

def test_generate_attaches_to_a_finished_remote_job_instead_of_regenerating(tmp_path, monkeypatch):
    """A GPU job that already finished must be downloaded, not paid for twice.

    This is the crash case: the container was stopped after it produced the GLB
    but before the host copied it, so the artifact is on the GPU disk and the
    Mesh has to come across with no new generation.
    """
    submitted = []
    monkeypatch.setenv("HI3D_API_URL", "")
    monkeypatch.setenv("HI3D_API_URL", "http://gpu.test")
    monkeypatch.setattr(hi3d_api, "_existing", lambda jid: {"status": "done", "progress": 100, "prepare": {}})
    monkeypatch.setattr(hi3d_api, "_submit", lambda *a, **k: submitted.append(a) or "regenerated")

    def fake_download(url, dest):
        with open(dest, "wb") as fh:
            fh.write(b"GLBDATA")

    monkeypatch.setattr(hi3d_api, "_download", fake_download)
    image = tmp_path / "in.png"
    image.write_bytes(b"PNG")

    out = hi3d_api.generate(str(image), str(tmp_path), lambda *a, **k: None, "mxjob1", settings={})

    assert submitted == []
    assert open(out["glb"], "rb").read() == b"GLBDATA"
    linkage = json.loads((tmp_path / "hi3d_remote.json").read_text())
    assert linkage["remote_id"] == "mxjob1"
    assert linkage["status"] == "done"


def test_generate_resubmits_under_the_same_id_when_the_remote_job_was_interrupted(tmp_path, monkeypatch):
    """An interrupted job cannot continue, so the same id is resubmitted."""
    submitted = []
    monkeypatch.setenv("HI3D_API_URL", "http://gpu.test")
    monkeypatch.setattr(hi3d_api, "_existing", lambda jid: {"status": "interrupted"})
    monkeypatch.setattr(hi3d_api, "_submit", lambda image, settings, job_id="": submitted.append(job_id) or "mxjob1")
    monkeypatch.setattr(hi3d_api, "_json", lambda url: {"status": "done", "progress": 100})

    def fake_download(url, dest):
        with open(dest, "wb") as fh:
            fh.write(b"GLB")

    monkeypatch.setattr(hi3d_api, "_download", fake_download)
    image = tmp_path / "in.png"
    image.write_bytes(b"PNG")

    out = hi3d_api.generate(str(image), str(tmp_path), lambda *a, **k: None, "mxjob1", settings={})

    assert submitted == ["mxjob1"]
    assert out["glb"].endswith("hi3d_refined.glb")
