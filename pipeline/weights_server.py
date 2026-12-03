from __future__ import annotations

import hmac
import json
import os
import re
import posixpath
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

ROOT = Path(os.environ.get("HY3D_WEIGHTS_DIR", "/opt/modefy/weights-hunyuan")).resolve()
TOKEN_FILE = Path(os.environ.get("HY3D_WEIGHTS_TOKEN_FILE", "/etc/modefy/hy3d-weights.token"))
HOST = os.environ.get("HY3D_WEIGHTS_HOST", "127.0.0.1")
PORT = int(os.environ.get("HY3D_WEIGHTS_PORT", "8111"))
PREFIX = "hy3d-weights"
REQUIRED = (
    "tencent/Hunyuan3D-2.1/hunyuan3d-dit-v2-1/model.fp16.ckpt",
    "tencent/Hunyuan3D-2.1/hunyuan3d-paintpbr-v2-1/unet/diffusion_pytorch_model.bin",
    "facebook/dinov2-giant/model.safetensors",
    "RealESRGAN_x4plus.pth",
    "u2net/u2net.onnx",
)
INCLUDE = (
    "tencent/Hunyuan3D-2.1/",
    "facebook/dinov2-giant/",
)
MV_INCLUDE = "tencent/Hunyuan3D-2mv/"
MV_FILES = (
    "tencent/Hunyuan3D-2mv/hunyuan3d-dit-v2-mv/model.fp16.ckpt",
    "tencent/Hunyuan3D-2mv/hunyuan3d-dit-v2-mv/config.yaml",
)
STANDALONE = {"RealESRGAN_x4plus.pth", "u2net/u2net.onnx"}
EXCLUDE_PARTS = {".cache", ".git", "__pycache__"}
EXCLUDE_NAMES = {"dataset-metadata.json", "_STAGED"}


def token() -> str:
    value = TOKEN_FILE.read_text().strip()
    if not value:
        raise RuntimeError("empty weight server token")
    return value


def included(rel: str) -> bool:
    if rel in EXCLUDE_NAMES or rel.endswith(".part") or rel.endswith(".lock"):
        return False
    parts = rel.split("/")
    if any(part in EXCLUDE_PARTS or part.startswith(".") for part in parts):
        return False
    return rel in STANDALONE or rel.startswith(INCLUDE) or rel.startswith(MV_INCLUDE)


def manifest() -> dict:
    files = []
    mv_files = []
    total = 0
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT).as_posix()
        if not included(rel):
            continue
        size = path.stat().st_size
        entry = {"path": rel, "size": size}
        if rel.startswith(MV_INCLUDE):
            mv_files.append(entry)
            continue
        files.append(entry)
        total += size
    files.sort(key=lambda item: item["path"])
    mv_files.sort(key=lambda item: item["path"])
    present = {item["path"] for item in files}
    mv_present = {item["path"] for item in mv_files}
    ready = all(rel in present for rel in REQUIRED)
    return {
        "version": 1,
        "ready": ready,
        "total": total,
        "files": files,
        "required": list(REQUIRED),
        "mv_ready": all(rel in mv_present for rel in MV_FILES),
        "mv_files": mv_files,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "hy3d-weights/1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        message = fmt % args
        try:
            message = message.replace(token(), "<token>")
        except Exception:
            pass
        sys.stdout.write("%s - %s\n" % (self.address_string(), message))
        sys.stdout.flush()

    def _headers(self, status: int, length: int, content_type: str, extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra:
            for key, value in extra.items():
                self.send_header(key, value)
        self.end_headers()

    def _route(self) -> tuple[str, str] | None:
        path = unquote(urlsplit(self.path).path)
        parts = [part for part in path.split("/") if part]
        if parts and parts[0] == PREFIX:
            parts = parts[1:]
        if not parts:
            return None
        expected = token()
        if not hmac.compare_digest(parts[0], expected):
            return None
        return parts[1], "/".join(parts[2:]) if len(parts) > 2 else ""

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode()
        self._headers(status, len(body), "application/json", {"Cache-Control": "no-store"})
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_error(self, status: int) -> None:
        body = HTTPStatus(status).phrase.encode()
        self._headers(status, len(body), "text/plain; charset=utf-8", {"Cache-Control": "no-store"})
        if self.command != "HEAD":
            self.wfile.write(body)

    def _send_file(self, rel: str) -> None:
        if not included(rel):
            self._send_error(HTTPStatus.NOT_FOUND)
            return
        target = ROOT / rel
        try:
            if os.path.commonpath([str(ROOT), str(target)]) != str(ROOT):
                self._send_error(HTTPStatus.NOT_FOUND)
                return
        except ValueError:
            self._send_error(HTTPStatus.NOT_FOUND)
            return
        if not target.is_file():
            self._send_error(HTTPStatus.NOT_FOUND)
            return
        size = target.stat().st_size
        start, end = 0, size - 1
        status = HTTPStatus.OK
        range_header = self.headers.get("Range")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if match:
                first, last = match.group(1), match.group(2)
                if first:
                    start = int(first)
                    if last:
                        end = min(int(last), size - 1)
                elif last:
                    start = max(0, size - int(last))
                if start > end or start >= size:
                    self._headers(
                        HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE,
                        0,
                        "application/octet-stream",
                        {"Content-Range": f"bytes */{size}"},
                    )
                    return
                status = HTTPStatus.PARTIAL_CONTENT
        length = end - start + 1
        extra = {
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, max-age=86400",
        }
        if status == HTTPStatus.PARTIAL_CONTENT:
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        self._headers(status, length, "application/octet-stream", extra)
        if self.command == "HEAD":
            return
        with target.open("rb") as f:
            f.seek(start)
            remaining = length
            while remaining:
                chunk = f.read(min(1 << 20, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def do_HEAD(self) -> None:
        self._dispatch()

    def do_GET(self) -> None:
        self._dispatch()

    def _dispatch(self) -> None:
        try:
            route = self._route()
        except Exception:
            self._send_error(HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        if route is None:
            self._send_error(HTTPStatus.NOT_FOUND)
            return
        action, rel = route
        if action == "manifest.json" and not rel:
            self._send_json(HTTPStatus.OK, manifest())
            return
        if action == "files" and rel:
            self._send_file(posixpath.normpath(rel))
            return
        self._send_error(HTTPStatus.NOT_FOUND)


def main() -> None:
    if not ROOT.is_dir():
        raise SystemExit(f"weights directory missing: {ROOT}")
    token()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    print(f"serving {ROOT} on http://{HOST}:{PORT}/{PREFIX}/<token>/", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
