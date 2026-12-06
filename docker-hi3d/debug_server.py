#!/usr/bin/env python3
"""Small debug/progress dashboard for Hi3D.

Reads live status from the local Hi3D API and falls back to the jobs directory.
Stdlib-only so it can run inside the existing hi3d image/venv.
"""
from __future__ import annotations

import html
import json
import os
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HI3D_API = os.environ.get("HI3D_API_URL", "http://127.0.0.1:17070").rstrip("/")
HI3D_DATA_DIR = Path(os.environ.get("HI3D_DATA_DIR", "/workspace/hi3d-jobs"))
HOST = os.environ.get("HI3D_DEBUG_HOST", "127.0.0.1")
PORT = int(os.environ.get("HI3D_DEBUG_PORT", "17071"))


def _get_json(url: str, timeout: float = 5.0):
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def fetch_health() -> dict:
    try:
        data = _get_json(f"{HI3D_API}/health")
        return {"ok": True, "data": data}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def fetch_jobs() -> list[dict]:
    jobs: list[dict] = []
    seen: set[str] = set()

    # Preferred: Hi3D API may expose a jobs index.
    for path in ("/jobs", "/jobs?limit=100"):
        try:
            data = _get_json(f"{HI3D_API}{path}")
            if isinstance(data, dict) and isinstance(data.get("jobs"), list):
                items = data["jobs"]
            elif isinstance(data, list):
                items = data
            else:
                items = []
            for item in items:
                if isinstance(item, dict) and item.get("id"):
                    jid = str(item["id"])
                    seen.add(jid)
                    jobs.append(normalize_job(item))
            if jobs:
                break
        except Exception:
            pass

    # Fallback: scan job directories.
    if HI3D_DATA_DIR.exists():
        for p in sorted(HI3D_DATA_DIR.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if not p.is_dir():
                continue
            jid = p.name
            if jid in seen:
                continue
            job = load_job_from_dir(p)
            if job:
                jobs.append(job)

    # Enrich with live status from API when possible.
    enriched = []
    for job in jobs:
        jid = job.get("id")
        if jid:
            try:
                live = _get_json(f"{HI3D_API}/jobs/{jid}")
                if isinstance(live, dict):
                    merged = dict(job)
                    merged.update({k: v for k, v in live.items() if v is not None})
                    job = normalize_job(merged)
            except Exception:
                pass
        enriched.append(job)

    enriched.sort(key=lambda j: float(j.get("_mtime") or 0), reverse=True)
    return enriched


def load_job_from_dir(p: Path) -> dict | None:
    job: dict = {"id": p.name, "_mtime": p.stat().st_mtime}
    meta = p / "job.json"
    if meta.exists():
        try:
            data = json.loads(meta.read_text(encoding="utf-8", errors="replace"))
            if isinstance(data, dict):
                job.update(data)
        except Exception as e:
            job["meta_error"] = str(e)
    for name, key in [("output.glb", "has_glb"), ("coarse.glb", "has_coarse"), ("input.png", "has_input")]:
        job[key] = (p / name).exists()
    # Heuristic status if missing.
    if not job.get("status"):
        if job.get("has_glb"):
            job["status"] = "done"
        elif job.get("error"):
            job["status"] = "failed"
        else:
            job["status"] = "unknown"
    return normalize_job(job)


def normalize_job(job: dict) -> dict:
    out = dict(job)
    out["id"] = str(out.get("id") or out.get("job_id") or "")
    status = str(out.get("status") or "unknown").lower()
    out["status"] = status
    # Normalize progress to 0-100 number when present.
    prog = out.get("progress")
    if isinstance(prog, str) and prog.endswith("%"):
        prog = prog[:-1]
    try:
        out["progress_num"] = max(0.0, min(100.0, float(prog))) if prog is not None else None
    except Exception:
        out["progress_num"] = None
    # Common timestamps/sizes.
    for k in ("created_at", "updated_at", "started_at", "finished_at"):
        if out.get(k) is None:
            out[k] = None
    return out


def render_html() -> str:
    health = fetch_health()
    jobs = fetch_jobs()
    now = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())

    def esc(v):
        return html.escape("" if v is None else str(v))

    rows = []
    for j in jobs[:100]:
        jid = esc(j.get("id"))
        status = esc(j.get("status"))
        prog = j.get("progress_num")
        prog_text = f"{prog:.0f}%" if prog is not None else "-"
        prog_width = f"{prog:.1f}" if prog is not None else "0"
        err = esc(j.get("error") or "")
        stage = esc(j.get("stage") or "")
        step = j.get("step")
        step_total = j.get("step_total") or j.get("num_inference_steps")
        step_text = ""
        if step is not None and step_total is not None:
            step_text = f"step {esc(step)}/{esc(step_total)}"
        elif step is not None:
            step_text = f"step {esc(step)}"
        detail = " ".join(x for x in [stage, step_text] if x)
        glb = f'<a href="{HI3D_API}/jobs/{jid}/output">glb</a>' if status == "done" and jid else ""
        api = f'<a href="/api/jobs/{jid}">json</a>' if jid else ""
        rows.append(
            f"<tr>"
            f"<td class='mono'>{jid}</td>"
            f"<td><span class='pill {status}'>{status}</span></td>"
            f"<td><div class='bar'><div class='fill {status}' style='width:{prog_width}%'></div></div>"
            f"<div class='muted'>{prog_text} {esc(detail)}</div></td>"
            f"<td class='err'>{err}</td>"
            f"<td>{api} {glb}</td>"
            f"</tr>"
        )

    if not rows:
        rows.append("<tr><td colspan='5' class='muted'>No jobs found yet.</td></tr>")

    health_badge = "<span class='pill done'>ok</span>" if health.get("ok") else "<span class='pill failed'>unreachable</span>"
    health_detail = esc(json.dumps(health.get("data"), ensure_ascii=False)) if health.get("ok") else esc(health.get("error"))

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="5">
  <title>Hi3D Debug</title>
  <style>
    :root {{ color-scheme: dark; --bg:#111418; --panel:#171c22; --line:#2a323d; --text:#e7edf3; --muted:#98a6b3; --ok:#2ea043; --run:#2f81f7; --bad:#f85149; --warn:#d29922; }}
    body {{ margin:0; font:14px/1.4 ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--text); }}
    .wrap {{ max-width:1200px; margin:0 auto; padding:20px; }}
    h1 {{ margin:0 0 6px 0; font-size:22px; }}
    .muted {{ color:var(--muted); }}
    .panel {{ background:var(--panel); border:1px solid var(--line); border-radius:10px; padding:14px; margin:14px 0; }}
    table {{ width:100%; border-collapse:collapse; }}
    th, td {{ padding:10px 8px; border-bottom:1px solid var(--line); vertical-align:top; text-align:left; }}
    th {{ color:var(--muted); font-weight:600; }}
    .mono {{ font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12px; }}
    .pill {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:12px; border:1px solid var(--line); }}
    .pill.done {{ background:rgba(46,160,67,.15); color:#7ee787; border-color:rgba(46,160,67,.4); }}
    .pill.running {{ background:rgba(47,129,247,.15); color:#79c0ff; border-color:rgba(47,129,247,.4); }}
    .pill.queued {{ background:rgba(210,153,34,.15); color:#e3b341; border-color:rgba(210,153,34,.4); }}
    .pill.failed {{ background:rgba(248,81,73,.15); color:#ff7b72; border-color:rgba(248,81,73,.4); }}
    .pill.unknown {{ background:rgba(152,166,179,.12); color:#c9d1d9; }}
    .bar {{ width:220px; max-width:100%; height:10px; background:#0d1117; border:1px solid var(--line); border-radius:999px; overflow:hidden; }}
    .fill {{ height:100%; background:var(--warn); }}
    .fill.done {{ background:var(--ok); }}
    .fill.running {{ background:var(--run); }}
    .fill.failed {{ background:var(--bad); }}
    .err {{ color:#ffb4ae; white-space:pre-wrap; }}
    a {{ color:#79c0ff; }}
    code {{ color:#c9d1d9; }}
  </style>
</head>
<body>
  <div class="wrap">
    <h1>Hi3D Debug / Progress</h1>
    <div class="muted">Auto-refreshes every 5s. Updated {esc(now)}.</div>

    <div class="panel">
      <div><strong>Hi3D API</strong>: {health_badge} <code>{esc(HI3D_API)}</code></div>
      <div class="muted" style="margin-top:6px">{health_detail}</div>
      <div class="muted" style="margin-top:6px">Jobs dir: <code>{esc(str(HI3D_DATA_DIR))}</code></div>
    </div>

    <div class="panel">
      <table>
        <thead><tr><th>Job</th><th>Status</th><th>Progress</th><th>Error</th><th>Links</th></tr></thead>
        <tbody>
          {''.join(rows)}
        </tbody>
      </table>
    </div>

    <div class="muted">Endpoints: <a href="/api/health">/api/health</a> · <a href="/api/jobs">/api/jobs</a> · <code>/api/jobs/&lt;id&gt;</code></div>
  </div>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, status: int, body: bytes, content_type: str):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        try:
            if path == "/":
                body = render_html().encode("utf-8")
                return self._send(200, body, "text/html; charset=utf-8")
            if path == "/api/health":
                payload = {"hi3d_api": HI3D_API, "health": fetch_health(), "ts": int(time.time())}
                return self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
            if path == "/api/jobs":
                payload = {"jobs": fetch_jobs(), "ts": int(time.time())}
                return self._send(200, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
            if path.startswith("/api/jobs/"):
                jid = path.split("/", 3)[3]
                # Prefer live API.
                try:
                    data = _get_json(f"{HI3D_API}/jobs/{jid}")
                    return self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                except Exception:
                    p = HI3D_DATA_DIR / jid
                    if p.is_dir():
                        data = load_job_from_dir(p)
                        return self._send(200, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")
                return self._send(404, b'{"error":"not found"}', "application/json; charset=utf-8")
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        except Exception as e:
            msg = json.dumps({"error": str(e)}).encode("utf-8")
            return self._send(500, msg, "application/json; charset=utf-8")

    def log_message(self, fmt, *args):
        # Keep logs concise; supervisor captures stdout.
        print("[hi3d-debug]", self.address_string(), fmt % args)


def main():
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"[hi3d-debug] listening on http://{HOST}:{PORT} api={HI3D_API} jobs={HI3D_DATA_DIR}")
    server.serve_forever()


if __name__ == "__main__":
    main()
