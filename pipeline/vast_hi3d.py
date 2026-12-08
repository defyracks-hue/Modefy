#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional

Emit = Callable[[str, str, Optional[str]], None]


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def static_url() -> str:
    return _env("HI3D_API_URL", "").rstrip("/")


def vast_api_key() -> str:
    return _env("VAST_API_KEY", "")


def vast_image() -> str:
    return _env("HI3D_VAST_IMAGE", "")


def idle_seconds() -> int:
    return max(30, _int_env("HI3D_VAST_IDLE_SECONDS", 300))


def start_timeout_seconds() -> int:
    """How long a rental may take to pull its image and answer /health.

    Measured on a fresh GB10: the 16.9 GB image pulled for ~11 min, the container
    then started and warmed Triton for ~8 min, so /health first answered at ~20 min.
    The old 900 s budget both failed that job and left the rental billing.
    """
    return max(60, _int_env("HI3D_VAST_START_TIMEOUT_S", 1800))


def state_path() -> Path:
    raw = _env("HI3D_VAST_STATE_PATH", "/var/lib/modefy/hi3d-vast.json")
    return Path(raw)


def configured() -> bool:
    return bool(static_url() or (vast_api_key() and vast_image()))


@dataclass
class VastState:
    instance_id: str | int | None = None
    public_url: str | None = None
    created_at: float | None = None
    last_activity: float | None = None
    in_use: bool = False
    image: str | None = None
    offer_id: str | int | None = None
    last_error: str | None = None


def _default_state() -> VastState:
    return VastState()


def load_state(path: Path | None = None) -> VastState:
    p = path or state_path()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return _default_state()
    if not isinstance(raw, dict):
        return _default_state()
    state = _default_state()
    for key in state.__dict__.keys():
        if key in raw:
            setattr(state, key, raw[key])
    return state


def save_state(state: VastState, path: Path | None = None) -> None:
    p = path or state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(asdict(state), indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(p)


def clear_state(path: Path | None = None) -> VastState:
    state = _default_state()
    save_state(state, path)
    return state


def _emit(emit: Emit | None, level: str, message: str, detail: str | None = None) -> None:
    if emit:
        emit(level, message, detail)
    else:
        suffix = f" {detail}" if detail else ""
        print(f"[hi3d-vast] {level} {message}{suffix}", file=sys.stderr)


def _http_reachable(url: str, timeout_s: float = 5.0) -> bool:
    try:
        req = urllib.request.Request(url.rstrip("/") + "/health", method="GET")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return 200 <= resp.status < 500
    except Exception:
        try:
            req = urllib.request.Request(url.rstrip("/") + "/", method="GET")
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                return 200 <= resp.status < 500
        except Exception:
            return False


_VAST_QUERY_PATTERN = re.compile(
    r"([a-zA-Z0-9_]+)( *[=><!]+| +(?:[lg]te?|nin|neq|eq|not ?eq|not ?in|in) )?( *)(\[[^\]]+\]|\"[^\"]+\"|[^ ]+)?( *)"
)
_VAST_QUERY_OPS = {
    ">=": "gte",
    ">": "gt",
    "gt": "gt",
    "gte": "gte",
    "<=": "lte",
    "<": "lt",
    "lt": "lt",
    "lte": "lte",
    "!=": "neq",
    "==": "eq",
    "=": "eq",
    "eq": "eq",
    "neq": "neq",
    "not eq": "neq",
    "notin": "notin",
    "not in": "notin",
    "nin": "notin",
    "in": "in",
}
_VAST_QUERY_ALIASES = {
    "cuda_vers": "cuda_max_good",
    "display_active": "gpu_display_active",
    "dlperf_usd": "dlperf_per_dphtotal",
    "dph": "dph_total",
    "flops_usd": "flops_per_dphtotal",
}
_VAST_QUERY_MULTIPLIERS = {
    "cpu_ram": 1000,
    "gpu_ram": 1000,
    "gpu_total_ram": 1000,
    "duration": 24.0 * 60.0 * 60.0,
}


def _parse_offer_query(query: str, initial: dict[str, Any] | None = None) -> dict[str, Any]:
    result: dict[str, Any] = {field: dict(ops) for field, ops in (initial or {}).items()}
    text = (query or "").strip()
    if not text:
        return result
    matches = _VAST_QUERY_PATTERN.findall(text)
    if "".join("".join(match) for match in matches) != text:
        raise ValueError(f"Could not parse Vast offer query: {query!r}")
    for field, op, _space_before, value, _space_after in matches:
        if value is None:
            raise ValueError(f"Vast offer query clause is missing a value: {query!r}")
        value = value.strip(",[]")
        op_name = _VAST_QUERY_OPS.get(op.strip())
        if not op_name:
            raise ValueError(f"Unknown operator in Vast offer query: {op!r}")
        if field in _VAST_QUERY_ALIASES:
            alias = _VAST_QUERY_ALIASES[field]
            if field in result:
                result[alias] = result.pop(field)
            field = alias
        if value in {"?", "*", "any"}:
            if op_name != "eq":
                raise ValueError("Wildcard only makes sense with equals in a Vast offer query")
            result.pop(field, None)
            continue
        if op_name in {"in", "notin"}:
            parsed_value: Any = [item.strip().replace("_", " ").strip('"') for item in value.split(",") if item.strip()]
        else:
            parsed_value = value.replace("_", " ").strip('"')
            if field in _VAST_QUERY_MULTIPLIERS:
                parsed_value = float(parsed_value) * _VAST_QUERY_MULTIPLIERS[field]
            elif parsed_value in {"true", "True"}:
                parsed_value = True
            elif parsed_value in {"false", "False"}:
                parsed_value = False
            elif parsed_value in {"None", "null"}:
                parsed_value = None
        result.setdefault(field, {})[op_name] = parsed_value
    return result


class VastRestClient:
    """Minimal stdlib client for the Vast.ai REST endpoints Modefy uses.

    This deliberately avoids the third-party ``vastai`` package: its 0.2.x
    SDK wrapper is broken, and its 1.0.x package does not import on this
    host's Python 3.9 interpreter.
    """

    def __init__(self, api_key: str, base_url: str | None = None, timeout_s: float = 120.0):
        raw_base = (base_url or _env("VAST_URL", "https://console.vast.ai")).rstrip("/")
        self.base_url = raw_base if re.search(r"/api/v\d+$", raw_base) else f"{raw_base}/api/v0"
        self.api_key = api_key
        self.timeout_s = timeout_s

    def _request(
        self,
        method: str,
        path: str,
        query_args: dict[str, Any] | None = None,
        json_data: Any = None,
        api_version: str | None = None,
    ) -> Any:
        params = dict(query_args or {})
        params["api_key"] = self.api_key
        query = "&".join(
            f"{urllib.parse.quote_plus(str(key))}="
            f"{urllib.parse.quote_plus(value if isinstance(value, str) else json.dumps(value))}"
            for key, value in params.items()
        )
        base = self.base_url
        if api_version:
            base = re.sub(r"/api/v\d+$", f"/api/{api_version}", self.base_url)
        url = f"{base}{path}?{query}"
        data = json.dumps(json_data).encode("utf-8") if json_data is not None else None
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        delay = 0.15
        for attempt in range(3):
            request = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                    raw = response.read()  # type: ignore[attr-defined]
            except urllib.error.HTTPError as exc:
                body = ""
                try:
                    body = exc.read().decode("utf-8", errors="replace")
                except Exception:
                    pass
                if exc.code in {429, 502, 503, 504} and attempt < 2:
                    # Vast answers a rate limit with retry_after; respect it, or
                    # the next attempt is rejected for the same reason.
                    wait = delay
                    try:
                        retry_after = float(json.loads(body).get("retry_after"))
                    except Exception:
                        retry_after = 0.0
                    time.sleep(max(wait, retry_after * (attempt + 1)))
                    delay *= 1.5
                    continue
                detail = f": {body[:500]}" if body else ""
                raise RuntimeError(f"Vast.ai API {method} {path} failed ({exc.code}){detail}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                if attempt == 2:
                    raise RuntimeError(f"Vast.ai API {method} {path} failed: {exc}") from exc
                time.sleep(delay)
                delay *= 1.5
                continue
            if not raw:
                return {}
            try:
                return json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise RuntimeError(f"Vast.ai API {method} {path} returned invalid JSON") from exc
        raise RuntimeError(f"Vast.ai API {method} {path} failed after retries")

    def search_offers(self, query: Any = None) -> list[dict[str, Any]]:
        defaults = {
            "verified": {"eq": True},
            "external": {"eq": False},
            "rentable": {"eq": True},
            "rented": {"eq": False},
        }
        if isinstance(query, dict):
            payload: dict[str, Any] = {field: dict(ops) for field, ops in defaults.items()}
            payload.update(query)
        else:
            payload = _parse_offer_query(query or "", defaults)
        payload.setdefault("order", [["score", "desc"]])
        payload.setdefault("type", "on-demand")
        payload.setdefault("allocated_storage", 5.0)
        result = self._request("POST", "/bundles/", json_data=payload)
        offers = result.get("offers") if isinstance(result, dict) else None
        if not isinstance(offers, list):
            raise RuntimeError("Vast.ai offer search returned no offers list")
        return [offer for offer in offers if isinstance(offer, dict)]

    def create_instance(
        self,
        id: str | int | None = None,
        image: str | None = None,
        disk: float = 10,
        env: dict[str, str] | None = None,
        label: str | None = None,
        onstart_cmd: str | None = None,
        runtype: str | None = None,
    ) -> dict[str, Any]:
        if id is None:
            raise ValueError("Vast offer id is required")
        payload: dict[str, Any] = {
            "client_id": "me",
            "image": image,
            "env": env or {},
            "price": None,
            "disk": disk,
            "label": label,
            "extra": None,
            "onstart": onstart_cmd,
            "image_login": None,
            "python_utf8": False,
            "lang_utf8": False,
            "use_jupyter_lab": False,
            "jupyter_dir": None,
            "force": False,
            "cancel_unavail": False,
            "template_hash_id": None,
            "user": None,
        }
        if runtype:
            payload["runtype"] = runtype
        result = self._request("PUT", f"/asks/{id}/", json_data=payload)
        if not isinstance(result, dict):
            raise RuntimeError("Vast.ai create instance returned a non-object response")
        return result

    def show_instances(self) -> list[dict[str, Any]]:
        # Vast deprecated GET /api/v0/instances in favor of /api/v1/instances.
        result = self._request("GET", "/instances", query_args={"owner": "me"}, api_version="v1")
        rows = result.get("instances") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise RuntimeError("Vast.ai instances response contained no instances list")
        instances: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            item = dict(row)
            extra_env = item.get("extra_env")
            if isinstance(extra_env, list):
                converted: dict[str, Any] = {}
                for pair in extra_env:
                    if isinstance(pair, (list, tuple)) and len(pair) >= 2:
                        converted[str(pair[0])] = pair[1]
                item["extra_env"] = converted
            instances.append(item)
        return instances

    def destroy_instance(self, id: str | int | None = None) -> dict[str, Any]:
        if id is None:
            raise ValueError("Vast instance id is required")
        result = self._request("DELETE", f"/instances/{id}/", json_data={})
        return result if isinstance(result, dict) else {"result": result}


def _vast_client() -> VastRestClient:
    key = vast_api_key()
    if not key:
        raise RuntimeError("VAST_API_KEY is not set")
    return VastRestClient(api_key=key)


def _offer_dph_total(offer: Any) -> float:
    value = offer.get("dph_total") if isinstance(offer, dict) else getattr(offer, "dph_total", None)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float("inf")


def _gb10_offers(client: Any, query: dict[str, Any]) -> list[dict[str, Any]]:
    offers = client.search_offers(query=query)
    if isinstance(offers, dict):
        offers = offers.get("offers", offers.get("results", []))
    if not isinstance(offers, list):
        raise RuntimeError("Vast.ai offer search returned no offers list")
    return [
        offer for offer in offers
        if isinstance(offer, dict) and str(offer.get("gpu_name") or "").upper() == "GB10"
    ]


def _has_bandwidth(offer: dict[str, Any]) -> bool:
    """The 16.9 GB image (13 GB is one weights layer) must download fast.

    Two sm_120 hosts at ~500 Mbps retried that layer for 10-15 min and never
    finished the pull; an 11 Gbps host took seconds. The floor rejects slow hosts
    so a rental does not burn money on a pull that never completes.
    """
    floor = _int_env("HI3D_VAST_MIN_DOWN_MBPS", 1500)
    if floor <= 0:
        return True
    try:
        return float(offer.get("inet_down") or 0) >= floor
    except (TypeError, ValueError):
        return False


def _fast_enough_offers(offers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    fast = [o for o in offers if _has_bandwidth(o)]
    if fast:
        return fast
    # Never fail the rental outright: an operator who removes the floor or a
    # market with only slow hosts still gets an instance.
    return offers


def _search_offer_details(client: Any, emit: Emit | None) -> tuple[int | str, int | None]:
    extra_query = _env("HI3D_VAST_GPU_QUERY", "").strip()
    detail = extra_query or "gpu_name=GB10 num_gpus=1 cheapest"
    _emit(emit, "step", "Searching Vast.ai offers", detail)
    base: dict[str, Any] = {
        "verified": {"eq": True},
        "external": {"eq": False},
        "rentable": {"eq": True},
        "rented": {"eq": False},
    }
    if extra_query:
        try:
            base = _parse_offer_query(extra_query, base)
        except Exception:
            # Ignore malformed operator query; hard GB10/cheapest constraints below still apply.
            pass
    # Hard constraint: only GB10, single-GPU, cheapest by total $/hr.
    base["gpu_name"] = {"eq": "GB10"}
    base["num_gpus"] = {"eq": 1}
    base["order"] = [["dph_total", "asc"]]
    base["type"] = "on-demand"
    gb10_offers = _gb10_offers(client, base)
    if not gb10_offers:
        raise RuntimeError("No Vast.ai GB10 offers matched the required constraints")
    selected = min(_fast_enough_offers(gb10_offers), key=_offer_dph_total)
    offer_id = selected.get("id", selected.get("offer_id"))
    if offer_id is None:
        raise RuntimeError("Vast.ai GB10 offer missing id")
    machine_id = selected.get("machine_id")
    try:
        machine_id = int(machine_id) if machine_id is not None else None
    except (TypeError, ValueError):
        machine_id = None
    dph = selected.get("dph_total")
    _emit(
        emit,
        "step",
        "Selected Vast.ai GB10 offer",
        f"id={offer_id} machine={machine_id} dph_total={dph}",
    )
    return offer_id, machine_id


def _search_offer(client: Any, emit: Emit | None) -> int | str:
    return _search_offer_details(client, emit)[0]



def _instance_public_url(instance: dict[str, Any]) -> str | None:
    for key in ("public_url", "direct_url", "url"):
        value = instance.get(key)
        if isinstance(value, str) and value.startswith("http"):
            return value.rstrip("/")
    ports = instance.get("ports") or instance.get("port_mappings")
    ip = instance.get("public_ipaddr") or instance.get("public_ip") or instance.get("ssh_host")
    target_port = str(_int_env("HI3D_VAST_PORT", 8080))
    if isinstance(ports, dict) and ip:
        mapping = ports.get(f"{target_port}/tcp") or ports.get(target_port)
        host_port = None
        if isinstance(mapping, list) and mapping:
            first = mapping[0]
            if isinstance(first, dict):
                host_port = first.get("HostPort") or first.get("host_port")
            elif isinstance(first, (str, int)):
                host_port = first
        elif isinstance(mapping, dict):
            host_port = mapping.get("HostPort") or mapping.get("host_port")
        elif isinstance(mapping, (str, int)):
            host_port = mapping
        if host_port:
            return f"http://{ip}:{host_port}".rstrip("/")
    if ip and isinstance(ports, str):
        import re

        m = re.search(rf"{re.escape(target_port)}/tcp\s*->\s*(?:[0-9.]+|\[[^\]]+\]):(\d+)", ports)
        if m:
            return f"http://{ip}:{m.group(1)}"
    ssh_port = instance.get("ssh_port")
    if ip and ssh_port and not ports:
        return None
    return None


def _list_instances(client: Any) -> list[dict[str, Any]] | None:
    """The account's instances, or None when the listing itself failed."""
    try:
        instances = client.show_instances()
    except Exception:
        return None
    if isinstance(instances, dict):
        instances = instances.get("instances", instances.get("results"))
    if not isinstance(instances, list):
        return None
    return [item for item in instances if isinstance(item, dict)]


_VANISHED_STATUSES = {"exited", "destroyed", "stopped", "error", "offline"}


def _instance_status(instance: dict[str, Any]) -> str:
    return str(
        instance.get("actual_status") or instance.get("cur_state") or instance.get("status") or ""
    ).strip().lower()


def _image_ref(ref: str) -> tuple[str, str]:
    """Split an image reference into (repository, tag), ignoring a digest."""
    text = (ref or "").strip()
    if "@" in text:
        text = text.split("@", 1)[0]
    slash = text.rfind("/")
    colon = text.rfind(":")
    if colon > slash:
        return text[:colon].lower(), text[colon + 1 :].lower()
    return text.lower(), ""


def _instance_image(instance: dict[str, Any]) -> str:
    return str(instance.get("image_uuid") or instance.get("image") or "")


def _labelled_instance(instance: dict[str, Any]) -> bool:
    """True when this instance looks like one Modefy rented, from any earlier run.

    The label, not the local state file, is what survives a state wipe, a second
    checkout, or a restart: every instance `_create_instance` rents carries
    `HI3D_VAST_LABEL`. An instance running the configured image counts too, so a
    renamed label does not cause a second rental.
    """
    label = str(instance.get("label") or "").strip()
    if label and label == _env("HI3D_VAST_LABEL", "modefy-hi3d"):
        return True
    want_repo, want_tag = _image_ref(vast_image())
    have_repo, have_tag = _image_ref(_instance_image(instance))
    return bool(want_repo) and (want_repo, want_tag) == (have_repo, have_tag)


def _live_instances(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if _instance_status(row) not in _VANISHED_STATUSES]


def _adoptable_instances(rows: list[dict[str, Any]], tracked_id: str | int | None) -> list[dict[str, Any]]:
    """Modefy-owned instances, ordered ready-first, then newest, then the tracked one."""
    want_repo, want_tag = _image_ref(vast_image())

    def rank(row: dict[str, Any]) -> tuple[int, int, int, float]:
        status = _instance_status(row)
        ready = 0 if status == "running" else 1 if status == "loading" else 2
        if status == "running" and _instance_public_url(row):
            ready = 0
        same_image = (want_repo, want_tag) == _image_ref(_instance_image(row))
        is_tracked = str(row.get("id", row.get("instance_id"))) == str(tracked_id)
        try:
            started = float(row.get("start_date") or 0)
        except (TypeError, ValueError):
            started = 0.0
        return (ready, 0 if same_image else 1, 0 if is_tracked else 1, -started)

    owned = [row for row in _live_instances(rows) if _labelled_instance(row)]
    return sorted(owned, key=rank)


def _record_instance(
    state: VastState, instance: dict[str, Any], url: str | None, now: float
) -> VastState:
    try:
        created = float(instance.get("start_date") or 0) or state.created_at or now
    except (TypeError, ValueError):
        created = state.created_at or now
    adopted = VastState(
        instance_id=instance.get("id", instance.get("instance_id")),
        public_url=url,
        created_at=created,
        last_activity=now,
        in_use=True,
        image=_instance_image(instance) or state.image,
        offer_id=instance.get("bundle_id", state.offer_id),
        last_error=None,
    )
    save_state(adopted)
    return adopted


def _find_instance(client: Any, instance_id: str | int) -> dict[str, Any] | None:
    for item in _list_instances(client) or []:
        if str(item.get("id", item.get("instance_id"))) == str(instance_id):
            return item
    return None


def _vast_env(env: str, port: int, ssh_port: int = 2222) -> dict[str, str]:
    # The Vast REST API takes env as a dict: KEY=VALUE pairs plus port
    # mappings whose key is the docker "-p HOST:CONTAINER" string. Operator
    # HI3D_VAST_ENV still uses the docker CLI form ("-e K=V -p 80:80").
    result: dict[str, str] = {}
    tokens = env.split()
    i = 0
    while i < len(tokens):
        token = tokens[i]
        if token == "-p" and i + 1 < len(tokens):
            result[f"-p {tokens[i + 1]}"] = "1"
            i += 2
            continue
        if token == "-e" and i + 1 < len(tokens):
            key, _, value = tokens[i + 1].partition("=")
            if key:
                result[key] = value
            i += 2
            continue
        i += 1
    result.setdefault(f"-p {port}:{port}", "1")
    if ssh_port:
        # Expose SSH on the requested container port for direct access.
        result.setdefault(f"-p {ssh_port}:{ssh_port}", "1")
        # Also map container 22 to the same external port when possible via Vast's ssh flow;
        # the explicit mapping above ensures the port is requested.
        result.setdefault(f"-p 22:22", "1")
    # Reduce fragmentation during post-diffusion decode/export on GPU workers.
    result.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    return result


def _default_onstart_cmd(ssh_port: int) -> str:
    # Default: no onstart command. Custom onstart strings are passed through as-is via
    # HI3D_VAST_ONSTART_CMD; Vast's args-runtype executes onstart as an executable
    # token, so shell-script strings break container startup.
    _ = ssh_port
    return ""


def _create_instance(client: Any, emit: Emit | None) -> VastState:
    image = vast_image()
    if not image:
        raise RuntimeError("HI3D_VAST_IMAGE is not set")
    offer_id, _machine_id = _search_offer_details(client, emit)
    disk = float(_int_env("HI3D_VAST_DISK_GB", 80))
    port = _int_env("HI3D_VAST_PORT", 8080)
    ssh_port = _int_env("HI3D_VAST_SSH_PORT", 2222)
    env = _env("HI3D_VAST_ENV", "")
    onstart = _env("HI3D_VAST_ONSTART_CMD", "") or _default_onstart_cmd(ssh_port)
    label = _env("HI3D_VAST_LABEL", "modefy-hi3d")
    args: dict[str, Any] = {
        "id": offer_id,
        "image": image,
        "disk": disk,
        "label": label,
        "env": _vast_env(env, port, ssh_port=ssh_port),
        "onstart_cmd": onstart,
        "runtype": "args",
    }
    _emit(emit, "step", "Creating Vast.ai instance", f"offer={offer_id} image={image}")
    created = client.create_instance(**args)
    if isinstance(created, dict):
        instance_id = created.get("new_contract", created.get("id", created.get("instance_id")))
    else:
        instance_id = created
    if instance_id is None:
        raise RuntimeError(f"Vast.ai create_instance returned no instance id: {created!r}")
    now = time.time()
    state = VastState(
        instance_id=instance_id,
        public_url=None,
        created_at=now,
        last_activity=now,
        in_use=True,
        image=image,
        offer_id=offer_id,
        last_error=None,
    )
    save_state(state)
    return state


def _wait_for_url(client: Any, state: VastState, emit: Emit | None, timeout_s: int) -> str:
    deadline = time.time() + max(30, timeout_s)
    last_status = None
    seen = False
    while time.time() < deadline:
        rows = _list_instances(client)
        inst = None
        if rows is not None:
            inst = next(
                (row for row in rows if str(row.get("id", row.get("instance_id"))) == str(state.instance_id)),
                None,
            )
            if inst is None and seen:
                # It was there and now the listing no longer has it: the host or
                # Vast dropped it. Waiting would only burn the whole budget.
                raise RuntimeError(f"Vast.ai instance {state.instance_id} disappeared while starting")
        if inst:
            seen = True
            status = str(inst.get("actual_status") or inst.get("status") or inst.get("cur_state") or "")
            if status != last_status:
                _emit(emit, "step", "Vast instance status", status or "unknown")
                last_status = status
            if status in _VANISHED_STATUSES:
                raise RuntimeError(f"Vast.ai instance {state.instance_id} ended ({status})")
            url = _instance_public_url(inst)
            if url:
                state.public_url = url
                save_state(state)
                if _http_reachable(url):
                    _emit(emit, "step", "Hi3D Vast API reachable", url)
                    return url
        time.sleep(5)
    raise RuntimeError("Timed out waiting for Vast.ai Hi3D instance to become reachable")


def ensure_ready(emit: Emit | None = None, timeout_s: int | None = None) -> str:
    if timeout_s is None:
        timeout_s = start_timeout_seconds()
    static = static_url()
    if static:
        return static
    if not vast_api_key() or not vast_image():
        raise RuntimeError("Set HI3D_API_URL, or set VAST_API_KEY and HI3D_VAST_IMAGE for on-demand Vast.ai Hi3D")

    client = _vast_client()
    state = load_state()
    now = time.time()

    rows = _list_instances(client)
    if rows is None and state.instance_id is not None:
        # The listing failed, so nothing can be ruled out. Never rent blind: the
        # tracked instance may still be billing.
        _emit(emit, "warn", "Vast instance listing failed; assuming the tracked instance is still running", str(state.instance_id))
        url = state.public_url
        if url and _http_reachable(url):
            state.last_activity = now
            state.in_use = True
            save_state(state)
            return url
        raise RuntimeError(
            "Could not list Vast.ai instances, so a new rental cannot be ruled out. "
            "Retry once the API answers, or destroy the instance explicitly."
        )
    if state.instance_id is not None:
        stale_id = state.instance_id
        inst = next(
            (row for row in rows or [] if str(row.get("id", row.get("instance_id"))) == str(stale_id)),
            None,
        )
        if inst is None:
            # The instance is gone but our state file still names it. Rent a fresh
            # one instead of reusing a URL that will never answer again.
            _emit(emit, "warn", "Releasing Vast state for an instance that no longer exists", str(stale_id))
            state = clear_state()
        elif _instance_status(inst) not in _VANISHED_STATUSES:
            status = _instance_status(inst)
            url = state.public_url or _instance_public_url(inst)
            if url and _http_reachable(url):
                state.public_url = url
                state.last_activity = now
                state.in_use = True
                state.last_error = None
                save_state(state)
                return url
            if url and status in {"running", "loading"}:
                state.public_url = url
                state.last_activity = now
                state.in_use = True
                save_state(state)
                # Vast only publishes ports once the container is up, and the box
                # still warms Triton before /health answers, so a fresh instance
                # needs the whole startup budget. Declaring it broken early would
                # rent a second GPU while this one is still billing.
                try:
                    return _wait_for_url(client, state, emit, timeout_s)
                except Exception:
                    pass
            _emit(emit, "warn", "Existing Vast Hi3D instance unusable, creating a new one", str(stale_id))
        elif inst is not None:
            _emit(emit, "warn", "Vast Hi3D instance ended; renting a fresh one", str(stale_id))
    # The state file only knows about instances this checkout rented. Before renting,
    # ask Vast whether a Modefy instance is already running (another checkout, a
    # cleared state file, or a restart must not pay for a second GPU).
    if rows is None:
        raise RuntimeError(
            "Could not list Vast.ai instances, so a new rental cannot be ruled out. "
            "Retry once the API answers."
        )
    for candidate in _adoptable_instances(rows, state.instance_id):
        candidate_id = candidate.get("id", candidate.get("instance_id"))
        url = _instance_public_url(candidate)
        adopted = _record_instance(state, candidate, url, now)
        _emit(emit, "step", "Reusing a running Vast Hi3D instance", f"id={candidate_id} url={url or 'pending'}")
        if url and _http_reachable(url):
            return url
        try:
            return _wait_for_url(client, adopted, emit, timeout_s)
        except Exception as exc:
            _emit(emit, "warn", "Vast Hi3D instance did not answer; checking Vast before renting", str(exc))
            fresh = _list_instances(client)
            if fresh is None or any(
                str(row.get("id", row.get("instance_id"))) == str(candidate_id)
                and _instance_status(row) not in _VANISHED_STATUSES
                for row in fresh
            ):
                raise RuntimeError(
                    f"Modefy already has a Vast Hi3D instance ({candidate_id}) that is not answering. "
                    "Rent a second GPU only after destroying it: pipeline/vast_hi3d.py --destroy"
                )
            state = clear_state()

    state = _create_instance(client, emit)
    try:
        url = _wait_for_url(client, state, emit, timeout_s)
    except Exception as exc:
        # Keep the instance: it may answer moments later and a resume adopts it.
        # Drop in_use so the idle sweeper can reap it after HI3D_VAST_IDLE_SECONDS
        # instead of holding a GPU nobody uses for hours.
        state.in_use = False
        state.last_activity = time.time()
        state.last_error = str(exc)
        save_state(state)
        raise
    state.public_url = url
    state.last_activity = time.time()
    state.in_use = True
    state.last_error = None
    save_state(state)
    return url


def mark_active() -> VastState:
    state = load_state()
    state.in_use = True
    state.last_activity = time.time()
    save_state(state)
    return state


def mark_idle() -> VastState:
    state = load_state()
    state.in_use = False
    state.last_activity = time.time()
    save_state(state)
    return state


def destroy_current(emit: Emit | None = None) -> VastState:
    state = load_state()
    if state.instance_id is None:
        return clear_state()
    if not vast_api_key():
        _emit(emit, "warn", "VAST_API_KEY missing; clearing local Vast state only", str(state.instance_id))
        return clear_state()
    client = _vast_client()
    _emit(emit, "step", "Destroying Vast.ai Hi3D instance", str(state.instance_id))
    try:
        client.destroy_instance(id=state.instance_id)
    except Exception as exc:
        # An instance that Vast already forgot is not an error: drop the state.
        if "no_such_instance" in str(exc) or "not found" in str(exc).lower():
            _emit(emit, "warn", "Vast instance already gone; clearing state", str(state.instance_id))
            return clear_state()
        state.last_error = str(exc)
        save_state(state)
        raise
    return clear_state()


def sweep(emit: Emit | None = None) -> dict[str, Any]:
    state = load_state()
    if state.instance_id is None:
        return {"action": "none", "reason": "no-instance"}
    last = float(state.last_activity or state.created_at or 0)
    age = time.time() - last
    if state.in_use:
        stale_after = max(idle_seconds() * 6, 1800)
        if age < stale_after:
            return {"action": "none", "reason": "in-use", "instance_id": state.instance_id}
        _emit(emit, "warn", "Clearing stale in-use Hi3D Vast state", str(state.instance_id))
        state.in_use = False
        save_state(state)
    if age < idle_seconds():
        return {"action": "none", "reason": "idle-wait", "idle_seconds": age, "instance_id": state.instance_id}
    destroy_current(emit)
    return {"action": "destroyed", "instance_id": state.instance_id, "idle_seconds": age}


def status_payload() -> dict[str, Any]:
    state = load_state()
    return {
        "configured": configured(),
        "static_url": static_url() or None,
        "vast_configured": bool(vast_api_key() and vast_image()),
        "idle_seconds": idle_seconds(),
        "state": asdict(state),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Modefy Hi3D Vast.ai lifecycle manager")
    parser.add_argument("--ensure", action="store_true", help="Ensure a Hi3D Vast instance is ready and print its URL")
    parser.add_argument("--sweep", action="store_true", help="Destroy the instance if idle past timeout")
    parser.add_argument("--mark-active", action="store_true")
    parser.add_argument("--mark-idle", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--destroy", action="store_true")
    parser.add_argument("--timeout-s", type=int, default=start_timeout_seconds())
    args = parser.parse_args(argv)

    if args.mark_active:
        print(json.dumps(asdict(mark_active())))
        return 0
    if args.mark_idle:
        print(json.dumps(asdict(mark_idle())))
        return 0
    if args.sweep:
        print(json.dumps(sweep()))
        return 0
    if args.status:
        print(json.dumps(status_payload()))
        return 0
    if args.destroy:
        print(json.dumps(asdict(destroy_current())))
        return 0
    if args.ensure:
        print(ensure_ready(timeout_s=args.timeout_s))
        return 0
    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
