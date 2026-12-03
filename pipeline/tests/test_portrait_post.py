import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import portrait_post


class FakeComfy:
    def __init__(self):
        self.runs = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, code, payload):
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                if self.path == "/prompt":
                    outer.runs += 1
                    self._send(200, {"prompt_id": f"p{outer.runs}"})
                elif self.path == "/upload/image":
                    self._send(200, {"name": "face_restored.png"})
                else:
                    self._send(404, {})

            def do_GET(self):
                if self.path.startswith("/history/"):
                    pid = self.path.split("/")[-1]
                    name = "model.glb" if pid == "p1" else "render.png"
                    self._send(200, {pid: {"status": {"completed": True}, "outputs": {"1": [{"filename": name}]}}})
                elif self.path.startswith("/view"):
                    self.send_response(200)
                    self.send_header("Content-Length", "3")
                    self.end_headers()
                    self.wfile.write(b"IMG")
                else:
                    self._send(404, {})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _pair(value):
    left = np.zeros(512, dtype=np.float32)
    right = np.zeros(512, dtype=np.float32)
    left[0] = 1.0
    right[0] = value
    right[1] = float(np.sqrt(max(0.0, 1.0 - value * value)))
    return left, right


def test_run_posts_bakes_renders_and_scores(tmp_path, monkeypatch):
    server = FakeComfy()
    monkeypatch.setattr(portrait_post, "WORKFLOW_DIR", os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "comfyui", "workflows"))
    source, candidate = _pair(0.71)
    monkeypatch.setattr(portrait_post, "_embed_first_image", lambda path, model_dir: candidate)
    identity = tmp_path / "identity.npy"
    np.save(identity, source)
    face = tmp_path / "face.png"
    face.write_bytes(b"x")
    glb = tmp_path / "model.glb"
    glb.write_bytes(b"y")
    try:
        result = portrait_post.run(str(glb), str(face), str(identity), str(tmp_path / "out"), client=portrait_post.comfy_post.ComfyClient(server.url))
    finally:
        server.close()

    assert result["likeness"]["passed"] is True
    assert result["likeness"]["best"]["cosine"] == pytest.approx(0.71, abs=1e-3)
    assert result["files"][0].endswith("model.glb")
    assert server.runs == 2