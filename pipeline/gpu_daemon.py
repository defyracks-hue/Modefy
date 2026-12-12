"""Local HTTP API for the multi-instance GPU pool.

server.ts and run_job talk to this daemon instead of calling Vast directly, so
one process owns every rental decision. It binds to localhost only.
"""

from __future__ import annotations

import argparse
import json
import os
import socket as _socket
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import vast_hi3d as vast
from gpu_pool import GpuPool


def _sd_notify(msg: str) -> None:
    """Send a notification to systemd if NOTIFY_SOCKET is set."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with _socket.socket(_socket.AF_UNIX, _socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except Exception:
        pass  # watchdog notification is best-effort


class _PoolHTTPServer(ThreadingHTTPServer):
    daemon_threads = True


class Handler(BaseHTTPRequestHandler):
    pool: GpuPool
    server_version = "ModefyGPU/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        print(f"[gpu-daemon] {self.address_string()} {fmt % args}", flush=True)

    def _send(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("a JSON object is required")
        return data

    def _run(self, fn) -> None:
        try:
            self._send(HTTPStatus.OK, fn())
        except TimeoutError as exc:
            self._send(HTTPStatus.GATEWAY_TIMEOUT, {"error": str(exc)})
        except (KeyError, ValueError) as exc:
            self._send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except Exception as exc:
            self._send(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

    def do_GET(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/health":
            self._send(HTTPStatus.OK, {"ok": True})
        elif path == "/status":
            self._run(self.pool.status)
        elif path == "/settings":
            self._run(lambda: self.pool.settings().as_dict())
        elif path == "/gpu-options":
            self._run(vast.gpu_option_estimates)
        elif path == "/actions":
            q = parse_qs(urlsplit(self.path).query)
            try:
                limit = int((q.get("limit") or ["50"])[0])
            except (TypeError, ValueError):
                limit = 50
            limit = max(1, min(500, limit))
            self._run(lambda: self.pool.actions(limit))
        else:
            self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_PUT(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/settings":
            self._run(lambda: self.pool.update_settings(self._body()).as_dict())
        else:
            self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        path = urlsplit(self.path).path.rstrip("/") or "/"
        if path == "/acquire":
            def acquire() -> dict[str, Any]:
                body = self._body()
                return self.pool.acquire(
                    str(body["jobId"]),
                    str(body.get("gpu") or "gb10"),
                    int(body.get("pid") or 0),
                    str(body.get("boot") or ""),
                    float(body["timeoutS"]) if body.get("timeoutS") else None,
                )

            self._run(acquire)
        elif path == "/release":
            self._run(lambda: (self.pool.release(str(self._body()["jobId"])), {"ok": True})[1])
        elif path == "/heartbeat":
            self._run(lambda: (self.pool.heartbeat(str(self._body()["jobId"])), {"ok": True})[1])
        elif path == "/sweep":
            self._run(lambda: self.pool.tick(reconcile=True))
        elif path.startswith("/pool/"):
            self._run(lambda: self.pool.pool_action(path[len("/pool/"):]))
        elif path.startswith("/instances/"):
            parts = path.strip("/").split("/")
            if len(parts) != 3:
                self._send(HTTPStatus.BAD_REQUEST, {"error": "use /instances/{id}/{action}"})
            else:
                self._run(lambda: self.pool.instance_action(parts[1], parts[2]))
        else:
            self._send(HTTPStatus.NOT_FOUND, {"error": "not found"})


def make_server(pool: GpuPool, host: str = "127.0.0.1", port: int = 7691) -> _PoolHTTPServer:
    class BoundHandler(Handler):
        pass

    BoundHandler.pool = pool
    return _PoolHTTPServer((host, int(port)), BoundHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Modefy GPU pool daemon")
    parser.add_argument("--host", default=os.environ.get("HI3D_GPU_DAEMON_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("HI3D_GPU_DAEMON_PORT", "7691")))
    args = parser.parse_args(argv)

    pool = GpuPool()
    server = make_server(pool, args.host, args.port)
    stop = threading.Event()
    threading.Thread(target=pool.serve_forever, args=(stop,), daemon=True, name="gpu-scheduler").start()
    print(f"[gpu-daemon] listening on http://{args.host}:{args.port}", flush=True)

    # Notify systemd we're ready and start watchdog pings
    _sd_notify("READY=1")

    def _watchdog():
        while not stop.is_set():
            _sd_notify("WATCHDOG=1")
            stop.wait(10)
    threading.Thread(target=_watchdog, daemon=True, name="sd-watchdog").start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
