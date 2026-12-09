from __future__ import annotations

import json
import sys
import threading
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gpu_client
import gpu_daemon
import gpu_manager
import gpu_pool


@pytest.fixture()
def daemon_env(tmp_path, monkeypatch):
    db = tmp_path / "gpu-daemon.sqlite3"
    monkeypatch.setenv("HI3D_VAST_STATE_PATH", str(db))
    monkeypatch.delenv("HI3D_VAST_LEGACY_STATE_PATH", raising=False)
    monkeypatch.setenv("HI3D_VAST_IMAGE", "ghcr.io/test/modefy-hi3d:sm120")
    manager = gpu_manager.GpuManager(db)
    pool = gpu_pool.GpuPool(manager=manager, client_factory=lambda: None)
    server = gpu_daemon.make_server(pool, "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HI3D_GPU_DAEMON_URL", f"http://127.0.0.1:{server.server_address[1]}")
    try:
        yield pool, manager, server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def _seed(manager):
    import time

    now = time.time()
    with manager.connection(write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO gpu_instances(instance_id, gpu, status, public_url, dph, created_at, last_seen) "
            "VALUES('i-1', '5090d', 'running', 'http://fake/i-1', 0.54, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT OR REPLACE INTO gpu_assignments(job_id, instance_id, gpu, status, requested_at, heartbeat) "
            "VALUES('job-wait', NULL, 'gb10', 'waiting', ?, ?)",
            (now, now),
        )


def test_actions_are_newest_first_and_status_includes_queue_and_instances(daemon_env):
    _, manager, port = daemon_env
    _seed(manager)
    gpu_manager.record_action("rent", via="pool", instance_id="i-1", detail="offer=77")
    gpu_manager.record_action("start", via="pool", instance_id="i-1")

    status = gpu_client.status()
    assert [row["job_id"] for row in status["queue"]] == ["job-wait"]
    assert status["queue"][0]["gpu"] == "gb10"
    assert status["instances"][0]["instance_id"] == "i-1"
    assert status["instances"][0]["api_token"] is None

    rows = gpu_client.actions(5)
    assert [row["action"] for row in rows[:2]] == ["start", "rent"]
    assert rows[0]["instance_id"] == "i-1"
    assert rows[0]["via"] == "pool"
    assert rows[1]["detail"] == "offer=77"

    with urllib.request.urlopen(f"http://127.0.0.1:{port}/actions?limit=1") as response:
        assert json.loads(response.read()) == rows[:1]
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/status") as response:
        body = json.loads(response.read())
    assert "queue" in body and "instances" in body


def test_actions_are_empty_when_the_state_db_is_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("HI3D_VAST_STATE_PATH", str(tmp_path / "absent" / "db" / "state.sqlite3"))

    assert gpu_manager.list_actions(5) == []


def test_client_actions_tolerates_a_missing_endpoint(monkeypatch):
    def missing(*args, **kwargs):
        raise gpu_client.GpuManagerError("GPU manager GET /actions failed (404): not found")

    monkeypatch.setattr(gpu_client, "_request", missing)
    assert gpu_client.actions(5) == []

    monkeypatch.setattr(gpu_client, "_request", lambda *args, **kwargs: {"actions": []})
    assert gpu_client.actions(5) == []
