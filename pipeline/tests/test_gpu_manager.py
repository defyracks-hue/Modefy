import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gpu_manager


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HI3D_VAST_STATE_PATH", str(tmp_path / "vast.sqlite3"))
    monkeypatch.delenv("HI3D_VAST_LEGACY_STATE_PATH", raising=False)
    yield


def test_state_and_leases_round_trip_through_sqlite(tmp_path):
    state = gpu_manager.VastState(
        instance_id=7,
        public_url="http://gpu",
        in_use=True,
        api_token="secret",
        leases={"job1": {"pid": 123, "boot": "boot", "at": 1.0, "beat": 2.0}},
    )
    gpu_manager.save_state(state)

    reopened = gpu_manager.GpuManager(tmp_path / "vast.sqlite3").load()

    assert reopened.instance_id == 7
    assert reopened.public_url == "http://gpu"
    assert reopened.api_token == "secret"
    assert reopened.leases["job1"]["beat"] == 2.0
    with sqlite3.connect(tmp_path / "vast.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM leases").fetchone()[0] == 1
        assert conn.execute("SELECT value FROM state WHERE key='instance_id'").fetchone()[0] == "7"


def test_legacy_json_state_is_imported_once(tmp_path, monkeypatch):
    legacy = tmp_path / "hi3d-vast.json"
    monkeypatch.setenv("HI3D_VAST_LEGACY_STATE_PATH", str(legacy))
    legacy.write_text(
        json.dumps(
            {
                "instance_id": 42,
                "public_url": "http://old",
                "leases": {"job": {"pid": 9, "boot": "b", "at": 1.0, "beat": 1.0}},
            }
        )
    )
    manager = gpu_manager.GpuManager(tmp_path / "state.sqlite3")

    first = manager.load()

    assert first.instance_id == 42
    assert first.leases["job"]["pid"] == 9
    manager.clear()
    assert manager.load().instance_id is None
    assert legacy.exists()


def test_orchestration_lock_serializes_threads(tmp_path):
    path = tmp_path / "lock.sqlite3"
    order = []

    def worker(name):
        with gpu_manager.orchestration_lock(path) as acquired:
            assert acquired
            order.append(name + "-in")
            time.sleep(0.05)
            order.append(name + "-out")

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert order in (
        ["a-in", "a-out", "b-in", "b-out"],
        ["b-in", "b-out", "a-in", "a-out"],
    )


def test_the_lock_is_reentrant_and_fully_released(tmp_path):
    path = tmp_path / "lock.sqlite3"
    with gpu_manager.orchestration_lock(path):
        with gpu_manager.orchestration_lock(path) as acquired:
            assert acquired
    entry = gpu_manager._flock_entries[str(path.resolve())]
    assert entry["depth"] == 0
    assert entry["handle"] is None


def test_a_non_blocking_lock_reports_busy(tmp_path):
    path = tmp_path / "lock.sqlite3"
    held = threading.Event()
    release = threading.Event()

    def holder():
        with gpu_manager.orchestration_lock(path):
            held.set()
            release.wait(5)

    thread = threading.Thread(target=holder)
    thread.start()
    assert held.wait(5)
    try:
        with gpu_manager.orchestration_lock(path, blocking=False) as acquired:
            assert acquired is False
    finally:
        release.set()
        thread.join()


def test_the_default_state_path_is_sqlite(monkeypatch):
    monkeypatch.delenv("HI3D_VAST_STATE_PATH", raising=False)
    assert str(gpu_manager.storage_path()).endswith(".sqlite3")


def test_gpu_actions_round_trip_newest_first():
    gpu_manager.record_action("rent", instance_id="1", detail="offer=55")
    gpu_manager.record_action("start", instance_id="1")
    gpu_manager.record_action("job-submit", via="job", instance_id="job1", managed=False)

    rows = gpu_manager.list_actions(10)

    assert [row["action"] for row in rows] == ["job-submit", "start", "rent"]
    assert rows[0]["managed"] == 0
    assert rows[0]["via"] == "job"
    assert rows[2]["instance_id"] == "1"
