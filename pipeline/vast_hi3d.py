#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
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


def _vast_client():
    try:
        from vastai import VastAI  # type: ignore
    except Exception as exc:
        raise RuntimeError(
            "vastai python package is required for Vast lifecycle management. Install with: pip install vastai"
        ) from exc
    key = vast_api_key()
    if not key:
        raise RuntimeError("VAST_API_KEY is not set")
    return VastAI(api_key=key)


def _search_offer(client: Any, emit: Emit | None) -> int | str:
    query = _env("HI3D_VAST_GPU_QUERY", "gpu_ram>=24 num_gpus=1 rentable=true verified=true")
    _emit(emit, "step", "Searching Vast.ai offers", query)
    offers = client.search_offers(query=query)
    if isinstance(offers, dict):
        offers = offers.get("offers", offers.get("results", []))
    if not isinstance(offers, list) or not offers:
        raise RuntimeError(f"No Vast.ai offers matched query: {query}")
    first = offers[0]
    if isinstance(first, dict):
        offer_id = first.get("id", first.get("offer_id"))
    else:
        offer_id = getattr(first, "id", None)
    if offer_id is None:
        raise RuntimeError("Vast.ai offer missing id")
    return offer_id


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


def _find_instance(client: Any, instance_id: str | int) -> dict[str, Any] | None:
    try:
        instances = client.show_instances()
    except Exception:
        return None
    if isinstance(instances, dict):
        instances = instances.get("instances", instances.get("results", []))
    if not isinstance(instances, list):
        return None
    for item in instances:
        if not isinstance(item, dict):
            continue
        iid = item.get("id", item.get("instance_id"))
        if str(iid) == str(instance_id):
            return item
    return None


def _create_instance(client: Any, emit: Emit | None) -> VastState:
    image = vast_image()
    if not image:
        raise RuntimeError("HI3D_VAST_IMAGE is not set")
    offer_id = _search_offer(client, emit)
    disk = float(_int_env("HI3D_VAST_DISK_GB", 80))
    port = _int_env("HI3D_VAST_PORT", 8080)
    env = _env("HI3D_VAST_ENV", "")
    onstart = _env("HI3D_VAST_ONSTART_CMD", "")
    label = _env("HI3D_VAST_LABEL", "modefy-hi3d")
    args: dict[str, Any] = {
        "id": offer_id,
        "image": image,
        "disk": disk,
        "label": label,
        "env": env,
        "onstart_cmd": onstart,
        "docker_create_options": f"-p {port}:{port}",
    }
    _emit(emit, "step", "Creating Vast.ai instance", f"offer={offer_id} image={image}")
    created = None
    try:
        created = client.create_instance(**args)
    except TypeError:
        # SDK signature varies across versions; retry with minimal args.
        created = client.create_instance(id=offer_id, image=image, disk=disk)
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
    while time.time() < deadline:
        inst = _find_instance(client, state.instance_id)
        if inst:
            status = str(inst.get("actual_status") or inst.get("status") or inst.get("cur_state") or "")
            if status != last_status:
                _emit(emit, "step", "Vast instance status", status or "unknown")
                last_status = status
            url = _instance_public_url(inst)
            if url:
                state.public_url = url
                save_state(state)
                if _http_reachable(url):
                    _emit(emit, "step", "Hi3D Vast API reachable", url)
                    return url
        time.sleep(5)
    raise RuntimeError("Timed out waiting for Vast.ai Hi3D instance to become reachable")


def ensure_ready(emit: Emit | None = None, timeout_s: int = 900) -> str:
    static = static_url()
    if static:
        return static
    if not vast_api_key() or not vast_image():
        raise RuntimeError("Set HI3D_API_URL, or set VAST_API_KEY and HI3D_VAST_IMAGE for on-demand Vast.ai Hi3D")

    client = _vast_client()
    state = load_state()
    now = time.time()

    if state.instance_id is not None:
        inst = _find_instance(client, state.instance_id)
        if inst:
            status = str(inst.get("actual_status") or inst.get("status") or "")
            url = state.public_url or _instance_public_url(inst)
            if url and status.lower() not in {"exited", "destroyed", "stopped"} and _http_reachable(url):
                state.public_url = url
                state.last_activity = now
                state.in_use = True
                state.last_error = None
                save_state(state)
                return url
            if url and status.lower() in {"running", "loading"}:
                state.public_url = url
                state.last_activity = now
                state.in_use = True
                save_state(state)
                try:
                    return _wait_for_url(client, state, emit, min(timeout_s, 300))
                except Exception:
                    pass
        _emit(emit, "warn", "Existing Vast Hi3D instance unusable, creating a new one", str(state.instance_id))

    state = _create_instance(client, emit)
    url = _wait_for_url(client, state, emit, timeout_s)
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
    parser.add_argument("--timeout-s", type=int, default=900)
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
