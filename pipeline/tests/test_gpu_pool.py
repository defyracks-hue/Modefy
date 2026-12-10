from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import gpu_manager
import gpu_pool
import vast_hi3d
from gpu_pool import GpuSettings


class FakeVast:
    def __init__(self) -> None:
        self.instances: list[dict] = []
        self.created: list[dict] = []
        self.destroyed: list = []
        self.state_changes: list[tuple] = []
        self.template_updates: list[dict] = []
        self.recycled: list = []
        self.offers = [
            {"id": 55, "gpu_name": "GB10", "dph_total": 0.31, "inet_down": 5000},
            {"id": 77, "gpu_name": "RTX 5090", "dph_total": 0.54, "inet_down": 5000},
        ]
        self._next_id = 100

    def search_offers(self, query=None):
        return list(self.offers)

    def create_instance(self, **kwargs):
        self.created.append(kwargs)
        instance_id = self._next_id
        self._next_id += 1
        self.instances.append(
            {
                "id": instance_id,
                "actual_status": "running",
                "public_url": f"http://fake/{instance_id}",
            }
        )
        return {"new_contract": instance_id}

    def show_instances(self):
        return list(self.instances)

    def set_instance_state(self, id=None, new_state="stopped"):
        self.state_changes.append((id, new_state))
        for item in self.instances:
            if str(item.get("id")) == str(id):
                item["actual_status"] = new_state
                item.setdefault("public_url", f"http://fake/{id}")
        return {"success": True}

    def update_instance_template(self, **kwargs):
        self.template_updates.append(kwargs)
        return {"success": True}

    def recycle_instance(self, id=None):
        self.recycled.append(id)
        return {"success": True}

    def destroy_instance(self, id=None):
        self.destroyed.append(id)
        self.instances = [item for item in self.instances if str(item.get("id")) != str(id)]
        return {"success": True}


@pytest.fixture()
def pool_env(tmp_path, monkeypatch):
    db = tmp_path / "gpu-pool.sqlite3"
    monkeypatch.setenv("HI3D_VAST_STATE_PATH", str(db))
    monkeypatch.delenv("HI3D_VAST_LEGACY_STATE_PATH", raising=False)
    monkeypatch.setenv("MODEFY_DATA", str(tmp_path))
    monkeypatch.setenv("HI3D_VAST_IMAGE", "ghcr.io/test/modefy-hi3d:sm120")
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url: True)

    manager = gpu_manager.GpuManager(db)
    fake = FakeVast()
    pool = gpu_pool.GpuPool(manager=manager, client_factory=lambda: fake)
    return pool, fake, manager


def _seed_instance(manager, instance_id, gpu, status, dph=0.0, url=None, stopped_at=None):
    now = time.time()
    with manager.connection(write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO gpu_instances(instance_id, gpu, status, public_url, dph, created_at, "
            "last_seen, last_used_at, stopped_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (instance_id, gpu, status, url, dph, now, now, now, stopped_at),
        )


def _seed_assignment(manager, job_id, instance_id, gpu, status="active", requested_at=None):
    now = time.time()
    with manager.connection(write=True) as conn:
        conn.execute(
            "INSERT OR REPLACE INTO gpu_assignments(job_id, instance_id, gpu, status, requested_at, "
            "assigned_at, heartbeat) VALUES(?, ?, ?, ?, ?, ?, ?)",
            (job_id, instance_id, gpu, status, requested_at or now, now, now),
        )


def test_settings_defaults_and_range_validation(pool_env):
    pool, _, _ = pool_env

    fresh = pool.settings()
    assert fresh.max_per_card == 1
    assert fresh.max_parallel_jobs == 1

    with pytest.raises(ValueError, match="max_parallel_jobs cannot exceed max_instances"):
        pool.update_settings({"max_instances": 2, "max_parallel_jobs": 3})
    with pytest.raises(ValueError, match="max_parallel_jobs must be between 1 and 8"):
        pool.update_settings({"max_parallel_jobs": 9})
    with pytest.raises(ValueError, match="max_parallel_jobs must be between 1 and 8"):
        pool.update_settings({"max_parallel_jobs": 0})
    with pytest.raises(ValueError, match="max_per_card must be between 1 and 4"):
        pool.update_settings({"max_per_card": 5})
    with pytest.raises(ValueError, match="max_per_card must be between 1 and 4"):
        pool.update_settings({"max_per_card": 0})

    saved = pool.update_settings({"max_instances": 4, "max_per_card": 2, "max_parallel_jobs": 3})
    assert (saved.max_instances, saved.max_per_card, saved.max_parallel_jobs) == (4, 2, 3)
    assert pool.settings().max_parallel_jobs == 3


def test_a_5090_rent_is_allowed_while_a_gb10_runs(pool_env):
    pool, _, manager = pool_env
    _seed_instance(manager, "gb10-1", "gb10", "running", dph=0.31, url="http://fake/gb10-1")
    settings = GpuSettings(max_instances=2, max_per_card=1, max_hourly_dph=0)
    instances = pool.instances()

    assert pool._can_rent("5090d", settings, instances) is True
    assert pool._can_rent("gb10", settings, instances) is False


def test_a_second_5090_is_refused_by_the_per_card_cap(pool_env):
    pool, _, manager = pool_env
    _seed_instance(manager, "5090-1", "5090d", "running", dph=0.54, url="http://fake/5090-1")
    settings = GpuSettings(max_instances=3, max_per_card=1, max_hourly_dph=0)

    assert pool._can_rent("5090d", settings, pool.instances()) is False


def test_the_total_cap_refuses_a_third_card(pool_env):
    pool, _, manager = pool_env
    _seed_instance(manager, "gb10-1", "gb10", "running", dph=0.31)
    _seed_instance(manager, "5090-1", "5090d", "running", dph=0.54)
    settings = GpuSettings(max_instances=2, max_per_card=2, max_hourly_dph=0)
    instances = pool.instances()

    assert pool._can_rent("gb10", settings, instances) is False
    assert pool._can_rent("5090d", settings, instances) is False


def test_a_stopped_instance_counts_and_a_destroyed_one_does_not(pool_env):
    pool, _, manager = pool_env
    _seed_instance(manager, "gb10-stopped", "gb10", "stopped", dph=0.31, stopped_at=time.time())
    settings = GpuSettings(max_instances=1, max_per_card=1, max_hourly_dph=0)

    assert pool._can_rent("5090d", settings, pool.instances()) is False
    assert pool._can_rent("gb10", settings, pool.instances()) is False

    _seed_instance(manager, "gb10-stopped", "gb10", "destroyed", dph=0.31)
    assert pool._can_rent("gb10", settings, pool.instances()) is True
    assert pool._can_rent("5090d", settings, pool.instances()) is True


def test_queue_lists_waiting_assignments_oldest_first(pool_env):
    pool, _, manager = pool_env
    _seed_assignment(manager, "job-new", None, "gb10", status="waiting", requested_at=200.0)
    _seed_assignment(manager, "job-old", None, "5090d", status="waiting", requested_at=100.0)
    _seed_assignment(manager, "job-running", "5090-1", "5090d", status="active", requested_at=50.0)

    assert pool.queue() == [
        {"job_id": "job-old", "gpu": "5090d", "requested_at": 100.0},
        {"job_id": "job-new", "gpu": "gb10", "requested_at": 200.0},
    ]


def test_a_running_matching_card_is_reused_without_renting(pool_env):
    pool, fake, manager = pool_env
    pool.update_settings({"max_instances": 2, "max_per_card": 1, "max_hourly_dph": 0})
    _seed_instance(manager, "5090-1", "5090d", "running", dph=0.54, url="http://fake/5090-1")

    payload = pool.acquire("job-reuse", "5090d", timeout_s=5)

    assert payload["instanceId"] == "5090-1"
    assert payload["url"] == "http://fake/5090-1"
    assert fake.created == []
    assert fake.destroyed == []


def test_mixed_assignment_rents_only_the_missing_card_and_destroys_nothing(pool_env):
    pool, fake, manager = pool_env
    pool.update_settings({"max_instances": 2, "max_per_card": 1, "max_hourly_dph": 0})
    _seed_instance(manager, "gb10-1", "gb10", "running", dph=0.31, url="http://fake/gb10-1")

    payload = pool.acquire("job-5090", "5090d", timeout_s=10)

    assert payload["gpu"] == "5090d"
    assert payload["url"].startswith("http://fake/")
    assert payload["apiToken"]
    assert len(fake.created) == 1
    assert fake.created[0]["image"] == vast_hi3d.vast_image("5090d")
    assert fake.destroyed == []
    assert fake.state_changes == []
    remaining = {inst.instance_id: inst for inst in pool.instances()}
    assert remaining["gb10-1"].status == "running"
    assert any(inst.gpu == "5090d" for inst in remaining.values())


def test_a_second_5090_waits_instead_of_renting(pool_env):
    pool, fake, manager = pool_env
    pool.update_settings({"max_instances": 3, "max_per_card": 1, "max_hourly_dph": 0})
    _seed_instance(manager, "5090-1", "5090d", "running", dph=0.54, url="http://fake/5090-1")
    _seed_assignment(manager, "job-other", "5090-1", "5090d")

    with pytest.raises(TimeoutError, match="No GPU became available"):
        pool.acquire("job-second", "5090d", timeout_s=0.3)

    assert fake.created == []
    assert fake.destroyed == []
    assert pool.assignment("job-second").status == "waiting"
    assert [item["job_id"] for item in pool.queue()] == ["job-second"]


def test_at_the_total_cap_the_waiter_stays_waiting_and_nothing_is_rented(pool_env):
    pool, fake, manager = pool_env
    pool.update_settings({"max_instances": 2, "max_per_card": 1, "max_hourly_dph": 0})
    _seed_instance(manager, "gb10-1", "gb10", "running", dph=0.31, url="http://fake/gb10-1")
    _seed_instance(manager, "5090-1", "5090d", "running", dph=0.54, url="http://fake/5090-1")
    _seed_assignment(manager, "job-other", "5090-1", "5090d")

    with pytest.raises(TimeoutError, match="No GPU became available"):
        pool.acquire("job-wait", "5090d", timeout_s=0.3)

    assert fake.created == []
    assert fake.destroyed == []
    assert pool.assignment("job-wait").status == "waiting"
    assert pool.queue() == [
        {"job_id": "job-wait", "gpu": "5090d", "requested_at": pool.assignment("job-wait").requested_at}
    ]


def test_a_pool_rent_records_a_managed_action(pool_env):
    pool, _, _ = pool_env
    pool.update_settings({"max_instances": 2, "max_per_card": 1, "max_hourly_dph": 0})

    payload = pool.acquire("job-rent-action", "5090d", timeout_s=10)

    rent = next(row for row in gpu_manager.list_actions(20) if row["action"] == "rent")
    assert rent["instance_id"] == str(payload["instanceId"])
    assert rent["via"] == "pool"
    assert rent["managed"] == 1
    assert "offer=77" in rent["detail"]


def test_pool_start_and_stop_record_actions_newest_first(pool_env):
    pool, fake, manager = pool_env
    fake.instances.append(
        {"id": "gb10-stopped", "actual_status": "stopped", "public_url": "http://fake/gb10-stopped"}
    )
    _seed_instance(manager, "gb10-stopped", "gb10", "stopped", dph=0.31, stopped_at=time.time())

    pool._start_worker("gb10-stopped")
    pool._stop_worker("gb10-stopped")

    rows = gpu_manager.list_actions(20)
    start = next(row for row in rows if row["action"] == "start")
    stop = next(row for row in rows if row["action"] == "stop")
    assert start["instance_id"] == "gb10-stopped"
    assert start["via"] == "pool"
    assert start["managed"] == 1
    assert stop["instance_id"] == "gb10-stopped"
    assert stop["via"] == "pool"
    assert rows.index(stop) < rows.index(start)
    assert fake.recycled == ["gb10-stopped"]
    template = next(row for row in rows if row["action"] == "template")
    assert template["instance_id"] == "gb10-stopped"
    assert template["managed"] == 1


def test_vast_api_key_falls_back_to_settings(tmp_path, monkeypatch):
    monkeypatch.delenv("VAST_API_KEY", raising=False)
    monkeypatch.setenv("MODEFY_DATA", str(tmp_path))
    (tmp_path / "settings.json").write_text('{"VAST_API_KEY": "settings-key"}', encoding="utf-8")

    assert vast_hi3d.vast_api_key() == "settings-key"


def test_gb10_rent_uses_the_saved_image_when_the_environment_has_none(pool_env, tmp_path, monkeypatch):
    pool, fake, manager = pool_env
    monkeypatch.delenv("HI3D_VAST_IMAGE", raising=False)
    (tmp_path / "settings.json").write_text(
        '{"HI3D_VAST_IMAGE": "ghcr.io/me/modefy-hi3d:arm64"}', encoding="utf-8"
    )
    pool.update_settings({"max_instances": 1, "max_per_card": 1, "max_hourly_dph": 0})

    payload = pool.acquire("job-gb10", "gb10", timeout_s=10)

    assert payload["gpu"] == "gb10"
    assert fake.created[0]["image"] == "ghcr.io/me/modefy-hi3d:arm64"
    assert pool.instance(payload["instanceId"]).image == "ghcr.io/me/modefy-hi3d:arm64"


def test_a_rent_without_an_image_fails_before_searching_offers(pool_env, monkeypatch):
    pool, fake, _ = pool_env
    monkeypatch.delenv("HI3D_VAST_IMAGE", raising=False)
    searched: list = []
    fake.search_offers = lambda query=None: searched.append(query) or []

    pool._rent_worker("gb10")

    assert searched == []
    assert fake.created == []
    rent = next(row for row in gpu_manager.list_actions(20) if row["action"] == "rent")
    assert rent["status"] == "error"
    assert "No image configured for GB10" in (rent["detail"] or "")


def test_start_worker_failure_marks_instance_error(pool_env):
    pool, fake, manager = pool_env
    _seed_instance(manager, "gb10-broken", "gb10", "stopped", dph=0.31, stopped_at=time.time())

    def broken_client():
        raise RuntimeError("VAST_API_KEY is not set")

    pool._client_factory = broken_client
    pool._start_worker("gb10-broken")

    inst = pool.instance("gb10-broken")
    assert inst is not None
    assert inst.status == "error"
    assert "VAST_API_KEY is not set" in (inst.last_error or "")
