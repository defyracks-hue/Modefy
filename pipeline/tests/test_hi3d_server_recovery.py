from __future__ import annotations

import importlib
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "docker-hi3d"))


def _load_server(monkeypatch, data_dir):
    monkeypatch.setenv("HI3D_DATA_DIR", str(data_dir))
    # The module loads job records at import time, so a stale import would hide
    # the fixture's data dir.
    sys.modules.pop("server", None)
    return importlib.import_module("server")


def _write_job(data_dir, job_id, record, glb: bytes | None = None):
    job_dir = data_dir / job_id
    job_dir.mkdir(parents=True)
    if glb is not None:
        (job_dir / "refined.glb").write_bytes(glb)
    payload = {"id": job_id, **record}
    (job_dir / "job.json").write_text(json.dumps(payload), encoding="utf-8")
    return job_dir


def test_a_running_job_comes_back_interrupted_with_its_output(tmp_path, monkeypatch):
    _write_job(
        tmp_path,
        "mxabc123",
        {"status": "running", "progress": 77, "glb": "refined.glb", "resolution": 1536, "created_at": 1.0},
        glb=b"GLBDATA",
    )

    server = _load_server(monkeypatch, tmp_path)
    job = server._get_job("mxabc123")

    assert job is not None
    assert job.status == "interrupted"
    assert "restarted" in (job.error or "")
    assert job.glb_path is not None and job.glb_path.exists()
    assert job.progress == 77
    assert job.resolution == 1536


def test_a_finished_job_is_still_done_after_a_restart(tmp_path, monkeypatch):
    _write_job(tmp_path, "mxdone", {"status": "done", "progress": 100, "glb": "refined.glb"}, glb=b"GLB")

    server = _load_server(monkeypatch, tmp_path)

    job = server._get_job("mxdone")
    assert job.status == "done"
    assert job.glb_path is not None and job.glb_path.read_bytes() == b"GLB"


def test_a_job_without_a_record_does_not_break_the_load(tmp_path, monkeypatch):
    (tmp_path / "nojobs").mkdir()
    (tmp_path / "broken").mkdir()
    (tmp_path / "broken" / "job.json").write_text("{not json", encoding="utf-8")
    _write_job(tmp_path, "mxok", {"status": "done"})

    server = _load_server(monkeypatch, tmp_path)

    assert [job.id for job in server._all_jobs()] == ["mxok"]


def test_persisting_a_job_writes_its_record_beside_the_artifacts(tmp_path, monkeypatch):
    server = _load_server(monkeypatch, tmp_path)

    job = server.Job(id="mxpersist", status="queued")
    with server._jobs_lock:
        server._jobs["mxpersist"] = job
    server._set_job("mxpersist", status="running", progress=12)

    record = json.loads((tmp_path / "mxpersist" / "job.json").read_text(encoding="utf-8"))
    assert record["id"] == "mxpersist"
    assert record["status"] == "running"
    assert record["progress"] == 12
