#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Optional

from gpu_manager import (
    VastState,
    best_effort_serialized,
    clear_state,
    list_actions,
    load_state,
    record_action,
    save_state,
    serialized,
    state_path,
)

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


def _setting(name: str) -> str:
    """A value the server saved in its settings store (MODEFY_DATA/settings.json).

    The server applies saved settings only to its own process env; the GPU daemon
    and one-off scripts run separately, so they read the store directly.
    """
    data_dir = _env("MODEFY_DATA", "/var/lib/modefy")
    try:
        with open(os.path.join(data_dir, "settings.json"), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return ""
    value = data.get(name) if isinstance(data, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _conf(name: str) -> str:
    """The saved setting (it wins, as in the server), else the environment."""
    return _setting(name) or _env(name, "")


def static_url() -> str:
    return _env("HI3D_API_URL", "").rstrip("/")


def vast_api_key() -> str:
    return _conf("VAST_API_KEY").strip()


GPU_CHOICES = ("gb10", "5090d")
# Vast lists the 5090D class as "RTX 5090" (there is no separate 5090D offer name),
# so both cards match that prefix. The sm120 image supports either.
GPU_PROFILES: dict[str, dict[str, Any]] = {
    "gb10": {"label": "GB10", "gpu_name": "GB10", "dph": 0.31},
    "5090d": {"label": "RTX 5090D", "gpu_name": "RTX 5090", "dph": 0.54},
}
DEFAULT_5090D_IMAGE = "ghcr.io/defyracks-hue/modefy-hi3d:sm120"


def gpu_choice() -> str:
    raw = _env("HI3D_VAST_GPU", "gb10").strip().lower()
    return "5090d" if raw in {"5090d", "5090", "rtx5090", "rtx 5090", "sm120"} else "gb10"


def gpu_profile(choice: str | None = None) -> dict[str, Any]:
    return GPU_PROFILES[choice or gpu_choice()]


def gpu_label(choice: str | None = None) -> str:
    return str(gpu_profile(choice)["label"])


def gpu_market_name(choice: str | None = None) -> str:
    return str(gpu_profile(choice)["gpu_name"])


def _retag(ref: str, tag: str) -> str:
    text = (ref or "").split("@", 1)[0]
    slash = text.rfind("/")
    colon = text.rfind(":")
    repo = text[:colon] if colon > slash else text
    return f"{repo}:{tag}" if repo else ""


def vast_image(choice: str | None = None) -> str:
    """The image for a GPU profile: the saved setting, env, or the sm120 sibling.

    The base image is the GB10 (arm64) one; the 5090D profile reuses its repo
    with the sm120 tag unless an explicit 5090D image is configured.
    """
    choice = choice or gpu_choice()
    if choice == "5090d":
        explicit = _conf("HI3D_VAST_IMAGE_5090D")
        if explicit:
            return explicit
        return _retag(_conf("HI3D_VAST_IMAGE"), "sm120") or DEFAULT_5090D_IMAGE
    return _conf("HI3D_VAST_IMAGE")


def idle_seconds() -> int:
    return max(30, _int_env("HI3D_VAST_IDLE_SECONDS", 300))


def stop_after_seconds() -> float:
    """How long the instance may sit idle before it is stopped.

    This is the only place a running instance should give the GPU back. It falls
    back to the legacy ``HI3D_VAST_IDLE_SECONDS`` knob so an operator who tuned
    that keeps the same grace window.
    """
    raw = os.environ.get("HI3D_VAST_STOP_AFTER_S")
    if raw is None or raw.strip() == "":
        return float(idle_seconds())
    try:
        return max(0.0, float(raw))
    except ValueError:
        return float(idle_seconds())


def keep_stopped_seconds() -> float:
    """How long a stopped instance keeps its disk before it is destroyed.

    A stopped instance still bills storage, but its disk holds the 16.9 GB image
    and the Triton cache, so a restart skips the ~11 min pull. Destroying it
    trades that storage charge for a full cold start.
    """
    raw = os.environ.get("HI3D_VAST_KEEP_STOPPED_S")
    if raw is None or raw.strip() == "":
        return 86400.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 86400.0


def lease_max_seconds() -> float:
    """Hard cap on a job lease, so a reused pid cannot pin the GPU forever."""
    raw = os.environ.get("HI3D_VAST_LEASE_MAX_S")
    if raw is None or raw.strip() == "":
        return 21600.0
    try:
        return max(300.0, float(raw))
    except ValueError:
        return 21600.0


def start_timeout_seconds() -> int:
    """How long a rental may take to pull its image and answer /health.

    Measured on a fresh GB10: the 16.9 GB image pulled for ~11 min, the container
    then started and warmed Triton for ~8 min, so /health first answered at ~20 min.
    The old 900 s budget both failed that job and left the rental billing.
    """
    return max(60, _int_env("HI3D_VAST_START_TIMEOUT_S", 1800))


def configured() -> bool:
    return bool(static_url() or (vast_api_key() and vast_image()))


def tunnel_enabled() -> bool:
    """Reach the API over an SSH tunnel instead of a published port.

    Off by default: a tunnel that fails to come up would fail every rental, and
    the bearer token already closes the API. When on, the API port is not
    published at all and the container binds 127.0.0.1, so SSH is the only way in.
    """
    return os.environ.get("HI3D_VAST_TUNNEL", "").strip().lower() in {"1", "true", "yes", "on"}


def tunnel_port() -> int:
    return _int_env("HI3D_VAST_TUNNEL_PORT", 18080)


def ssh_key_path() -> str:
    return _env("HI3D_VAST_SSH_KEY", os.path.expanduser("~/.ssh/id_ed25519"))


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

    def set_instance_state(self, id: str | int | None = None, new_state: str = "stopped") -> dict[str, Any]:
        """Stop or start a contract without destroying it.

        A stopped instance keeps its disk, so the pulled image and the Triton
        cache survive and the next start skips the ~11 min image pull. Only the
        GPU charge ends; storage keeps billing.
        """
        if id is None:
            raise ValueError("Vast instance id is required")
        if new_state not in {"stopped", "running"}:
            raise ValueError(f"Unsupported Vast instance state: {new_state!r}")
        result = self._request("PUT", f"/instances/{id}/", json_data={"state": new_state})
        return result if isinstance(result, dict) else {"result": result}

    def update_instance_template(
        self,
        id: str | int | None = None,
        image: str | None = None,
        env: dict[str, str] | None = None,
        onstart: str | None = None,
        args: str | None = None,
    ) -> dict[str, Any]:
        """Rewrite a stopped contract's template so its next start uses these values.

        The container reads HI3D_API_TOKEN from this env at start, which is the
        only point where a stale token or a rebuilt image can be corrected
        without destroying the instance and re-pulling the image.
        """
        if id is None:
            raise ValueError("Vast instance id is required")
        payload: dict[str, Any] = {"id": id}
        if image:
            payload["image"] = image
        if env is not None:
            payload["env"] = env
        if onstart is not None:
            payload["onstart"] = onstart
        if args is not None:
            payload["args"] = args
        result = self._request("PUT", f"/instances/update_template/{id}/", json_data=payload)
        return result if isinstance(result, dict) else {"result": result}


    def recycle_instance(self, id: str | int | None = None) -> dict[str, Any]:
        """Recreate the container from the contract's current template.

        A plain stop/start resumes the existing container, so a changed image or
        HI3D_API_TOKEN would not take effect. Recycling re-creates the container
        (same contract, same disk, GPU priority kept) and the new env is applied.
        """
        if id is None:
            raise ValueError("Vast instance id is required")
        result = self._request("PUT", f"/instances/recycle/{id}/", json_data={})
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


def _gpu_name_matches(offer: dict[str, Any], choice: str | None = None) -> bool:
    name = str(offer.get("gpu_name") or "").upper()
    if (choice or gpu_choice()) == "5090d":
        return name.startswith("RTX 5090")
    return name == "GB10"


def _gpu_offers(client: Any, query: dict[str, Any], choice: str | None = None) -> list[dict[str, Any]]:
    offers = client.search_offers(query=query)
    if isinstance(offers, dict):
        offers = offers.get("offers", offers.get("results", []))
    if not isinstance(offers, list):
        raise RuntimeError("Vast.ai offer search returned no offers list")
    return [offer for offer in offers if isinstance(offer, dict) and _gpu_name_matches(offer, choice)]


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


def _has_disk(offer: dict[str, Any], need_gb: float) -> bool:
    """Can this offer allocate the disk the image needs?

    The sm120 image is 16.9 GB compressed with one 13 GB layer, and docker needs
    room to unpack it. Vast advertises the largest disk an offer can allocate in
    ``disk_space``; renting a ~40 GB host for an 80 GB request silently clamps the
    contract, the pull never produces a container (docker then answers
    "No such container") and the instance sits in 'loading' until the timeout.
    """
    value = offer.get("disk_space")
    if value is None:
        return True
    try:
        return float(value) >= float(need_gb) - 1e-6
    except (TypeError, ValueError):
        return False


def _roomy_enough_offers(offers: list[dict[str, Any]], need_gb: float) -> list[dict[str, Any]]:
    if not any(o.get("disk_space") is not None for o in offers):
        return offers
    return [o for o in offers if _has_disk(o, need_gb)]


def _select_offer(client: Any, emit: Emit | None = None, choice: str | None = None) -> dict[str, Any]:
    choice = choice or gpu_choice()
    market = gpu_market_name(choice)
    label = gpu_label(choice)
    extra_query = _env("HI3D_VAST_GPU_QUERY", "").strip()
    detail = extra_query or f"gpu_name={market} num_gpus=1 cheapest"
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
            # Ignore malformed operator query; the hard GPU/cheapest constraints below still apply.
            pass
    base["gpu_name"] = {"eq": market}
    base["num_gpus"] = {"eq": 1}
    base["order"] = [["dph_total", "asc"]]
    base["type"] = "on-demand"
    disk_gb = float(_int_env("HI3D_VAST_DISK_GB", 80))
    base["disk_space"] = {"gte": disk_gb}
    offers = _gpu_offers(client, base, choice)
    if not offers:
        raise RuntimeError(f"No Vast.ai {label} offers matched the required constraints")
    roomy = _roomy_enough_offers(offers, disk_gb)
    if not roomy:
        raise RuntimeError(
            f"No Vast.ai {label} offers with at least {disk_gb:g} GB of disk; "
            "the 16.9 GB image cannot be pulled without it"
        )
    selected = min(_fast_enough_offers(roomy), key=_offer_dph_total)
    if selected.get("id", selected.get("offer_id")) is None:
        raise RuntimeError(f"Vast.ai {label} offer missing id")
    return selected


def _search_offer_details(client: Any, emit: Emit | None) -> tuple[int | str, int | None]:
    choice = gpu_choice()
    selected = _select_offer(client, emit, choice)
    offer_id = selected.get("id", selected.get("offer_id"))
    machine_id = selected.get("machine_id")
    try:
        machine_id = int(machine_id) if machine_id is not None else None
    except (TypeError, ValueError):
        machine_id = None
    dph = selected.get("dph_total")
    _emit(
        emit,
        "step",
        f"Selected Vast.ai {gpu_label(choice)} offer",
        f"id={offer_id} machine={machine_id} dph_total={dph}",
    )
    return offer_id, machine_id


def _search_offer(client: Any, emit: Emit | None) -> int | str:
    return _search_offer_details(client, emit)[0]


def _estimate_dph(choice: str) -> float:
    raw = os.environ.get(f"HI3D_{choice.upper()}_DPH_ESTIMATE")
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return float(GPU_PROFILES[choice]["dph"])


def gpu_option_estimates(client: Any = None) -> dict[str, Any]:
    """Per-GPU label, image and cheapest usable $/h, for the submit form."""
    out: dict[str, Any] = {}
    for choice in GPU_CHOICES:
        entry: dict[str, Any] = {
            "label": gpu_label(choice),
            "gpuName": gpu_market_name(choice),
            "image": vast_image(choice),
            "dph": round(_estimate_dph(choice), 3),
            "live": False,
        }
        try:
            offer = _select_offer(client or _vast_client(), None, choice)
            entry["dph"] = round(_offer_dph_total(offer), 3)
            entry["live"] = True
            entry["marketGpuName"] = offer.get("gpu_name")
            entry["inetDown"] = offer.get("inet_down")
        except Exception as exc:
            entry["error"] = str(exc)[:200]
        out[choice] = entry
    return out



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


# A stopped contract is not a lost one: Vast keeps the disk and starts it again on
# request, so 'stopped' and 'exited' must be treated as paused, never as gone.
# Only these cannot be brought back, and they still bill storage.
_DEAD_STATUSES = {"destroyed", "error", "offline", "unknown"}
_PAUSED_STATUSES = {"stopped", "exited"}
# Only a destroyed contract is truly gone. A stopped/exited one still exists,
# bills storage and can be started, so it must never be read as "vanished".
_GONE_STATUSES = {"destroyed"}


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


def _instance_env_token(instance: dict[str, Any]) -> str | None:
    """The API token configured on the contract's container template.

    Vast reports the docker env back in the listing, so a wiped state file does
    not lock us out of an instance that is already paid for. It is the template
    config, not a read of the live process: start_current rewrites it with the
    tracked token and re-creates the container when that token changed, so the
    running server and this value agree.
    """
    env = instance.get("extra_env")
    if isinstance(env, list):
        env = {str(pair[0]): pair[1] for pair in env if isinstance(pair, (list, tuple)) and len(pair) >= 2}
    if isinstance(env, dict):
        value = env.get("HI3D_API_TOKEN")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _instance_env(instance: dict[str, Any]) -> dict[str, str]:
    env = instance.get("extra_env")
    if isinstance(env, list):
        env = {
            str(pair[0]): pair[1]
            for pair in env
            if isinstance(pair, (list, tuple)) and len(pair) >= 2
        }
    if not isinstance(env, dict):
        return {}
    return {str(key): str(value) for key, value in env.items()}


def _env_drift(instance: dict[str, Any], desired: dict[str, str]) -> bool:
    """Is anything Modefy manages missing or different in the contract's env?

    Extra keys are ignored (Vast adds CONTAINER_RUNTIME and may add more), so a
    stable config never causes a spurious container re-create.
    """
    have = _instance_env(instance)
    return any(have.get(str(key)) != str(value) for key, value in desired.items())


def instance_env_drift(instance: dict[str, Any], token: str) -> bool:
    """True when an operator env change (or token) must be written before start."""
    return _env_drift(instance, instance_template_env(token))


def _host_port(instance: dict[str, Any], container_port: int) -> int | None:
    ports = instance.get("ports") or {}
    if not isinstance(ports, dict):
        return None
    mapping = ports.get(f"{container_port}/tcp") or ports.get(str(container_port))
    if isinstance(mapping, list) and mapping:
        first = mapping[0]
        mapping = (first.get("HostPort") or first.get("host_port")) if isinstance(first, dict) else first
    elif isinstance(mapping, dict):
        mapping = mapping.get("HostPort") or mapping.get("host_port")
    try:
        return int(mapping) if mapping is not None else None
    except (TypeError, ValueError):
        return None


def _port_open(port: int, host: str = "127.0.0.1", timeout_s: float = 1.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def _stop_tunnel(state: VastState) -> None:
    if state.tunnel_pid:
        try:
            os.kill(int(state.tunnel_pid), 15)
        except OSError:
            pass
    state.tunnel_pid = None
    state.tunnel_port = None


def _ensure_tunnel(state: VastState, instance: dict[str, Any], emit: Emit | None = None) -> str:
    """Keep an ``ssh -L`` forward to the container's loopback API alive.

    In tunnel mode the API is never published, so this is the only path to it,
    and it carries the traffic encrypted.
    """
    port = int(state.tunnel_port or tunnel_port())
    if state.tunnel_pid and _pid_alive(int(state.tunnel_pid)) and _port_open(port):
        return f"http://127.0.0.1:{port}"
    _stop_tunnel(state)
    ip = instance.get("public_ipaddr") or instance.get("public_ip")
    ssh_port = _host_port(instance, 22)
    key = ssh_key_path()
    if not ip or not ssh_port:
        raise RuntimeError("Cannot tunnel: the instance has no SSH address yet")
    if not os.path.exists(key):
        raise RuntimeError(f"Cannot tunnel: SSH key {key} is missing")
    log = state_path().parent / "vast-tunnel.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    handle = open(log, "ab")
    proc = subprocess.Popen(
        [
            "ssh", "-N",
            "-L", f"127.0.0.1:{port}:127.0.0.1:8080",
            "-p", str(ssh_port),
            "-i", key,
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=30",
            f"root@{ip}",
        ],
        stdout=handle,
        stderr=handle,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.time() + 90
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"SSH tunnel exited early; see {log}")
        if _port_open(port):
            state.tunnel_pid = proc.pid
            state.tunnel_port = port
            save_state(state)
            _emit(emit, "step", "SSH tunnel to the Hi3D API is up", f"127.0.0.1:{port}")
            return f"http://127.0.0.1:{port}"
        time.sleep(1)
    proc.terminate()
    raise RuntimeError(f"SSH tunnel did not come up; see {log}")


def _instance_profile_matches(instance: dict[str, Any], choice: str | None = None) -> bool:
    """Does this instance run the image (or GPU) a job for ``choice`` needs?"""
    choice = choice or gpu_choice()
    want = _image_ref(vast_image(choice))
    have = _image_ref(_instance_image(instance))
    if want[0] and want == have:
        return True
    if want[0] and have[0]:
        # Same profile, different configured image: a rebuilt tag must replace
        # the instance, or the GPU keeps running the old code forever.
        return False
    gpu = str(instance.get("gpu_name") or "").strip()
    if gpu:
        return _gpu_name_matches({"gpu_name": gpu}, choice)
    # No GPU name: a known but different image is the other profile. Only a
    # completely unknown instance is trusted on its Modefy label.
    return not have[0]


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
    have_repo, have_tag = _image_ref(_instance_image(instance))
    for choice in GPU_CHOICES:
        want_repo, want_tag = _image_ref(vast_image(choice))
        if want_repo and (want_repo, want_tag) == (have_repo, have_tag):
            return True
    return False


def _live_instances(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Instances that can serve now or after a start, so paused ones count."""
    return [row for row in rows if _instance_status(row) not in _DEAD_STATUSES]


def _adoptable_instances(
    rows: list[dict[str, Any]], tracked_id: str | int | None, choice: str | None = None
) -> list[dict[str, Any]]:
    """Modefy-owned instances, ordered ready-first, then newest, then the tracked one.

    ``choice`` limits adoption to one GPU profile; the sweeper passes none so it
    still reconciles an instance of either profile.
    """
    want_repo, want_tag = _image_ref(vast_image(choice) if choice else vast_image())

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

    owned = [
        row for row in _live_instances(rows)
        if _labelled_instance(row) and (choice is None or _instance_profile_matches(row, choice))
    ]
    return sorted(owned, key=rank)


def _record_instance(
    state: VastState,
    instance: dict[str, Any],
    url: str | None,
    now: float,
    in_use: bool = True,
) -> VastState:
    try:
        created = float(instance.get("start_date") or 0) or state.created_at or now
    except (TypeError, ValueError):
        created = state.created_at or now
    paused = _instance_status(instance) in _PAUSED_STATUSES
    same_instance = str(instance.get("id", instance.get("instance_id"))) == str(state.instance_id)
    adopted = VastState(
        instance_id=instance.get("id", instance.get("instance_id")),
        public_url=url,
        created_at=created,
        last_activity=now,
        in_use=in_use and not paused,
        image=_instance_image(instance) or state.image,
        offer_id=instance.get("bundle_id", state.offer_id),
        last_error=None,
        # Adopting an instance that was already stopped must not restart its
        # keep-warm clock, or the disk would be held for another full TTL.
        stopped_at=now if paused else None,
        leases=dict(state.leases or {}),
        # A token belongs to one instance; never carry another contract's token.
        api_token=_instance_env_token(instance) or (state.api_token if same_instance else None),
    )
    save_state(adopted)
    return adopted


def _find_instance(client: Any, instance_id: str | int) -> dict[str, Any] | None:
    for item in _list_instances(client) or []:
        if str(item.get("id", item.get("instance_id"))) == str(instance_id):
            return item
    return None


def _vast_env(env: str, port: int, ssh_port: int = 2222, token: str = "", publish_api: bool | None = None) -> dict[str, str]:
    if publish_api is None:
        publish_api = not tunnel_enabled()
    # The Vast REST API takes env as a dict: KEY=VALUE pairs plus port
    # mappings whose key is the docker "-p HOST:CONTAINER" string. Operator
    # HI3D_VAST_ENV still uses the docker CLI form ("-e K=V -p 80:80").
    result: dict[str, str] = {}
    parts = env.split()
    i = 0
    while i < len(parts):
        # Never name this loop variable ``token``: it used to shadow the API
        # token parameter, so a non-empty HI3D_VAST_ENV shipped HI3D_API_TOKEN
        # as its last word ("-e") and every job then got a 401.
        part = parts[i]
        if part == "-p" and i + 1 < len(parts):
            result[f"-p {parts[i + 1]}"] = "1"
            i += 2
            continue
        if part == "-e" and i + 1 < len(parts):
            key, _, value = parts[i + 1].partition("=")
            if key:
                result[key] = value
            i += 2
            continue
        i += 1
    if publish_api:
        result.setdefault(f"-p {port}:{port}", "1")
    else:
        # Tunnel-only: nothing outside the box may reach the API, so it binds
        # loopback and the port is not published at all.
        result.setdefault("HI3D_HOST", "127.0.0.1")
    if token:
        # The GPU server rejects every request without this, so publishing a
        # port is no longer an open door.
        result.setdefault("HI3D_API_TOKEN", token)
    if ssh_port:
        # Expose SSH on the requested container port for direct access.
        result.setdefault(f"-p {ssh_port}:{ssh_port}", "1")
        # Also map container 22 to the same external port when possible via Vast's ssh flow;
        # the explicit mapping above ensures the port is requested.
        result.setdefault(f"-p 22:22", "1")
    # Reduce fragmentation during post-diffusion decode/export on GPU workers.
    result.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
    return result


def instance_template_env(token: str) -> dict[str, str]:
    """The docker env a Modefy GPU container must start with, token included."""
    return _vast_env(
        _env("HI3D_VAST_ENV", ""),
        _int_env("HI3D_VAST_PORT", 8080),
        ssh_port=_int_env("HI3D_VAST_SSH_PORT", 2222),
        token=token,
        publish_api=not tunnel_enabled(),
    )


def _instance_onstart() -> str:
    return _env("HI3D_VAST_ONSTART_CMD", "") or _default_onstart_cmd(_int_env("HI3D_VAST_SSH_PORT", 2222))


def apply_instance_template(
    client: Any,
    instance_id: str | int,
    token: str,
    image: str,
    emit: Emit | None = None,
) -> None:
    """Bind a stopped instance's next container start to ``token`` (and ``image``).

    Vast rewrites the contract's template here, so the container comes up with
    exactly the token Modefy will send. Doing this before the start is what keeps
    a stop/start, a state wipe and a rebuilt image from desynchronising the two
    sides. Vast rejects a template update without an image, so the current (or
    desired) image is always sent even when only the token changed.
    """
    if not image:
        raise ValueError("an image is required to rewrite a GPU instance template")
    _emit(emit, "step", "Applying the GPU API token before start", f"id={instance_id}")
    try:
        client.update_instance_template(
            id=instance_id,
            image=image,
            env=instance_template_env(token),
            onstart=_instance_onstart(),
        )
    except Exception as exc:
        record_action("template", instance_id=instance_id, status="error", detail=str(exc)[:300])
        raise
    record_action("template", instance_id=instance_id, detail=image)


def _align_instance(client: Any, state: VastState, inst: dict[str, Any], emit: Emit | None) -> tuple[VastState, bool]:
    """Reconcile a tracked instance's token/image before it is started.

    The tracked token is authoritative. If the contract's config still carries
    another one, or the configured image changed, the template is rewritten and
    ``True`` is returned so the caller recycles the container: a plain start
    resumes the old container and would keep the old token/image alive. A failed
    token rewrite falls back to the container's own token (the only one that can
    authenticate), but a failed image switch is raised: starting the old image
    would silently run stale code.
    """
    instance_id = inst.get("id", inst.get("instance_id")) or state.instance_id
    env_token = _instance_env_token(inst)
    token = state.api_token or env_token or secrets.token_urlsafe(32)
    want_image = vast_image()
    have_image = _instance_image(inst)
    image_changed = bool(
        want_image and have_image and _image_ref(want_image) != _image_ref(have_image)
    )
    token_changed = token != env_token
    env_changed = _env_drift(inst, instance_template_env(token))
    if not image_changed and not token_changed and not env_changed:
        if state.api_token != token:
            state.api_token = token
            save_state(state)
        return state, False
    try:
        apply_instance_template(
            client,
            instance_id,
            token,
            image=want_image or have_image,
            emit=emit,
        )
    except Exception as exc:
        if image_changed:
            raise RuntimeError(
                f"Could not switch Vast instance {instance_id} to {want_image}: {exc}"
            ) from exc
        if env_token:
            # Following the container's token is the only way to authenticate
            # when the template cannot be rewritten; re-creating it would not
            # change anything.
            _emit(emit, "warn", "Could not re-apply the GPU configuration; using the container's token", str(exc))
            token = env_token
            state.api_token = token
            save_state(state)
            return state, False
        raise RuntimeError(
            f"Vast instance {instance_id} has no API token and could not be given one: {exc}"
        ) from exc
    state.api_token = token
    if want_image:
        state.image = want_image
    save_state(state)
    return state, True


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
    token = secrets.token_urlsafe(32)
    args: dict[str, Any] = {
        "id": offer_id,
        "image": image,
        "disk": disk,
        "label": label,
        "env": _vast_env(env, port, ssh_port=ssh_port, token=token, publish_api=not tunnel_enabled()),
        "onstart_cmd": onstart,
        "runtype": "args",
    }
    _emit(emit, "step", "Creating Vast.ai instance", f"offer={offer_id} image={image}")
    try:
        created = client.create_instance(**args)
    except Exception as exc:
        record_action("rent", status="error", detail=str(exc)[:300])
        raise
    if isinstance(created, dict):
        instance_id = created.get("new_contract", created.get("id", created.get("instance_id")))
    else:
        instance_id = created
    if instance_id is None:
        record_action("rent", status="error", detail="no instance id returned")
        raise RuntimeError(f"Vast.ai create_instance returned no instance id: {created!r}")
    record_action("rent", instance_id=instance_id, detail=f"offer={offer_id} image={image}")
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
        api_token=token,
    )
    save_state(state)
    return state


def _wait_for_url(
    client: Any,
    state: VastState,
    emit: Emit | None,
    timeout_s: int,
    ensure_running: bool = False,
) -> str:
    started_at = time.time()
    deadline = started_at + max(30, timeout_s)
    last_status = None
    seen = False
    paused_since: float | None = None
    bad_since: float | None = None
    last_nudge = started_at
    while time.time() < deadline:
        now = time.time()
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
            if status in _GONE_STATUSES:
                raise RuntimeError(f"Vast.ai instance {state.instance_id} ended ({status})")
            if status in {"error", "offline", "unknown"}:
                # A starting instance can briefly report an unreliable host; do not
                # turn the first poll into a new rental.
                bad_since = bad_since or now
                if now - bad_since > 90:
                    raise RuntimeError(f"Vast.ai instance {state.instance_id} is not starting ({status})")
            else:
                bad_since = None
            if status in _PAUSED_STATUSES:
                # A just-requested start still reports the old state for a poll or
                # two. Wait for the transition instead of declaring the instance
                # dead (that used to delete and re-rent a perfectly good contract).
                paused_since = paused_since or now
                paused_limit = 300 if ensure_running else 60
                if now - paused_since > paused_limit:
                    raise RuntimeError(
                        f"Vast.ai instance {state.instance_id} did not start ({status})"
                    )
                if ensure_running and now - last_nudge > 30:
                    _emit(emit, "step", "Vast instance still paused; requesting start", status)
                    try:
                        client.set_instance_state(id=state.instance_id, new_state="running")
                    except Exception as exc:
                        _emit(emit, "warn", "Could not request the start again", str(exc))
                    last_nudge = now
            else:
                paused_since = None
            if tunnel_enabled():
                try:
                    url = _ensure_tunnel(state, inst, emit)
                except Exception as exc:
                    _emit(emit, "warn", "SSH tunnel not ready", str(exc))
                    url = None
            else:
                url = _instance_public_url(inst)
            if url:
                state.public_url = url
                save_state(state)
                if _http_reachable(url):
                    _emit(emit, "step", "Hi3D Vast API reachable", url)
                    return url
        time.sleep(5)
    raise RuntimeError("Timed out waiting for Vast.ai Hi3D instance to become reachable")


def _restart_stopped(client: Any, state: VastState, emit: Emit | None, timeout_s: int) -> str:
    """Recover a stopped contract whose start did not take, without renting anew.

    Re-creating the container keeps the same contract and its warm disk; only the
    image is pulled again. Destroying and renting a new instance is the last
    resort, not the first response to a slow start.
    """
    _emit(emit, "step", "Recreating the stopped Vast Hi3D container", str(state.instance_id))
    try:
        client.recycle_instance(id=state.instance_id)
    except Exception as exc:
        record_action("recycle", instance_id=state.instance_id, status="error", detail=str(exc)[:300])
        raise
    record_action("recycle", instance_id=state.instance_id)
    try:
        client.set_instance_state(id=state.instance_id, new_state="running")
    except Exception as exc:
        _emit(emit, "warn", "Recycle already starting the instance", str(exc))
    return _wait_for_url(client, state, emit, timeout_s, ensure_running=True)


@serialized
def ensure_ready(emit: Emit | None = None, timeout_s: int | None = None) -> str:
    if timeout_s is None:
        timeout_s = start_timeout_seconds()
    static = static_url()
    if static:
        return static
    choice = gpu_choice()
    if not vast_api_key() or not vast_image(choice):
        raise RuntimeError(
            "Set HI3D_API_URL, or set VAST_API_KEY and HI3D_VAST_IMAGE for on-demand Vast.ai Hi3D"
        )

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
        if inst is not None:
            # A running container's env is the only token that can authenticate,
            # so follow it. A stopped one is aligned to the tracked token by
            # start_current before it is woken.
            env_token = _instance_env_token(inst)
            if (
                env_token
                and _instance_status(inst) not in _PAUSED_STATUSES
                and env_token != state.api_token
            ):
                state.api_token = env_token
                save_state(state)
        if inst is None:
            # The instance is gone but our state file still names it. Rent a fresh
            # one instead of reusing a URL that will never answer again.
            _emit(emit, "warn", "Releasing Vast state for an instance that no longer exists", str(stale_id))
            state = clear_state()
        elif not _instance_profile_matches(inst, choice):
            leases = live_leases(state, now)
            if leases:
                raise RuntimeError(
                    f"Vast Hi3D instance {stale_id} is serving job(s) {', '.join(sorted(leases))}; "
                    f"cannot switch to {gpu_label(choice)}"
                )
            if _gpu_name_matches(inst, choice):
                # Same machine, new image: recreate the container from the new
                # template so the contract (and its token) survives the switch.
                _emit(emit, "step", f"Recreating Vast Hi3D for {gpu_label(choice)}", f"image change on {stale_id}")
                return start_current(emit, timeout_s)
            _emit(emit, "step", f"Switching Vast Hi3D GPU to {gpu_label(choice)}", f"destroying {stale_id}")
            destroy_current(emit)
            state = load_state()
            rows = _list_instances(client) or []
        elif _instance_status(inst) in _PAUSED_STATUSES:
            # A stopped instance is the cheap path: its disk already holds the
            # image and the Triton cache, so starting it skips the ~11 min pull a
            # fresh rental pays.
            _emit(emit, "step", "Waking the stopped Vast Hi3D instance", str(stale_id))
            try:
                return start_current(emit, timeout_s)
            except Exception as exc:
                _emit(emit, "warn", "Stopped instance did not start; recreating its container", str(exc))
                state = load_state()
                try:
                    url = _restart_stopped(client, state, emit, timeout_s)
                    state.public_url = url
                    state.last_activity = time.time()
                    state.in_use = True
                    state.stopped_at = None
                    state.last_error = None
                    save_state(state)
                    return url
                except Exception as recycle_exc:
                    _emit(emit, "warn", "Recreated instance still not answering; replacing it", str(recycle_exc))
                try:
                    destroy_current(emit)
                except Exception as destroy_exc:
                    _emit(emit, "warn", "Could not destroy the stuck instance", str(destroy_exc))
                    clear_state()
                state = load_state()
                # The listing still holds the row this branch just destroyed;
                # re-read it so adoption cannot pick a contract that is gone.
                rows = _list_instances(client) or []
        elif _instance_status(inst) in _DEAD_STATUSES:
            _emit(emit, "warn", "Vast Hi3D instance ended; destroying it before renting", str(stale_id))
            try:
                destroy_current(emit)
            except Exception as exc:
                _emit(emit, "warn", "Could not destroy the ended instance", str(exc))
                clear_state()
            state = load_state()
            rows = _list_instances(client) or []
        else:
            status = _instance_status(inst)
            url = state.public_url or _instance_public_url(inst)
            if url and _http_reachable(url):
                token = state.api_token or _instance_env_token(inst)
                want_image = vast_image()
                have_image = _instance_image(inst)
                config_changed = (
                    not token
                    or instance_env_drift(inst, token)
                    or bool(
                        want_image and have_image
                        and _image_ref(want_image) != _image_ref(have_image)
                    )
                )
                if config_changed:
                    # An env or image change only reaches the server when the
                    # container is re-created; pay that once, before the job.
                    _emit(emit, "step", "Applying the changed GPU configuration", str(stale_id))
                    return start_current(emit, timeout_s)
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
    # The state file only knows about instances this checkout rented. Before renting,
    # ask Vast whether a Modefy instance is already running (another checkout, a
    # cleared state file, or a restart must not pay for a second GPU).
    if rows is None:
        raise RuntimeError(
            "Could not list Vast.ai instances, so a new rental cannot be ruled out. "
            "Retry once the API answers."
        )
    # One GPU at a time: an instance of the other profile cannot serve this job.
    others = [
        row for row in _live_instances(rows)
        if _labelled_instance(row) and not _instance_profile_matches(row, choice)
    ]
    if others:
        leases = live_leases(state, now)
        if leases:
            raise RuntimeError(
                f"Another Vast Hi3D instance is serving job(s) {', '.join(sorted(leases))}; "
                f"cannot rent {gpu_label(choice)} beside it"
            )
        for other in others:
            other_id = other.get("id", other.get("instance_id"))
            if _gpu_name_matches(other, choice):
                _emit(emit, "step", "Replacing the Vast Hi3D instance for the new image", str(other_id))
            else:
                _emit(emit, "step", "Destroying the Vast Hi3D instance for the other GPU", str(other_id))
            try:
                client.destroy_instance(id=other_id)
            except Exception as exc:
                if "no_such_instance" in str(exc) or "not found" in str(exc).lower():
                    continue
                raise RuntimeError(f"Could not destroy Vast instance {other_id}: {exc}") from exc
        rows = _list_instances(client) or []
    for candidate in _adoptable_instances(rows, state.instance_id, choice):
        candidate_id = candidate.get("id", candidate.get("instance_id"))
        url = _instance_public_url(candidate)
        adopted = _record_instance(state, candidate, url, now)
        _emit(emit, "step", "Reusing a running Vast Hi3D instance", f"id={candidate_id} url={url or 'pending'}")
        if _instance_status(candidate) in _PAUSED_STATUSES:
            # A stopped contract keeps its disk and image, so starting it skips
            # the pull even when the state file no longer tracked it.
            _emit(emit, "step", "Waking the stopped Vast Hi3D instance", str(candidate_id))
            try:
                return start_current(emit, timeout_s)
            except Exception as exc:
                _emit(emit, "warn", "Stopped instance did not start; recreating its container", str(exc))
                try:
                    url = _restart_stopped(client, adopted, emit, timeout_s)
                    adopted.public_url = url
                    adopted.last_activity = time.time()
                    adopted.in_use = True
                    adopted.stopped_at = None
                    adopted.last_error = None
                    save_state(adopted)
                    return url
                except Exception as recycle_exc:
                    _emit(emit, "warn", "Recreated instance still not answering; releasing it", str(recycle_exc))
                try:
                    destroy_current(emit)
                except Exception as destroy_exc:
                    _emit(emit, "warn", "Could not destroy the stuck instance", str(destroy_exc))
                    clear_state()
                continue
        if url and _http_reachable(url):
            return url
        try:
            return _wait_for_url(client, adopted, emit, timeout_s)
        except Exception as exc:
            _emit(emit, "warn", "Vast Hi3D instance did not answer; checking Vast before renting", str(exc))
            fresh = _list_instances(client)
            if fresh is None or any(
                str(row.get("id", row.get("instance_id"))) == str(candidate_id)
                and _instance_status(row) not in _GONE_STATUSES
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


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def live_leases(state: VastState | None = None, now: float | None = None) -> dict[str, dict[str, Any]]:
    """Leases still held by a live job process.

    A lease is what keeps the GPU up: sweep never stops an instance under one.
    It records the owning pid and boot id so a crashed job cannot pin the GPU for
    ever, and a hard age cap covers a pid that the kernel has since reused.
    """
    state = state or load_state()
    now = time.time() if now is None else now
    boot = _boot_id()
    cap = lease_max_seconds()
    live: dict[str, dict[str, Any]] = {}
    for job_id, lease in (state.leases or {}).items():
        if not isinstance(lease, dict):
            continue
        try:
            beat = float(lease.get("beat") or lease.get("at") or 0)
        except (TypeError, ValueError):
            beat = 0.0
        if now - beat > cap:
            continue
        if lease.get("boot") and boot and lease.get("boot") != boot:
            continue  # the host rebooted, so nothing from that boot is running
        try:
            pid = int(lease.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid and not _pid_alive(pid):
            continue
        live[str(job_id)] = dict(lease)
    return live


@serialized
def lease_acquire(job_id: str) -> VastState:
    """Tie the GPU to this job id until the job releases it or its pid dies."""
    state = load_state()
    now = time.time()
    leases = dict(state.leases or {})
    leases[str(job_id)] = {"pid": os.getpid(), "boot": _boot_id(), "at": now, "beat": now}
    state.leases = leases
    state.in_use = True
    state.last_activity = now
    save_state(state)
    return state


@serialized
def lease_heartbeat(job_id: str) -> VastState:
    state = load_state()
    now = time.time()
    leases = dict(state.leases or {})
    if str(job_id) in leases:
        leases[str(job_id)] = {**leases[str(job_id)], "beat": now}
        state.leases = leases
    state.in_use = True
    state.last_activity = now
    save_state(state)
    return state


@serialized
def lease_release(job_id: str) -> VastState:
    state = load_state()
    leases = dict(state.leases or {})
    leases.pop(str(job_id), None)
    state.leases = leases
    # Still in use while another job holds a lease; the grace timer starts now.
    state.in_use = bool(leases)
    state.last_activity = time.time()
    save_state(state)
    return state


@serialized
def mark_active() -> VastState:
    state = load_state()
    state.in_use = True
    state.last_activity = time.time()
    save_state(state)
    return state


@serialized
def mark_idle() -> VastState:
    state = load_state()
    state.in_use = False
    state.last_activity = time.time()
    save_state(state)
    return state


@serialized
def start_current(emit: Emit | None = None, timeout_s: int | None = None) -> str:
    """Start the tracked stopped instance and return its new public URL."""
    if timeout_s is None:
        timeout_s = start_timeout_seconds()
    state = load_state()
    if state.instance_id is None:
        raise RuntimeError("No Vast instance is tracked")
    client = _vast_client()
    inst = _find_instance(client, state.instance_id)
    template_changed = False
    if inst is not None:
        # Rewrite the contract's template so this start uses the tracked token
        # (and the configured image) instead of whatever it last ran with.
        state, template_changed = _align_instance(client, state, inst, emit)
    # The forward dies with the container, and Vast may hand out a new SSH port.
    _stop_tunnel(state)
    # Ports are re-assigned by Vast on every start, so the old URL must never be
    # reused; _wait_for_url reads the new mapping from the listing.
    state.public_url = None
    state.stopped_at = None
    save_state(state)
    if template_changed:
        # A plain start resumes the old container, so the rewritten env/image
        # would never reach the server; re-create the container instead.
        _emit(emit, "step", "Recreating the Vast Hi3D container with the new template", str(state.instance_id))
        try:
            client.recycle_instance(id=state.instance_id)
        except Exception as exc:
            record_action("recycle", instance_id=state.instance_id, status="error", detail=str(exc)[:300])
            raise
        record_action("recycle", instance_id=state.instance_id)
        try:
            client.set_instance_state(id=state.instance_id, new_state="running")
        except Exception as exc:
            # The recreate may already be starting the contract; do not fail it.
            _emit(emit, "warn", "Recycle already starting the instance", str(exc))
    else:
        _emit(emit, "step", "Starting Vast.ai Hi3D instance", str(state.instance_id))
        try:
            client.set_instance_state(id=state.instance_id, new_state="running")
        except Exception as exc:
            record_action("start", instance_id=state.instance_id, status="error", detail=str(exc)[:300])
            raise
        record_action("start", instance_id=state.instance_id)
    url = _wait_for_url(client, state, emit, timeout_s, ensure_running=True)
    state.public_url = url
    state.last_activity = time.time()
    state.in_use = True
    state.last_error = None
    save_state(state)
    _emit(emit, "step", "Hi3D Vast API reachable", url)
    return url


@serialized
def stop_current(emit: Emit | None = None) -> VastState:
    """Stop the tracked instance: the GPU charge ends, the disk survives."""
    state = load_state()
    if state.instance_id is None:
        return state
    if not vast_api_key():
        raise RuntimeError("VAST_API_KEY is not set")
    client = _vast_client()
    _emit(emit, "step", "Stopping Vast.ai Hi3D instance", str(state.instance_id))
    try:
        client.set_instance_state(id=state.instance_id, new_state="stopped")
    except Exception as exc:
        record_action("stop", instance_id=state.instance_id, status="error", detail=str(exc)[:300])
        if "no_such_instance" in str(exc) or "not found" in str(exc).lower():
            _emit(emit, "warn", "Vast instance already gone; clearing state", str(state.instance_id))
            return clear_state()
        state.last_error = str(exc)
        save_state(state)
        raise
    record_action("stop", instance_id=state.instance_id)
    now = time.time()
    _stop_tunnel(state)
    state.public_url = None
    state.stopped_at = now
    state.last_activity = now
    state.in_use = False
    save_state(state)
    return state


@serialized
def destroy_current(emit: Emit | None = None) -> VastState:
    state = load_state()
    if state.instance_id is None:
        return clear_state()
    if not vast_api_key():
        _emit(emit, "warn", "VAST_API_KEY missing; clearing local Vast state only", str(state.instance_id))
        return clear_state()
    client = _vast_client()
    _emit(emit, "step", "Destroying Vast.ai Hi3D instance", str(state.instance_id))
    _stop_tunnel(state)
    try:
        client.destroy_instance(id=state.instance_id)
    except Exception as exc:
        record_action("destroy", instance_id=state.instance_id, status="error", detail=str(exc)[:300])
        # An instance that Vast already forgot is not an error: drop the state.
        if "no_such_instance" in str(exc) or "not found" in str(exc).lower():
            _emit(emit, "warn", "Vast instance already gone; clearing state", str(state.instance_id))
            return clear_state()
        state.last_error = str(exc)
        save_state(state)
        raise
    record_action("destroy", instance_id=state.instance_id)
    return clear_state()


@best_effort_serialized
def sweep(emit: Emit | None = None, queue_empty: bool = True) -> dict[str, Any]:
    """Stop, destroy or adopt Modefy instances without ever losing one.

    The state file is only a hint: it is emptied whenever an instance dies, so a
    sweep that trusts it alone leaves the old contract billing storage for ever.
    Every sweep therefore starts from the account listing and reconciles, then
    applies the policy:

      a job holds a lease   -> keep running
      server queue busy     -> keep running
      running and idle      -> stop    (GPU billing ends, disk survives)
      stopped past the TTL  -> destroy (storage billing ends)
      dead status           -> destroy (cannot be restarted, still billed)
    """
    now = time.time()
    state = load_state()

    leases = live_leases(state, now)
    if leases:
        # A job is using the GPU. Refresh the activity stamp so the grace window
        # starts when the last lease is released, not while it is still held.
        state.in_use = True
        state.last_activity = now
        save_state(state)
        return {"action": "none", "reason": "leased", "leases": sorted(leases), "instance_id": state.instance_id}

    age = now - float(state.last_activity or state.created_at or now)
    if state.in_use:
        stale_after = max(idle_seconds() * 6, 1800)
        if age < stale_after:
            return {"action": "none", "reason": "in-use", "instance_id": state.instance_id}
        _emit(emit, "warn", "Clearing stale in-use Hi3D Vast state", str(state.instance_id))
        state.in_use = False
        save_state(state)

    if state.instance_id is None and not vast_api_key():
        return {"action": "none", "reason": "no-instance"}
    if state.instance_id is not None and state.stopped_at is None and age < stop_after_seconds():
        # Too early to act, and no API call is needed to know that.
        return {
            "action": "none",
            "reason": "idle-wait",
            "idle_seconds": round(age),
            "instance_id": state.instance_id,
        }
    if not vast_api_key():
        return {"action": "none", "reason": "no-api-key", "instance_id": state.instance_id}

    client = _vast_client()
    rows = _list_instances(client)
    if rows is None:
        # Never act on a guess: a failed listing must not stop or destroy a live
        # instance, and must not be read as "no instances".
        return {"action": "none", "reason": "listing-failed", "instance_id": state.instance_id}

    # 1. Reap dead Modefy instances. They cannot serve, they still bill storage,
    #    and an emptied state file would hide them from every later sweep.
    destroyed: list[str] = []
    for row in rows:
        row_id = str(row.get("id", row.get("instance_id")))
        if row_id == str(state.instance_id) or not _labelled_instance(row):
            continue
        if _instance_status(row) not in _DEAD_STATUSES:
            continue
        _emit(emit, "warn", "Destroying a dead Modefy instance", f"id={row_id} status={_instance_status(row)}")
        try:
            client.destroy_instance(id=row.get("id", row.get("instance_id")))
            destroyed.append(row_id)
        except Exception as exc:
            _emit(emit, "warn", "Could not destroy a dead Modefy instance", f"id={row_id}: {exc}")
    rows = [row for row in rows if str(row.get("id", row.get("instance_id"))) not in destroyed]

    # 2. Find the instance this checkout should act on, adopting one the state
    #    file lost (state wipe, second checkout, a manual console action).
    tracked = next(
        (row for row in rows if str(row.get("id", row.get("instance_id"))) == str(state.instance_id)),
        None,
    )
    if tracked is None:
        candidates = _adoptable_instances(rows, None)
        if not candidates:
            if state.instance_id is not None:
                _emit(emit, "warn", "Releasing Vast state for an instance that no longer exists", str(state.instance_id))
            clear_state()
            return {
                "action": "destroyed" if destroyed else "none",
                "reason": "no-instance",
                "destroyed": destroyed,
            }
        tracked = candidates[0]
        tracked_id = tracked.get("id", tracked.get("instance_id"))
        state = _record_instance(state, tracked, _instance_public_url(tracked), now, in_use=False)
        _emit(emit, "step", "Tracked a Modefy instance the state file had lost", f"id={tracked_id}")

    instance_id = tracked.get("id", tracked.get("instance_id"))
    status = _instance_status(tracked)

    if not queue_empty:
        # Another Modefy job is waiting; stopping now would only pay a cold start.
        save_state(state)
        return {"action": "none", "reason": "queue", "instance_id": instance_id, "destroyed": destroyed}

    if status == "running":
        grace = stop_after_seconds()
        if age < grace:
            return {
                "action": "none",
                "reason": "idle-wait",
                "idle_seconds": round(age),
                "instance_id": instance_id,
                "destroyed": destroyed,
            }
        stop_current(emit)
        state = load_state()
        # A paused instance we just stopped is fresh; keep it for the TTL.
        state.last_activity = now
        save_state(state)
        return {
            "action": "stopped",
            "instance_id": instance_id,
            "idle_seconds": round(age),
            "destroyed": destroyed,
        }

    if status in _PAUSED_STATUSES:
        since = float(state.stopped_at or state.last_activity or now)
        stopped_for = now - since
        if stopped_for < keep_stopped_seconds():
            return {
                "action": "none",
                "reason": "stopped-keep",
                "instance_id": instance_id,
                "stopped_for": round(stopped_for),
                "destroyed": destroyed,
            }
        destroy_current(emit)
        return {
            "action": "destroyed",
            "instance_id": instance_id,
            "stopped_for": round(stopped_for),
            "destroyed": destroyed,
        }

    return {
        "action": "none",
        "reason": f"status-{status or 'unknown'}",
        "instance_id": instance_id,
        "destroyed": destroyed,
    }


def status_payload() -> dict[str, Any]:
    state = load_state()
    return {
        "configured": configured(),
        "static_url": static_url() or None,
        "vast_configured": bool(vast_api_key() and vast_image()),
        "gpu": gpu_choice(),
        "gpu_label": gpu_label(),
        "gpu_image": vast_image(),
        "idle_seconds": idle_seconds(),
        "stop_after_seconds": stop_after_seconds(),
        "keep_stopped_seconds": keep_stopped_seconds(),
        "leases": sorted(live_leases(state)),
        "state": asdict(state),
        "actions": list_actions(50),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Modefy Hi3D Vast.ai lifecycle manager")
    parser.add_argument("--ensure", action="store_true", help="Ensure a Hi3D Vast instance is ready and print its URL")
    parser.add_argument("--sweep", action="store_true", help="Stop the instance when idle, destroy it past the keep window")
    parser.add_argument("--mark-active", action="store_true")
    parser.add_argument("--mark-idle", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--gpu-options", action="store_true", help="Print the GPU choices with their estimated $/h")
    parser.add_argument("--gpu", choices=GPU_CHOICES, default=None, help="GPU profile for this command")
    parser.add_argument("--destroy", action="store_true")
    parser.add_argument("--stop", action="store_true", help="Stop the instance, keeping its disk and image")
    parser.add_argument("--start", action="store_true", help="Start the stopped instance and print its URL")
    parser.add_argument("--lease-acquire", metavar="JOB", help="Tie the GPU to this job id")
    parser.add_argument("--lease-release", metavar="JOB", help="Release this job id's hold on the GPU")
    parser.add_argument("--queue-busy", action="store_true", help="A Modefy job is queued, so do not stop")
    parser.add_argument("--timeout-s", type=int, default=start_timeout_seconds())
    args = parser.parse_args(argv)

    if args.gpu:
        os.environ["HI3D_VAST_GPU"] = args.gpu

    if args.gpu_options:
        print(json.dumps(gpu_option_estimates()))
        return 0
    if args.lease_acquire:
        print(json.dumps(asdict(lease_acquire(args.lease_acquire))))
        return 0
    if args.lease_release:
        print(json.dumps(asdict(lease_release(args.lease_release))))
        return 0
    if args.start:
        print(start_current(timeout_s=args.timeout_s))
        return 0
    if args.stop:
        print(json.dumps(asdict(stop_current())))
        return 0
    if args.mark_active:
        print(json.dumps(asdict(mark_active())))
        return 0
    if args.mark_idle:
        print(json.dumps(asdict(mark_idle())))
        return 0
    if args.sweep:
        print(json.dumps(sweep(queue_empty=not args.queue_busy)))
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
