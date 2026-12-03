from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import vast_hi3d


class FakeVast:
    def __init__(self):
        self.instances = []
        self.created = []
        self.destroyed = []
        self._next_id = 100

    def search_offers(self, query=None):
        return [{"id": 55, "gpu_name": "A100"}]

    def create_instance(self, **kwargs):
        self.created.append(kwargs)
        iid = self._next_id
        self._next_id += 1
        self.instances.append({
            "id": iid,
            "actual_status": "running",
            "public_ipaddr": "203.0.113.10",
            "ports": {"8080/tcp": [{"HostPort": "18080"}]},
        })
        return {"new_contract": iid}

    def show_instances(self):
        return list(self.instances)

    def destroy_instance(self, id=None):
        self.destroyed.append(id)
        self.instances = [i for i in self.instances if str(i.get("id")) != str(id)]
        return {"success": True}


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HI3D_VAST_STATE_PATH", str(tmp_path / "vast-state.json"))
    monkeypatch.delenv("HI3D_API_URL", raising=False)
    monkeypatch.delenv("VAST_API_KEY", raising=False)
    monkeypatch.delenv("HI3D_VAST_IMAGE", raising=False)
    monkeypatch.setenv("HI3D_VAST_IDLE_SECONDS", "300")
    yield


def test_static_url_wins(monkeypatch):
    monkeypatch.setenv("HI3D_API_URL", "http://example.test")
    assert vast_hi3d.configured() is True
    assert vast_hi3d.ensure_ready() == "http://example.test"


def test_configured_with_vast_env(monkeypatch):
    assert vast_hi3d.configured() is False
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "repo/hi3d:latest")
    assert vast_hi3d.configured() is True


def test_sweep_no_instance():
    result = vast_hi3d.sweep()
    assert result["action"] == "none"
    assert result["reason"] == "no-instance"


def test_sweep_respects_active_job(monkeypatch):
    now = time.time()
    state = vast_hi3d.VastState(instance_id=1, public_url="http://x", created_at=now - 1000, last_activity=now - 1000, in_use=True)
    vast_hi3d.save_state(state)
    result = vast_hi3d.sweep()
    assert result["action"] == "none"
    assert result["reason"] == "in-use"


def test_sweep_destroys_idle_instance(monkeypatch):
    fake = FakeVast()
    fake.instances.append({"id": 1, "actual_status": "running"})
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "repo/hi3d:latest")
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    now = time.time()
    state = vast_hi3d.VastState(instance_id=1, public_url="http://x", created_at=now - 600, last_activity=now - 600, in_use=False)
    vast_hi3d.save_state(state)
    result = vast_hi3d.sweep()
    assert result["action"] == "destroyed"
    assert fake.destroyed == [1]
    assert vast_hi3d.load_state().instance_id is None


def test_sweep_waits_within_idle_window(monkeypatch):
    now = time.time()
    state = vast_hi3d.VastState(instance_id=1, public_url="http://x", created_at=now - 100, last_activity=now - 100, in_use=False)
    vast_hi3d.save_state(state)
    result = vast_hi3d.sweep()
    assert result["action"] == "none"
    assert result["reason"] == "idle-wait"


def test_mark_active_and_idle():
    vast_hi3d.mark_active()
    state = vast_hi3d.load_state()
    assert state.in_use is True
    t1 = state.last_activity
    time.sleep(0.01)
    vast_hi3d.mark_idle()
    state = vast_hi3d.load_state()
    assert state.in_use is False
    assert state.last_activity >= t1


def test_ensure_ready_creates_instance(monkeypatch):
    fake = FakeVast()
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "repo/hi3d:latest")
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    url = vast_hi3d.ensure_ready()
    assert url == "http://203.0.113.10:18080"
    assert len(fake.created) == 1
    state = vast_hi3d.load_state()
    assert state.in_use is True
    assert state.instance_id == 100


def test_ensure_ready_reuses_reachable_instance(monkeypatch):
    fake = FakeVast()
    fake.instances.append({"id": 7, "actual_status": "running", "public_ipaddr": "203.0.113.9", "ports": {"8080/tcp": [{"HostPort": "18080"}]}})
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "repo/hi3d:latest")
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(instance_id=7, public_url="http://203.0.113.9:18080", created_at=now - 60, last_activity=now - 60, in_use=False))
    url = vast_hi3d.ensure_ready()
    assert url == "http://203.0.113.9:18080"
    assert fake.created == []
    assert vast_hi3d.load_state().in_use is True
