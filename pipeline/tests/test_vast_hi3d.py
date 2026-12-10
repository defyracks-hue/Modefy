from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import vast_hi3d
import gpu_manager


class FakeVast:
    def __init__(self):
        self.instances = []
        self.created = []
        self.destroyed = []
        self.state_changes = []
        self.template_updates = []
        self.recycled = []
        self.searches = []
        self._next_id = 100
        self.offers = [{"id": 55, "gpu_name": "GB10", "dph_total": 0.31}]

    def update_instance_template(self, id=None, image=None, env=None, onstart=None, args=None):
        self.template_updates.append({"id": id, "image": image, "env": env})
        for inst in self.instances:
            if str(inst.get("id")) != str(id):
                continue
            if image:
                inst["image_uuid"] = image
            if env is not None:
                inst["extra_env"] = [[key, value] for key, value in env.items()]
        return {"success": True}

    def recycle_instance(self, id=None):
        self.recycled.append(id)
        return {"success": True}

    def set_instance_state(self, id=None, new_state="stopped"):
        self.state_changes.append((id, new_state))
        for inst in self.instances:
            if str(inst.get("id")) != str(id):
                continue
            if new_state == "stopped":
                inst["actual_status"] = "stopped"
            else:
                inst["actual_status"] = "running"
                # Vast re-assigns ports on every start, so a stale URL is poison.
                inst["ports"] = {"8080/tcp": [{"HostPort": "19090"}]}
                inst.setdefault("public_ipaddr", "203.0.113.10")
        return {"success": True}

    def search_offers(self, query=None):
        self.searches.append(query)
        return list(self.offers)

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
    monkeypatch.delenv("HI3D_VAST_IMAGE_5090D", raising=False)
    monkeypatch.setenv("MODEFY_DATA", str(tmp_path))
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


def test_sweep_no_instance(monkeypatch):
    # Keep the test hermetic: a real VAST_API_KEY (env or settings.json fallback)
    # would make sweep() adopt live instances instead of answering no-instance.
    monkeypatch.setattr(vast_hi3d, "vast_api_key", lambda: "")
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


def test_sweep_stops_an_idle_instance_instead_of_destroying_it(monkeypatch):
    """An idle instance is stopped: GPU billing ends, the disk and image survive."""
    fake = FakeVast()
    fake.instances.append({"id": 1, "actual_status": "running"})
    _enable_vast(monkeypatch, fake)
    now = time.time()
    state = vast_hi3d.VastState(instance_id=1, public_url="http://x", created_at=now - 600, last_activity=now - 600, in_use=False)
    vast_hi3d.save_state(state)

    result = vast_hi3d.sweep()

    assert result["action"] == "stopped"
    assert fake.state_changes == [(1, "stopped")]
    assert fake.destroyed == []
    saved = vast_hi3d.load_state()
    assert saved.instance_id == 1
    assert saved.public_url is None
    assert saved.stopped_at is not None


def test_sweep_never_stops_while_a_job_holds_a_lease(monkeypatch):
    fake = FakeVast()
    fake.instances.append({"id": 1, "actual_status": "running"})
    _enable_vast(monkeypatch, fake)
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(instance_id=1, created_at=now - 600, last_activity=now - 600))
    vast_hi3d.lease_acquire("mxjob1")

    result = vast_hi3d.sweep()

    assert result["action"] == "none"
    assert result["reason"] == "leased"
    assert result["leases"] == ["mxjob1"]
    assert fake.state_changes == []


def test_sweep_never_stops_while_the_queue_is_busy(monkeypatch):
    fake = FakeVast()
    fake.instances.append({"id": 1, "actual_status": "running"})
    _enable_vast(monkeypatch, fake)
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(instance_id=1, last_activity=now - 600))

    result = vast_hi3d.sweep(queue_empty=False)

    assert result["reason"] == "queue"
    assert fake.state_changes == []


def test_sweep_keeps_a_stopped_instance_until_the_ttl(monkeypatch):
    fake = FakeVast()
    fake.instances.append({"id": 1, "actual_status": "stopped"})
    _enable_vast(monkeypatch, fake)
    monkeypatch.setenv("HI3D_VAST_KEEP_STOPPED_S", "3600")
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(instance_id=1, stopped_at=now - 60, last_activity=now - 60))

    result = vast_hi3d.sweep()

    assert result["reason"] == "stopped-keep"
    assert fake.destroyed == []


def test_sweep_destroys_a_stopped_instance_past_the_ttl(monkeypatch):
    fake = FakeVast()
    fake.instances.append({"id": 1, "actual_status": "stopped"})
    _enable_vast(monkeypatch, fake)
    monkeypatch.setenv("HI3D_VAST_KEEP_STOPPED_S", "60")
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(instance_id=1, stopped_at=now - 600, last_activity=now - 600))

    result = vast_hi3d.sweep()

    assert result["action"] == "destroyed"
    assert fake.destroyed == [1]
    assert vast_hi3d.load_state().instance_id is None


def test_sweep_destroys_a_dead_orphan_the_state_file_never_knew(monkeypatch):
    """A dead contract still bills storage; an emptied state file must not hide it."""
    fake = FakeVast()
    fake.instances.append({"id": 64859860, "actual_status": "error", "label": "modefy-hi3d"})
    _enable_vast(monkeypatch, fake)

    result = vast_hi3d.sweep()

    assert fake.destroyed == [64859860]
    assert result["destroyed"] == ["64859860"]


def test_sweep_adopts_an_orphan_instead_of_losing_it(monkeypatch):
    fake = FakeVast()
    fake.instances.append({
        "id": 7,
        "actual_status": "stopped",
        "label": "modefy-hi3d",
        "public_ipaddr": "203.0.113.99",
        "ports": {"8080/tcp": [{"HostPort": "19090"}]},
    })
    _enable_vast(monkeypatch, fake)

    result = vast_hi3d.sweep()

    assert result["reason"] == "stopped-keep"
    assert vast_hi3d.load_state().instance_id == 7
    assert fake.destroyed == []


def test_live_leases_drops_a_lease_whose_process_died():
    state = vast_hi3d.VastState(
        leases={
            "dead": {"pid": 999_999, "boot": vast_hi3d._boot_id(), "at": time.time(), "beat": time.time()},
        }
    )
    assert vast_hi3d.live_leases(state) == {}


def test_live_leases_drops_a_lease_from_an_earlier_boot():
    state = vast_hi3d.VastState(
        leases={"old": {"pid": os.getpid(), "boot": "not-this-boot", "at": time.time(), "beat": time.time()}}
    )
    assert vast_hi3d.live_leases(state) == {}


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
    created = fake.created[0]
    assert created["env"]["-p 8080:8080"] == "1"
    assert created["env"]["-p 2222:2222"] == "1"
    assert created["env"]["PYTORCH_CUDA_ALLOC_CONF"] == "expandable_segments:True"
    assert "HI3D_SEQUENTIAL_CPU_OFFLOAD" not in created["env"]
    assert created["runtype"] == "args"
    assert "docker_create_options" not in created
    # Default onstart is empty: Vast args-runtype execs onstart as an executable token,
    # so shell-script strings break container startup.
    assert created.get("onstart_cmd") == ""
    state = vast_hi3d.load_state()
    assert state.in_use is True
    assert state.instance_id == 100
    # Hard constraint: must rent cheapest GB10 only.
    query = fake.searches[0]
    assert query["gpu_name"] == {"eq": "GB10"}
    assert query["num_gpus"] == {"eq": 1}
    assert query["order"] == [["dph_total", "asc"]]
    assert query["type"] == "on-demand"


def test_vast_env_parses_operator_docker_form():
    env = vast_hi3d._vast_env("-e FOO=bar -p 9000:9000", 8080)
    assert env["FOO"] == "bar"
    assert env["-p 9000:9000"] == "1"
    assert env["-p 8080:8080"] == "1"
    assert env["-p 2222:2222"] == "1"
    assert env["-p 22:22"] == "1"


def test_vast_env_keeps_the_token_next_to_operator_env():
    """The parse loop used to shadow the token, shipping the env's last word."""
    env = vast_hi3d._vast_env("-e FOO=bar -p 9000:9000", 8080, token="s3cret")

    assert env["HI3D_API_TOKEN"] == "s3cret"


def test_vast_env_allows_custom_ssh_port():
    env = vast_hi3d._vast_env("", 8080, ssh_port=2222)
    assert env["-p 2222:2222"] == "1"


def test_parse_offer_query_applies_defaults_aliases_and_multipliers():
    parsed = vast_hi3d._parse_offer_query(
        "gpu_ram>=24 num_gpus=1 rentable=true verified=true dph<2.5",
        {
            "verified": {"eq": True},
            "external": {"eq": False},
            "rentable": {"eq": True},
            "rented": {"eq": False},
        },
    )
    assert parsed == {
        "verified": {"eq": True},
        "external": {"eq": False},
        "rentable": {"eq": True},
        "rented": {"eq": False},
        "gpu_ram": {"gte": 24000.0},
        "num_gpus": {"eq": "1"},
        "dph_total": {"lt": "2.5"},
    }


def test_vast_rest_client_constructs_without_network(monkeypatch):
    monkeypatch.setenv("VAST_API_KEY", "test-key")
    client = vast_hi3d._vast_client()
    assert isinstance(client, vast_hi3d.VastRestClient)
    assert client.base_url.endswith("/api/v0")
    assert callable(client.search_offers)
    assert callable(client.create_instance)
    assert callable(client.show_instances)
    assert callable(client.destroy_instance)


class _FakeHttpResponse:
    def __init__(self, payload):
        self._raw = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return self._raw


def test_vast_rest_client_uses_expected_endpoints_and_payloads(monkeypatch):
    requests_seen = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode("utf-8")) if request.data else {}
        requests_seen.append((request.method, request.full_url, request.headers, body, timeout))
        if request.method == "POST" and "/bundles/" in request.full_url:
            payload = {"offers": [{"id": 55}, {"id": 56}]}
        elif request.method == "PUT" and "/asks/55/" in request.full_url:
            payload = {"success": True, "new_contract": 100}
        elif request.method == "GET" and "/instances?" in request.full_url:
            payload = {
                "instances": [
                    {
                        "id": 100,
                        "actual_status": "running",
                        "extra_env": [["TOKEN", "x"]],
                    }
                ]
            }
        elif request.method == "DELETE" and "/instances/100/" in request.full_url:
            payload = {"success": True}
        else:
            raise AssertionError(f"unexpected request {request.method} {request.full_url}")
        return _FakeHttpResponse(payload)

    monkeypatch.setattr(vast_hi3d.urllib.request, "urlopen", fake_urlopen)
    client = vast_hi3d.VastRestClient(api_key="secret-test-key")

    offers = client.search_offers(query="gpu_ram>=24 num_gpus=1 rentable=true verified=true")
    created = client.create_instance(
        id=55,
        image="repo/hi3d:latest",
        disk=80.0,
        label="modefy-hi3d",
        env={"-p 8080:8080": "1"},
        onstart_cmd="",
        runtype="args",
    )
    instances = client.show_instances()
    destroyed = client.destroy_instance(id=100)

    assert offers == [{"id": 55}, {"id": 56}]
    assert created == {"success": True, "new_contract": 100}
    assert instances == [
        {
            "id": 100,
            "actual_status": "running",
            "extra_env": {"TOKEN": "x"},
        }
    ]
    assert destroyed == {"success": True}

    search_method, search_url, search_headers, search_body, _timeout = requests_seen[0]
    assert search_method == "POST"
    assert search_url.startswith("https://console.vast.ai/api/v0/bundles/?")
    assert search_headers["Authorization"] == "Bearer secret-test-key"
    assert search_body["gpu_ram"] == {"gte": 24000.0}
    assert search_body["num_gpus"] == {"eq": "1"}
    assert search_body["verified"] == {"eq": True}
    assert search_body["external"] == {"eq": False}
    assert search_body["rentable"] == {"eq": True}
    assert search_body["rented"] == {"eq": False}
    assert search_body["type"] == "on-demand"
    assert search_body["allocated_storage"] == 5.0
    assert search_body["order"] == [["score", "desc"]]

    create_method, create_url, _headers, create_body, _timeout = requests_seen[1]
    assert create_method == "PUT"
    assert "/api/v0/asks/55/?" in create_url
    assert create_body["client_id"] == "me"
    assert create_body["image"] == "repo/hi3d:latest"
    assert create_body["disk"] == 80.0
    assert create_body["label"] == "modefy-hi3d"
    assert create_body["env"] == {"-p 8080:8080": "1"}
    assert create_body["onstart"] == ""
    assert create_body["runtype"] == "args"

    list_method, list_url, _headers, _body, _timeout = requests_seen[2]
    assert list_method == "GET"
    assert "/api/v1/instances?" in list_url
    assert "owner=me" in list_url

    destroy_method, destroy_url, _headers, destroy_body, _timeout = requests_seen[3]
    assert destroy_method == "DELETE"
    assert "/api/v0/instances/100/?" in destroy_url
    assert destroy_body == {}


def test_search_offers_picks_cheapest_gb10(monkeypatch):
    fake = FakeVast()
    fake.offers = [
        {"id": 3, "gpu_name": "GB10", "dph_total": 0.40},
        {"id": 2, "gpu_name": "GB10", "dph_total": 0.31},
        {"id": 9, "gpu_name": "A100", "dph_total": 0.10},
        {"id": 1, "gpu_name": "GB10", "dph_total": 0.35},
    ]
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    offer_id = vast_hi3d._search_offer(fake, emit=None)
    assert offer_id == 2
    query = fake.searches[0]
    assert query["gpu_name"] == {"eq": "GB10"}
    assert query["num_gpus"] == {"eq": 1}
    assert query["order"] == [["dph_total", "asc"]]


def test_search_offers_rejects_non_gb10_results(monkeypatch):
    fake = FakeVast()
    fake.offers = [{"id": 9, "gpu_name": "A100", "dph_total": 0.10}]
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    with pytest.raises(RuntimeError, match="No Vast.ai GB10 offers matched"):
        vast_hi3d._search_offer(fake, emit=None)


def test_search_offers_keeps_extra_query_constraints_but_forces_gb10(monkeypatch):
    fake = FakeVast()
    fake.offers = [{"id": 7, "gpu_name": "GB10", "dph_total": 0.29}]
    monkeypatch.setenv("HI3D_VAST_GPU_QUERY", "geolocation in [US,CA] gpu_name=RTX_4090 num_gpus=4")
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    offer_id = vast_hi3d._search_offer(fake, emit=None)
    assert offer_id == 7
    query = fake.searches[0]
    assert query["gpu_name"] == {"eq": "GB10"}
    assert query["num_gpus"] == {"eq": 1}
    assert query["order"] == [["dph_total", "asc"]]
    assert query["geolocation"] == {"in": ["US", "CA"]}


def test_search_offers_allows_explicit_order_override_in_payload(monkeypatch):
    requests_seen = []

    def fake_urlopen(request, timeout=None):
        body = json.loads(request.data.decode("utf-8")) if request.data else {}
        requests_seen.append((request.method, request.full_url, body))
        return _FakeHttpResponse({"offers": []})

    monkeypatch.setattr(vast_hi3d.urllib.request, "urlopen", fake_urlopen)
    client = vast_hi3d.VastRestClient(api_key="secret-test-key")
    client.search_offers({"gpu_name": {"eq": "GB10"}, "order": [["dph_total", "asc"]]})
    _method, _url, body = requests_seen[0]
    assert body["order"] == [["dph_total", "asc"]]
    assert body["gpu_name"] == {"eq": "GB10"}


def test_search_offers_prefers_a_bandwidth_fast_host(monkeypatch):
    fake = FakeVast()
    fake.offers = [
        {"id": 1, "gpu_name": "GB10", "dph_total": 0.30, "inet_down": 480},
        {"id": 2, "gpu_name": "GB10", "dph_total": 0.34, "inet_down": 8200},
        {"id": 3, "gpu_name": "GB10", "dph_total": 0.32, "inet_down": 520},
    ]
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    assert vast_hi3d._search_offer(fake, emit=None) == 2


def test_search_offers_falls_back_when_every_host_is_slow(monkeypatch):
    fake = FakeVast()
    fake.offers = [
        {"id": 1, "gpu_name": "GB10", "dph_total": 0.30, "inet_down": 400},
        {"id": 3, "gpu_name": "GB10", "dph_total": 0.32, "inet_down": 450},
    ]
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    assert vast_hi3d._search_offer(fake, emit=None) == 1


def test_bandwidth_floor_can_be_disabled(monkeypatch):
    fake = FakeVast()
    fake.offers = [
        {"id": 1, "gpu_name": "GB10", "dph_total": 0.30, "inet_down": 400},
        {"id": 2, "gpu_name": "GB10", "dph_total": 0.34, "inet_down": 8200},
    ]
    monkeypatch.setenv("HI3D_VAST_MIN_DOWN_MBPS", "0")
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    assert vast_hi3d._search_offer(fake, emit=None) == 1


def test_offer_without_bandwidth_field_counts_as_slow():
    assert vast_hi3d._has_bandwidth({"gpu_name": "GB10"}) is False
    assert vast_hi3d._has_bandwidth({"inet_down": 2000}) is True


def test_offer_without_disk_field_counts_as_roomy():
    assert vast_hi3d._has_disk({"gpu_name": "RTX 5090"}, 80) is True
    assert vast_hi3d._has_disk({"disk_space": 40.9}, 80) is False
    assert vast_hi3d._has_disk({"disk_space": 251.0}, 80) is True


def test_search_offers_skips_hosts_that_cannot_hold_the_image(monkeypatch):
    """A 40 GB host is cheapest but cannot pull the 16.9 GB image (13 GB layer)."""
    fake = FakeVast()
    fake.offers = [
        {"id": 1, "gpu_name": "RTX 5090", "dph_total": 0.46, "inet_down": 5000, "disk_space": 40.9},
        {"id": 2, "gpu_name": "RTX 5090", "dph_total": 0.49, "inet_down": 5000, "disk_space": 251.0},
    ]
    monkeypatch.setenv("HI3D_VAST_GPU", "5090d")
    assert vast_hi3d._search_offer(fake, emit=None) == 2
    assert fake.searches[0]["disk_space"] == {"gte": 80}


def test_search_offers_fails_when_every_host_has_too_little_disk(monkeypatch):
    fake = FakeVast()
    fake.offers = [
        {"id": 1, "gpu_name": "RTX 5090", "dph_total": 0.46, "inet_down": 5000, "disk_space": 40.9},
        {"id": 3, "gpu_name": "RTX 5090", "dph_total": 0.47, "inet_down": 5000, "disk_space": 48.1},
    ]
    monkeypatch.setenv("HI3D_VAST_GPU", "5090d")
    with pytest.raises(RuntimeError, match="at least 80 GB of disk"):
        vast_hi3d._search_offer(fake, emit=None)


def test_ensure_ready_reuses_reachable_instance(monkeypatch):
    fake = FakeVast()
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "repo/hi3d:latest")
    fake.instances.append({
        "id": 7,
        "actual_status": "running",
        "public_ipaddr": "203.0.113.9",
        "ports": {"8080/tcp": [{"HostPort": "18080"}]},
        "image_uuid": "repo/hi3d:latest",
        # A container created by Modefy already has the tracked token/env, so a
        # reachable instance is reused without re-creating it.
        "extra_env": list(vast_hi3d.instance_template_env("tok").items()),
    })
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(instance_id=7, public_url="http://203.0.113.9:18080", created_at=now - 60, last_activity=now - 60, in_use=False, api_token="tok"))
    url = vast_hi3d.ensure_ready()
    assert url == "http://203.0.113.9:18080"
    assert fake.created == []
    assert fake.recycled == []
    assert vast_hi3d.load_state().in_use is True


def test_ensure_ready_recreates_a_running_instance_whose_env_changed(monkeypatch):
    """A new operator env var must reach a running container before the job."""
    fake = FakeVast()
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "repo/hi3d:latest")
    monkeypatch.setenv("HI3D_VAST_ENV", "-e NEW_FLAG=1")
    stale_env = vast_hi3d.instance_template_env("tok")
    stale_env.pop("NEW_FLAG")
    fake.instances.append({
        "id": 8,
        "actual_status": "running",
        "public_ipaddr": "203.0.113.9",
        "ports": {"8080/tcp": [{"HostPort": "18080"}]},
        "image_uuid": "repo/hi3d:latest",
        "extra_env": list(stale_env.items()),
    })
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    now = time.time()
    vast_hi3d.save_state(
        vast_hi3d.VastState(instance_id=8, public_url="http://203.0.113.9:18080", created_at=now - 60, last_activity=now - 60, api_token="tok")
    )

    url = vast_hi3d.ensure_ready(timeout_s=5)

    assert fake.recycled == [8]
    assert fake.template_updates[0]["env"]["NEW_FLAG"] == "1"
    assert url == "http://203.0.113.9:19090"


def test_vast_rest_client_honours_retry_after_on_rate_limit(monkeypatch):
    """A 429 carries retry_after; retrying sooner is rejected again (hit live)."""
    attempts = []
    sleeps = []

    class RateLimited(Exception):
        pass

    def fake_urlopen(request, timeout=None):
        attempts.append(request.full_url)
        if len(attempts) == 1:
            raise vast_hi3d.urllib.error.HTTPError(
                request.full_url,
                429,
                "Too Many Requests",
                {},
                io.BytesIO(b'{"error":"HTTPTooManyRequests","retry_after":3,"limit":10.0,"remaining":0}'),
            )
        return _FakeHttpResponse({"instances": [{"id": 1, "actual_status": "running"}]})

    monkeypatch.setattr(vast_hi3d.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(vast_hi3d.time, "sleep", lambda seconds: sleeps.append(seconds))

    rows = vast_hi3d.VastRestClient(api_key="k").show_instances()

    assert rows == [{"id": 1, "actual_status": "running"}]
    assert len(attempts) == 2
    assert sleeps and sleeps[0] >= 3


def _enable_vast(monkeypatch, fake):
    monkeypatch.setenv("VAST_API_KEY", "k")
    monkeypatch.setenv("HI3D_VAST_IMAGE", "repo/hi3d:latest")
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)


def _ready(fake):
    fake.instances.append({
        "id": 100,
        "actual_status": "running",
        "public_ipaddr": "203.0.113.10",
        "ports": {"8080/tcp": [{"HostPort": "18080"}]},
    })


def test_create_instance_never_sends_volume_info(monkeypatch):
    """No volume is rented or attached, even if the env still names one."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setenv("HI3D_VAST_VOLUME_ID", "64601745")
    monkeypatch.setenv("HI3D_VAST_VOLUME_MACHINE", "153485")

    vast_hi3d._create_instance(fake, emit=None)

    created = fake.created[0]
    assert "volume_info" not in created
    assert "machine_id" not in fake.searches[0]


def test_create_instance_does_not_retry_unrelated_failures(monkeypatch):
    fake = FakeVast()
    calls = []

    def reject(**kwargs):
        calls.append(kwargs)
        raise RuntimeError("Vast.ai API PUT /asks/55/ failed (400): invalid image")

    fake.create_instance = reject
    _enable_vast(monkeypatch, fake)

    with pytest.raises(RuntimeError, match="invalid image"):
        vast_hi3d._create_instance(fake, emit=None)
    assert len(calls) == 1


def test_ensure_ready_clears_state_for_instance_that_vanished(monkeypatch):
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    _ready(fake)
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(
        instance_id=64605703,
        public_url="http://174.21.176.198:21736",
        created_at=now - 4000,
        last_activity=now - 4000,
        in_use=True,
    ))

    url = vast_hi3d.ensure_ready()

    assert url == "http://203.0.113.10:18080"
    assert len(fake.created) == 1
    assert vast_hi3d.load_state().instance_id == 100


def test_list_instances_reports_failure_as_none(monkeypatch):
    """A failed listing must be distinguishable from "no instances".

    ensure_ready treats a loaded list that lacks the state's instance as gone and
    rents a fresh one; a failed listing must not be mistaken for that.
    """
    fake = FakeVast()

    def boom():
        raise RuntimeError("Vast.ai API GET /instances failed")

    fake.show_instances = boom

    assert vast_hi3d._list_instances(fake) is None
    assert vast_hi3d._list_instances(FakeVast()) == []
    assert vast_hi3d._find_instance(fake, 64605703) is None


def test_destroy_current_clears_state_when_instance_already_gone(monkeypatch):
    fake = FakeVast()

    def gone(id=None):
        raise RuntimeError('Vast.ai API DELETE /instances/64605703/ failed (404): {"success": false, "error": "no_such_instance", "msg": "Instance 64605703 not found."}')

    fake.destroy_instance = gone
    _enable_vast(monkeypatch, fake)
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(instance_id=64605703, created_at=now - 5000, last_activity=now - 5000, in_use=False))

    state = vast_hi3d.destroy_current()

    assert state.instance_id is None
    assert vast_hi3d.load_state().instance_id is None


def test_sweep_still_raises_for_real_destroy_failures(monkeypatch):
    """A refused destroy must surface, not be swallowed as "nothing to do"."""
    fake = FakeVast()
    fake.instances.append({"id": 5, "actual_status": "stopped", "label": "modefy-hi3d"})

    def denied(id=None):
        raise RuntimeError("Vast.ai API DELETE /instances/5/ failed (403): forbidden")

    fake.destroy_instance = denied
    _enable_vast(monkeypatch, fake)
    monkeypatch.setenv("HI3D_VAST_KEEP_STOPPED_S", "0")
    now = time.time()
    vast_hi3d.save_state(
        vast_hi3d.VastState(
            instance_id=5, created_at=now - 5000, last_activity=now - 5000, stopped_at=now - 5000, in_use=False
        )
    )

    with pytest.raises(RuntimeError, match="forbidden"):
        vast_hi3d.sweep()
    assert vast_hi3d.load_state().last_error and "forbidden" in vast_hi3d.load_state().last_error


def test_ensure_ready_adopts_a_running_instance_without_renting(monkeypatch):
    """A running Modefy instance must be reused even when the state file is empty.

    The state file only knows this checkout's rentals; a restart with a wiped state,
    a second checkout, or a manually destroyed state must not rent a second GPU.
    """
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setenv("HI3D_VAST_IMAGE", "ghcr.io/defyracks-hue/modefy-hi3d:arm64")
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({
        "id": 64749445,
        "actual_status": "running",
        "label": "modefy-hi3d",
        "image_uuid": "ghcr.io/defyracks-hue/modefy-hi3d:arm64",
        "start_date": time.time() - 120,
        "public_ipaddr": "203.0.113.50",
        "ports": {"8080/tcp": [{"HostPort": "21703"}]},
    })

    url = vast_hi3d.ensure_ready()

    assert url == "http://203.0.113.50:21703"
    assert fake.created == []
    state = vast_hi3d.load_state()
    assert state.instance_id == 64749445
    assert state.in_use is True


def test_ensure_ready_starts_a_stopped_instance_and_uses_its_new_port(monkeypatch):
    """A stopped contract keeps its disk, so starting it beats an 11 min pull."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({
        "id": 42,
        "actual_status": "stopped",
        "label": "modefy-hi3d",
        "public_ipaddr": "203.0.113.10",
        "ports": {"8080/tcp": [{"HostPort": "18080"}]},
    })
    now = time.time()
    vast_hi3d.save_state(
        vast_hi3d.VastState(instance_id=42, public_url="http://stale:18080", stopped_at=now - 60, last_activity=now - 60)
    )

    url = vast_hi3d.ensure_ready(timeout_s=5)

    # The stale port must not survive the restart: Vast re-assigns it.
    assert url == "http://203.0.113.10:19090"
    assert fake.state_changes == [(42, "running")]
    assert fake.created == []
    state = vast_hi3d.load_state()
    assert state.instance_id == 42
    assert state.stopped_at is None
    assert state.in_use is True


def test_ensure_ready_replaces_a_stopped_instance_that_will_not_start(monkeypatch):
    """A contract Vast cannot restart is recycled first, then replaced if needed."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)

    def refuse(*args, **kwargs):
        raise RuntimeError("machine no longer has a free GPU")

    monkeypatch.setattr(fake, "set_instance_state", refuse)
    fake.instances.append({"id": 42, "actual_status": "stopped", "label": "modefy-hi3d"})
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(instance_id=42, stopped_at=now - 60, last_activity=now - 60))
    # Do not wait the real start budget: this test proves the recovery order.
    def wait(client, state, emit, timeout_s, ensure_running=False):
        if str(state.instance_id) == "42":
            raise RuntimeError("not starting")
        return "http://203.0.113.10:18080"

    monkeypatch.setattr(vast_hi3d, "_wait_for_url", wait)

    url = vast_hi3d.ensure_ready(timeout_s=5)

    assert 42 in fake.recycled
    assert fake.destroyed == [42]
    assert len(fake.created) == 1
    assert vast_hi3d.load_state().instance_id == 100
    assert url.startswith("http://")


def test_ensure_ready_prefers_the_instance_running_the_configured_image(monkeypatch):
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.extend([
        {
            "id": 1,
            "actual_status": "running",
            "label": "other-lab",
            "image_uuid": "docker.io/someone/else:latest",
            "start_date": time.time() - 10,
            "public_ipaddr": "198.51.100.1",
            "ports": {"8080/tcp": [{"HostPort": "1111"}]},
        },
        {
            "id": 2,
            "actual_status": "loading",
            "label": "not-modefy",
            "image_uuid": "repo/hi3d:latest",
            "start_date": time.time() - 900,
            "public_ipaddr": "198.51.100.2",
            "ports": {"8080/tcp": [{"HostPort": "2222"}]},
        },
    ])
    monkeypatch.setattr(vast_hi3d, "_wait_for_url", lambda client, state, emit, timeout_s: "http://198.51.100.2:2222")

    url = vast_hi3d.ensure_ready()

    assert url == "http://198.51.100.2:2222"
    assert fake.created == []
    assert vast_hi3d.load_state().instance_id == 2


def test_ensure_ready_waits_for_a_tracked_instance_that_has_no_url_yet(monkeypatch):
    """A freshly rented instance has no URL while the image pulls; adopt, do not re-rent."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    fake.instances.append({"id": 64749445, "actual_status": "loading", "label": "modefy-hi3d"})
    waits = []
    monkeypatch.setattr(
        vast_hi3d,
        "_wait_for_url",
        lambda client, state, emit, timeout_s: waits.append(state.instance_id) or "http://203.0.113.60:8080",
    )
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(instance_id=64749445, created_at=now, last_activity=now, in_use=True))

    assert vast_hi3d.ensure_ready() == "http://203.0.113.60:8080"
    assert waits == [64749445]
    assert fake.created == []


def test_ensure_ready_rents_when_no_modefy_instance_exists(monkeypatch):
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({
        "id": 7,
        "actual_status": "running",
        "label": "unrelated-workload",
        "image_uuid": "docker.io/someone/else:latest",
        "public_ipaddr": "198.51.100.7",
        "ports": {"8080/tcp": [{"HostPort": "7000"}]},
    })

    url = vast_hi3d.ensure_ready()

    assert url == "http://203.0.113.10:18080"
    assert len(fake.created) == 1
    assert vast_hi3d.load_state().instance_id == 100


def test_ensure_ready_restarts_an_exited_instance_instead_of_renting(monkeypatch):
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({"id": 8, "actual_status": "exited", "label": "modefy-hi3d"})

    url = vast_hi3d.ensure_ready(timeout_s=5)

    assert url == "http://203.0.113.10:19090"
    assert fake.state_changes == [(8, "running")]
    assert fake.created == []


def test_ensure_ready_refuses_to_rent_when_the_listing_fails(monkeypatch):
    """Never rent blind: an unlistable account may already be paying for a GPU."""
    fake = FakeVast()

    def boom():
        raise RuntimeError("Vast.ai API GET /instances failed")

    fake.show_instances = boom
    _enable_vast(monkeypatch, fake)

    with pytest.raises(RuntimeError, match="Could not list Vast.ai instances"):
        vast_hi3d.ensure_ready()
    assert fake.created == []


def test_ensure_ready_will_not_rent_while_an_unreachable_instance_lives(monkeypatch):
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    fake.instances.append({
        "id": 9,
        "actual_status": "running",
        "label": "modefy-hi3d",
        "public_ipaddr": "198.51.100.9",
        "ports": {"8080/tcp": [{"HostPort": "9000"}]},
    })

    def never(client, state, emit, timeout_s):
        raise RuntimeError("Timed out waiting for Vast.ai Hi3D instance to become reachable")

    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: False)
    monkeypatch.setattr(vast_hi3d, "_wait_for_url", never)

    with pytest.raises(RuntimeError, match="already has a Vast Hi3D instance"):
        vast_hi3d.ensure_ready()
    assert fake.created == []


def test_start_timeout_defaults_to_a_cold_start_budget():
    assert vast_hi3d.start_timeout_seconds() == 1800


def test_start_timeout_is_configurable(monkeypatch):
    monkeypatch.setenv("HI3D_VAST_START_TIMEOUT_S", "2400")
    assert vast_hi3d.start_timeout_seconds() == 2400


def test_ensure_ready_gives_a_tracked_loading_instance_the_whole_startup_budget(monkeypatch):
    """A tracked instance still pulling its image must not be written off after 5 min.

    A fresh GB10 pulled its 16.9 GB image and warmed Triton for ~20 min; the old
    300 s cap failed the job while the rental kept billing.
    """
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    fake.instances.append({"id": 64749445, "actual_status": "loading", "label": "modefy-hi3d"})
    budgets = []
    monkeypatch.setattr(
        vast_hi3d,
        "_wait_for_url",
        lambda client, state, emit, timeout_s: budgets.append(timeout_s) or "http://203.0.113.60:8080",
    )
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(instance_id=64749445, created_at=now, last_activity=now, in_use=True))

    assert vast_hi3d.ensure_ready() == "http://203.0.113.60:8080"
    assert budgets == [1800]


def test_ensure_ready_gives_an_adopted_loading_instance_the_whole_startup_budget(monkeypatch):
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    fake.instances.append({"id": 4, "actual_status": "loading", "label": "modefy-hi3d", "start_date": time.time() - 60})
    budgets = []
    monkeypatch.setattr(
        vast_hi3d,
        "_wait_for_url",
        lambda client, state, emit, timeout_s: budgets.append(timeout_s) or "http://203.0.113.61:8080",
    )

    assert vast_hi3d.ensure_ready() == "http://203.0.113.61:8080"
    assert budgets == [1800]
    assert fake.created == []


def test_ensure_ready_marks_a_fresh_rental_reapable_when_it_never_answers(monkeypatch):
    """A rental that never answers must not stay "in use" for hours.

    The job fails, but the instance keeps billing; the idle sweeper reaps it after
    HI3D_VAST_IDLE_SECONDS once in_use is dropped.
    """
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)

    def never(client, state, emit, timeout_s):
        raise RuntimeError("Timed out waiting for Vast.ai Hi3D instance to become reachable")

    monkeypatch.setattr(vast_hi3d, "_wait_for_url", never)

    with pytest.raises(RuntimeError, match="Timed out waiting"):
        vast_hi3d.ensure_ready()

    state = vast_hi3d.load_state()
    assert state.in_use is False
    assert state.last_error and "Timed out" in state.last_error
    assert fake.destroyed == []


def test_wait_for_url_stops_when_the_instance_disappears(monkeypatch):
    """A rental Vast dropped must fail fast, not burn the whole startup budget."""
    fake = FakeVast()
    state = vast_hi3d.VastState(instance_id=5)
    polls = []

    def show_instances():
        polls.append(1)
        return [{"id": 5, "actual_status": "loading"}] if len(polls) == 1 else []

    fake.show_instances = show_instances
    monkeypatch.setattr(vast_hi3d.time, "sleep", lambda seconds: None)

    with pytest.raises(RuntimeError, match="disappeared"):
        vast_hi3d._wait_for_url(fake, state, None, 1800)


def test_wait_for_url_tolerates_an_unlisted_instance_before_the_first_sighting(monkeypatch):
    """A just-created instance may lag the listing; do not call that a disappearance."""
    fake = FakeVast()
    state = vast_hi3d.VastState(instance_id=6)
    polls = []

    def show_instances():
        polls.append(1)
        if len(polls) < 3:
            return []
        return [{
            "id": 6,
            "actual_status": "running",
            "public_ipaddr": "203.0.113.9",
            "ports": {"8080/tcp": [{"HostPort": "9001"}]},
        }]

    fake.show_instances = show_instances
    monkeypatch.setattr(vast_hi3d.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)

    assert vast_hi3d._wait_for_url(fake, state, None, 60) == "http://203.0.113.9:9001"
    assert len(polls) == 3


def test_gpu_choice_defaults_to_gb10_and_reads_5090d(monkeypatch):
    monkeypatch.delenv("HI3D_VAST_GPU", raising=False)
    assert vast_hi3d.gpu_choice() == "gb10"
    monkeypatch.setenv("HI3D_VAST_GPU", "5090d")
    assert vast_hi3d.gpu_choice() == "5090d"
    assert vast_hi3d.gpu_label() == "RTX 5090D"
    assert vast_hi3d.gpu_market_name() == "RTX 5090"


def test_vast_image_uses_the_sm120_sibling_for_5090d(monkeypatch):
    monkeypatch.setenv("HI3D_VAST_IMAGE", "ghcr.io/me/modefy-hi3d:arm64")
    monkeypatch.delenv("HI3D_VAST_IMAGE_5090D", raising=False)
    assert vast_hi3d.vast_image("gb10") == "ghcr.io/me/modefy-hi3d:arm64"
    assert vast_hi3d.vast_image("5090d") == "ghcr.io/me/modefy-hi3d:sm120"
    monkeypatch.setenv("HI3D_VAST_IMAGE_5090D", "ghcr.io/me/other:sm120")
    assert vast_hi3d.vast_image("5090d") == "ghcr.io/me/other:sm120"


def test_vast_image_falls_back_to_the_settings_store(tmp_path):
    (tmp_path / "settings.json").write_text(
        '{"HI3D_VAST_IMAGE": "ghcr.io/me/modefy-hi3d:arm64"}', encoding="utf-8"
    )

    assert vast_hi3d.vast_image("gb10") == "ghcr.io/me/modefy-hi3d:arm64"
    assert vast_hi3d.vast_image("5090d") == "ghcr.io/me/modefy-hi3d:sm120"


def test_the_saved_image_wins_over_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("HI3D_VAST_IMAGE", "ghcr.io/env/hi3d:arm64")
    monkeypatch.setenv("HI3D_VAST_IMAGE_5090D", "ghcr.io/env/hi3d:sm120")
    (tmp_path / "settings.json").write_text(
        '{"HI3D_VAST_IMAGE": "ghcr.io/saved/hi3d:arm64", '
        '"HI3D_VAST_IMAGE_5090D": "ghcr.io/saved/hi3d:sm120"}',
        encoding="utf-8",
    )

    assert vast_hi3d.vast_image("gb10") == "ghcr.io/saved/hi3d:arm64"
    assert vast_hi3d.vast_image("5090d") == "ghcr.io/saved/hi3d:sm120"


def test_a_saved_api_key_wins_over_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("VAST_API_KEY", "env-key")
    (tmp_path / "settings.json").write_text('{"VAST_API_KEY": "saved-key"}', encoding="utf-8")

    assert vast_hi3d.vast_api_key() == "saved-key"


def test_search_offers_picks_cheapest_5090d(monkeypatch):
    fake = FakeVast()
    fake.offers = [
        {"id": 3, "gpu_name": "RTX 5090", "dph_total": 0.62, "inet_down": 5000},
        {"id": 4, "gpu_name": "RTX 5090 D", "dph_total": 0.48, "inet_down": 5000},
        {"id": 5, "gpu_name": "RTX 5090", "dph_total": 0.55, "inet_down": 1600},
        {"id": 9, "gpu_name": "GB10", "dph_total": 0.20},
    ]
    monkeypatch.setenv("HI3D_VAST_GPU", "5090d")
    assert vast_hi3d._search_offer(fake, emit=None) == 4
    assert fake.searches[0]["gpu_name"] == {"eq": "RTX 5090"}


def test_gpu_option_estimates_reports_both_profiles(monkeypatch):
    fake = FakeVast()
    fake.offers = [
        {"id": 1, "gpu_name": "GB10", "dph_total": 0.30, "inet_down": 5000},
        {"id": 2, "gpu_name": "RTX 5090", "dph_total": 0.50, "inet_down": 5000},
    ]
    monkeypatch.setenv("HI3D_VAST_IMAGE", "repo/hi3d:arm64")
    monkeypatch.setattr(vast_hi3d, "_vast_client", lambda: fake)
    out = vast_hi3d.gpu_option_estimates()
    assert out["gb10"]["dph"] == 0.30
    assert out["gb10"]["live"] is True
    assert out["5090d"]["dph"] == 0.50
    assert out["5090d"]["image"] == "repo/hi3d:sm120"


def test_adoptable_instances_are_filtered_by_profile(monkeypatch):
    monkeypatch.setenv("HI3D_VAST_IMAGE", "repo/hi3d:arm64")
    rows = [
        {"id": 1, "actual_status": "running", "label": "modefy-hi3d", "image_uuid": "repo/hi3d:arm64"},
        {"id": 2, "actual_status": "running", "label": "modefy-hi3d", "image_uuid": "repo/hi3d:sm120"},
    ]
    assert [row["id"] for row in vast_hi3d._adoptable_instances(rows, None, "gb10")] == [1]
    assert [row["id"] for row in vast_hi3d._adoptable_instances(rows, None, "5090d")] == [2]
    assert len(vast_hi3d._adoptable_instances(rows, None)) == 2


def test_ensure_ready_switches_profiles_by_replacing_the_other_instance(monkeypatch):
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setenv("HI3D_VAST_IMAGE", "repo/hi3d:arm64")
    monkeypatch.setenv("HI3D_VAST_GPU", "5090d")
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({"id": 42, "actual_status": "stopped", "label": "modefy-hi3d", "image_uuid": "repo/hi3d:arm64"})
    fake.offers = [{"id": 55, "gpu_name": "RTX 5090", "dph_total": 0.50, "inet_down": 5000}]
    now = time.time()
    vast_hi3d.save_state(vast_hi3d.VastState(instance_id=42, stopped_at=now - 60, last_activity=now - 60))

    url = vast_hi3d.ensure_ready(timeout_s=5)

    assert fake.destroyed == [42]
    assert len(fake.created) == 1
    assert fake.created[0]["image"] == "repo/hi3d:sm120"
    assert url.startswith("http://")


def test_ensure_ready_starts_an_untracked_stopped_instance(monkeypatch):
    """A wiped state file must not turn a stopped contract into a second rental."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({"id": 42, "actual_status": "stopped", "label": "modefy-hi3d"})

    url = vast_hi3d.ensure_ready(timeout_s=5)

    assert fake.state_changes == [(42, "running")]
    assert fake.created == []
    assert url == "http://203.0.113.10:19090"


def test_create_instance_passes_a_bearer_token_and_publishes_the_api(monkeypatch):
    """The published API port is only safe because the server now requires a token."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)

    vast_hi3d.ensure_ready()

    env = fake.created[0]["env"]
    assert env["-p 8080:8080"] == "1"
    token = env["HI3D_API_TOKEN"]
    assert len(token) >= 32
    assert vast_hi3d.load_state().api_token == token
    assert "HI3D_HOST" not in env


def test_tunnel_mode_stops_publishing_the_api(monkeypatch):
    monkeypatch.setenv("HI3D_VAST_TUNNEL", "1")
    env = vast_hi3d._vast_env("", 8080, token="t")
    assert "-p 8080:8080" not in env
    assert env["HI3D_HOST"] == "127.0.0.1"
    assert env["HI3D_API_TOKEN"] == "t"
    assert env["-p 2222:2222"] == "1"


def test_adoption_recovers_the_token_from_the_instance_env(monkeypatch):
    """A wiped state file must not lock us out of an instance we are paying for."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({
        "id": 64749445,
        "actual_status": "running",
        "label": "modefy-hi3d",
        "start_date": time.time() - 120,
        "public_ipaddr": "203.0.113.50",
        "ports": {"8080/tcp": [{"HostPort": "21703"}]},
        "extra_env": [["HI3D_API_TOKEN", "recovered-secret"], ["PYTORCH_CUDA_ALLOC_CONF", "x"]],
    })

    vast_hi3d.ensure_ready()

    assert fake.created == []
    assert vast_hi3d.load_state().api_token == "recovered-secret"


def test_vast_env_keeps_the_generated_token_with_operator_env():
    """The token must not be replaced by the last word of HI3D_VAST_ENV."""
    env = vast_hi3d._vast_env("-e HI3D_SEQUENTIAL_CPU_OFFLOAD=0", 8080, token="real-token")

    assert env["HI3D_API_TOKEN"] == "real-token"
    assert env["HI3D_SEQUENTIAL_CPU_OFFLOAD"] == "0"
    assert env["-p 8080:8080"] == "1"


def test_start_current_writes_the_tracked_token_before_start(monkeypatch):
    """A stop/start must use the token Modefy holds, not one left in the container."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({
        "id": 42,
        "actual_status": "stopped",
        "label": "modefy-hi3d",
        "image_uuid": "repo/hi3d:latest",
        "extra_env": [["HI3D_API_TOKEN", "stale-container-token"]],
    })
    vast_hi3d.save_state(
        vast_hi3d.VastState(
            instance_id=42,
            created_at=time.time(),
            last_activity=time.time(),
            api_token="tracked-token",
        )
    )

    vast_hi3d.start_current(timeout_s=5)

    assert fake.template_updates[0]["id"] == 42
    assert fake.template_updates[0]["env"]["HI3D_API_TOKEN"] == "tracked-token"
    assert fake.template_updates[0]["image"] == "repo/hi3d:latest"
    assert fake.recycled == [42]
    assert fake.state_changes == [(42, "running")]
    assert vast_hi3d.load_state().api_token == "tracked-token"


def test_start_current_repairs_a_mangled_container_token(monkeypatch):
    """The -e token bug: the start must overwrite it with the tracked token."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({
        "id": 43,
        "actual_status": "stopped",
        "label": "modefy-hi3d",
        "image_uuid": "repo/hi3d:latest",
        "extra_env": [["HI3D_API_TOKEN", "-e"], ["-p 8080:8080", "1"]],
    })
    vast_hi3d.save_state(
        vast_hi3d.VastState(
            instance_id=43,
            created_at=time.time(),
            last_activity=time.time(),
            api_token="c6gRJsTeC0c_z-Cx69tQmSEiJxuVSnQg4px4GnJv9GQ",
        )
    )

    vast_hi3d.start_current(timeout_s=5)

    env = fake.template_updates[0]["env"]
    assert env["HI3D_API_TOKEN"] == "c6gRJsTeC0c_z-Cx69tQmSEiJxuVSnQg4px4GnJv9GQ"
    assert env["HI3D_API_TOKEN"] != "-e"
    assert fake.recycled == [43]


def test_instance_env_drift_sees_an_operator_env_change(monkeypatch):
    """A changed HI3D_VAST_ENV must reach the container before it starts."""
    monkeypatch.setenv("HI3D_VAST_ENV", "-e FOO=1")
    have = {
        "extra_env": [
            ["HI3D_API_TOKEN", "t"],
            ["FOO", "1"],
            ["-p 8080:8080", "1"],
            ["-p 2222:2222", "1"],
            ["-p 22:22", "1"],
            ["PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True"],
            ["CONTAINER_RUNTIME", "runc"],
        ]
    }

    assert vast_hi3d.instance_env_drift(have, "t") is False

    monkeypatch.setenv("HI3D_VAST_ENV", "-e FOO=2")
    assert vast_hi3d.instance_env_drift(have, "t") is True


def test_start_current_applies_an_operator_env_change(monkeypatch):
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setenv("HI3D_VAST_ENV", "-e NEW_FLAG=1")
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({
        "id": 46,
        "actual_status": "stopped",
        "label": "modefy-hi3d",
        "image_uuid": "repo/hi3d:latest",
        "extra_env": [
            ["HI3D_API_TOKEN", "tracked"],
            ["-p 8080:8080", "1"],
            ["-p 2222:2222", "1"],
            ["-p 22:22", "1"],
            ["PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True"],
        ],
    })
    vast_hi3d.save_state(
        vast_hi3d.VastState(
            instance_id=46,
            created_at=time.time(),
            last_activity=time.time(),
            api_token="tracked",
            image="repo/hi3d:latest",
        )
    )

    vast_hi3d.start_current(timeout_s=5)

    assert fake.template_updates[0]["env"]["NEW_FLAG"] == "1"
    assert fake.recycled == [46]


def test_destroy_current_clears_the_instances_token(monkeypatch):
    """A token belongs to one contract; destroying it must forget the token."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    fake.instances.append({"id": 44, "actual_status": "stopped"})
    vast_hi3d.save_state(
        vast_hi3d.VastState(instance_id=44, created_at=time.time(), last_activity=time.time(), api_token="secret")
    )

    vast_hi3d.destroy_current()

    saved = vast_hi3d.load_state()
    assert saved.instance_id is None
    assert saved.api_token is None


def test_a_new_image_recreates_the_instance_with_the_tracked_token(monkeypatch):
    """A rebuilt image must replace the container, keeping the contract's token."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({
        "id": 45,
        "actual_status": "stopped",
        "label": "modefy-hi3d",
        "gpu_name": "GB10",
        "image_uuid": "repo/hi3d:old",
        "extra_env": [["HI3D_API_TOKEN", "old-token"]],
    })
    vast_hi3d.save_state(
        vast_hi3d.VastState(
            instance_id=45,
            created_at=time.time(),
            last_activity=time.time(),
            api_token="old-token",
            image="repo/hi3d:old",
        )
    )

    vast_hi3d.ensure_ready(timeout_s=5)

    assert fake.destroyed == []
    assert fake.created == []
    assert fake.template_updates[0]["image"] == "repo/hi3d:latest"
    assert fake.template_updates[0]["env"]["HI3D_API_TOKEN"] == "old-token"
    assert fake.recycled == [45]
    saved = vast_hi3d.load_state()
    assert saved.api_token == "old-token"
    assert saved.image == "repo/hi3d:latest"


def test_a_5090_job_searches_and_rents_a_5090(monkeypatch):
    """The selected card drives the offer query and the image, not the GB10 default."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setenv("HI3D_VAST_GPU", "5090d")
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.offers.append({"id": 56, "gpu_name": "RTX 5090", "dph_total": 0.54})

    vast_hi3d.ensure_ready(timeout_s=5)

    assert fake.searches[0]["gpu_name"] == {"eq": "RTX 5090"}
    assert fake.created[0]["image"] == "repo/hi3d:sm120"


def test_ensure_ready_reuses_a_stopped_5090_instance_for_a_5090_job(monkeypatch):
    """Selecting 5090D must adopt the stopped 5090D card, not rent a new one."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setenv("HI3D_VAST_GPU", "5090d")
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    monkeypatch.setattr(vast_hi3d.time, "sleep", lambda seconds: None)
    token = "tok"
    env = [[k, v] for k, v in vast_hi3d.instance_template_env(token).items()]
    fake.instances.append({
        "id": 9,
        "actual_status": "stopped",
        "label": "modefy-hi3d",
        "gpu_name": "RTX 5090",
        "public_ipaddr": "203.0.113.11",
        "image_uuid": "repo/hi3d:sm120",
        "extra_env": env,
    })

    url = vast_hi3d.ensure_ready(timeout_s=5)

    assert url == "http://203.0.113.11:19090"
    assert fake.created == []
    assert fake.destroyed == []
    assert fake.state_changes == [(9, "running")]
    saved = vast_hi3d.load_state()
    assert saved.instance_id == 9
    assert saved.image == "repo/hi3d:sm120"


def test_ensure_ready_switches_to_a_stopped_5090_without_renting(monkeypatch):
    """A tracked GB10 is replaced, but an existing 5090D is started, not rented."""
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setenv("HI3D_VAST_GPU", "5090d")
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    monkeypatch.setattr(vast_hi3d.time, "sleep", lambda seconds: None)
    token = "tok"
    env = [[k, v] for k, v in vast_hi3d.instance_template_env(token).items()]
    now = time.time()
    fake.instances.extend([
        {
            "id": 1,
            "actual_status": "stopped",
            "label": "modefy-hi3d",
            "gpu_name": "GB10",
            "image_uuid": "repo/hi3d:arm64",
            "extra_env": env,
        },
        {
            "id": 9,
            "actual_status": "stopped",
            "label": "modefy-hi3d",
            "gpu_name": "RTX 5090",
            "public_ipaddr": "203.0.113.11",
            "image_uuid": "repo/hi3d:sm120",
            "extra_env": env,
        },
    ])
    vast_hi3d.save_state(
        vast_hi3d.VastState(instance_id=1, created_at=now, last_activity=now, api_token=token, image="repo/hi3d:arm64")
    )

    url = vast_hi3d.ensure_ready(timeout_s=5)

    assert url == "http://203.0.113.11:19090"
    assert fake.destroyed == [1]
    assert fake.created == []
    assert fake.state_changes == [(9, "running")]
    assert vast_hi3d.load_state().instance_id == 9


def test_start_and_destroy_are_recorded_in_the_action_list(monkeypatch):
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    token = "tok"
    fake.instances.append({
        "id": 7,
        "actual_status": "stopped",
        "label": "modefy-hi3d",
        "public_ipaddr": "203.0.113.10",
        "image_uuid": "repo/hi3d:latest",
        "extra_env": [[k, v] for k, v in vast_hi3d.instance_template_env(token).items()],
    })
    now = time.time()
    vast_hi3d.save_state(
        vast_hi3d.VastState(instance_id=7, created_at=now, last_activity=now, api_token=token, image="repo/hi3d:latest")
    )

    vast_hi3d.start_current(timeout_s=5)
    assert "start" in {row["action"] for row in gpu_manager.list_actions(20)}

    vast_hi3d.destroy_current()
    assert "destroy" in {row["action"] for row in gpu_manager.list_actions(20)}


def test_adoption_does_not_carry_the_previous_instances_token():
    """Adopting a different contract must not authenticate it with an old token."""
    state = vast_hi3d.VastState(instance_id=1, api_token="previous-token")

    adopted = vast_hi3d._record_instance(
        state,
        {"id": 2, "actual_status": "running", "image_uuid": "repo/hi3d:latest"},
        "http://203.0.113.9:1",
        time.time(),
    )

    assert adopted.instance_id == 2
    assert adopted.api_token is None


def test_wait_for_url_waits_through_a_paused_poll(monkeypatch):
    """A stopped/exited status right after a start is not 'ended'."""
    url = "http://203.0.113.9:18080"
    sequence = [
        [{"id": 7, "actual_status": "stopped", "public_ipaddr": "203.0.113.9", "ports": {"8080/tcp": [{"HostPort": "18080"}]}}],
        [{"id": 7, "actual_status": "running", "public_ipaddr": "203.0.113.9", "ports": {"8080/tcp": [{"HostPort": "18080"}]}}],
    ]
    calls = {"n": 0}

    def listing(client):
        index = min(calls["n"], len(sequence) - 1)
        calls["n"] += 1
        return sequence[index]

    monkeypatch.setattr(vast_hi3d, "_list_instances", listing)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    monkeypatch.setattr(vast_hi3d.time, "sleep", lambda seconds: None)

    state = vast_hi3d.VastState(instance_id=7)
    assert vast_hi3d._wait_for_url(object(), state, None, 60, ensure_running=True) == url


def test_ensure_ready_starts_a_stopped_instance_through_a_paused_poll(monkeypatch):
    class DelayedStartVast(FakeVast):
        def __init__(self):
            super().__init__()
            self.post_start_polls = 0
            self.start_requested = False

        def set_instance_state(self, id=None, new_state="stopped"):
            self.state_changes.append((id, new_state))
            if new_state == "running":
                self.start_requested = True
            return {"success": True}

        def show_instances(self):
            if self.start_requested:
                self.post_start_polls += 1
                if self.post_start_polls >= 2:
                    for inst in self.instances:
                        inst["actual_status"] = "running"
                        inst["ports"] = {"8080/tcp": [{"HostPort": "19090"}]}
            return list(self.instances)

    fake = DelayedStartVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    monkeypatch.setattr(vast_hi3d.time, "sleep", lambda seconds: None)
    fake.instances.append({
        "id": 7,
        "actual_status": "stopped",
        "label": "modefy-hi3d",
        "public_ipaddr": "203.0.113.10",
        "image_uuid": "repo/hi3d:latest",
        "extra_env": [["HI3D_API_TOKEN", "tok"]] + [[k, v] for k, v in vast_hi3d.instance_template_env("tok").items() if k != "HI3D_API_TOKEN"],
    })
    now = time.time()
    vast_hi3d.save_state(
        vast_hi3d.VastState(instance_id=7, created_at=now, last_activity=now, api_token="tok", image="repo/hi3d:latest")
    )

    url = vast_hi3d.ensure_ready(timeout_s=5)

    assert url == "http://203.0.113.10:19090"
    assert fake.state_changes == [(7, "running")]
    assert fake.destroyed == []
    assert fake.created == []
    assert fake.recycled == []


def test_a_failed_start_recycles_the_same_contract_instead_of_renting(monkeypatch):
    fake = FakeVast()
    _enable_vast(monkeypatch, fake)
    monkeypatch.setattr(vast_hi3d, "_http_reachable", lambda url, timeout_s=5.0: True)
    fake.instances.append({
        "id": 7,
        "actual_status": "stopped",
        "label": "modefy-hi3d",
        "public_ipaddr": "203.0.113.10",
        "image_uuid": "repo/hi3d:latest",
        "extra_env": [["HI3D_API_TOKEN", "tok"]] + [[k, v] for k, v in vast_hi3d.instance_template_env("tok").items() if k != "HI3D_API_TOKEN"],
    })
    now = time.time()
    vast_hi3d.save_state(
        vast_hi3d.VastState(instance_id=7, created_at=now, last_activity=now, api_token="tok", image="repo/hi3d:latest")
    )
    calls = {"n": 0}

    def wait(client, state, emit, timeout_s, ensure_running=False):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("start did not take")
        return "http://203.0.113.10:19090"

    monkeypatch.setattr(vast_hi3d, "_wait_for_url", wait)

    url = vast_hi3d.ensure_ready(timeout_s=5)

    assert url == "http://203.0.113.10:19090"
    assert fake.recycled == [7]
    assert fake.destroyed == []
    assert fake.created == []
