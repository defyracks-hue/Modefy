import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import comfy_post


class FakeComfy:
    def __init__(self, status="completed", fail_prompt=False):
        self.status = status
        self.fail_prompt = fail_prompt
        self.posts = []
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
                outer.posts.append((self.path, self.rfile.read(length)))
                if self.path == "/prompt":
                    if outer.fail_prompt:
                        self._send(500, {"error": "boom"})
                    else:
                        self._send(200, {"prompt_id": "p1"})
                else:
                    self._send(404, {})

            def do_GET(self):
                if self.path.startswith("/history/p1"):
                    entry = {
                        "p1": {
                            "status": {"completed": outer.status == "completed", "status_str": outer.status, "messages": []},
                            "outputs": {"save": [{"filename": "model.glb", "subfolder": "", "type": "output"}]},
                        }
                    }
                    self._send(200, entry)
                elif self.path.startswith("/view"):
                    self.send_response(200)
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(b"GLB!")
                else:
                    self._send(404, {})

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake():
    server = FakeComfy()
    yield server
    server.close()


def test_run_submits_and_downloads(fake, tmp_path):
    client = comfy_post.ComfyClient(fake.url)
    workflow = {"1": {"class_type": "Save3D"}}

    written = client.run(workflow, str(tmp_path))

    assert written == [str(tmp_path / "model.glb")]
    assert open(written[0], "rb").read() == b"GLB!"
    assert fake.posts[0][0] == "/prompt"
    assert json.loads(fake.posts[0][1])["prompt"] == workflow


def test_prompt_failure_raises():
    server = FakeComfy(fail_prompt=True)
    try:
        client = comfy_post.ComfyClient(server.url)
        with pytest.raises(comfy_post.ComfyError):
            client.submit({"1": {"class_type": "Save3D"}})
    finally:
        server.close()


def test_failed_status_raises():
    server = FakeComfy(status="error")
    try:
        client = comfy_post.ComfyClient(server.url)
        with pytest.raises(comfy_post.ComfyError):
            client.wait("p1", timeout=5, interval=0.01)
    finally:
        server.close()

def test_base_url_falls_back_to_the_url_file(tmp_path, monkeypatch):
    url_file = tmp_path / "comfy-url"
    url_file.write_text("https://abc.loca.lt\n")
    monkeypatch.setattr(comfy_post, "COMFY_URL_FILE", str(url_file))
    monkeypatch.delenv("COMFY_URL", raising=False)

    assert comfy_post.ComfyClient().base_url == "https://abc.loca.lt"


def test_env_url_wins_over_the_file(tmp_path, monkeypatch):
    url_file = tmp_path / "comfy-url"
    url_file.write_text("https://file.loca.lt")
    monkeypatch.setattr(comfy_post, "COMFY_URL_FILE", str(url_file))
    monkeypatch.setenv("COMFY_URL", "https://env.loca.lt")

    assert comfy_post.ComfyClient().base_url == "https://env.loca.lt"
