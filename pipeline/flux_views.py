import base64
import datetime
import io
import json
import os
import time

import requests
from PIL import Image


def _quota_path() -> str:
    root = os.getenv("MODEFY_DATA", "/var/lib/modefy")
    return os.path.join(root, "flux-quota.json")


def _cloudflare_exhausted_today() -> bool:
    try:
        with open(_quota_path()) as handle:
            stamp = json.load(handle).get("cloudflare")
        return stamp == datetime.date.today().isoformat()
    except Exception:
        return False


def _mark_cloudflare_exhausted() -> None:
    try:
        path = _quota_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            json.dump({"cloudflare": datetime.date.today().isoformat()}, handle)
    except Exception:
        pass


def _clear_cloudflare_exhausted() -> None:
    try:
        path = _quota_path()
        if os.path.exists(path):
            data = json.load(open(path))
            data.pop("cloudflare", None)
            with open(path, "w") as handle:
                json.dump(data, handle)
    except Exception:
        pass


class FluxError(RuntimeError):
    pass


VIEW_DIRECTIONS = (
    ("front", "front-facing"),
    ("left", "left side, rotated 90 degrees"),
    ("right", "right side, rotated 90 degrees the other way"),
    ("back", "back, rotated 180 degrees"),
)


def configured_providers() -> list[str]:
    providers = []
    if os.getenv("CLOUDFLARE_ACCOUNT_ID") and os.getenv("CLOUDFLARE_API_TOKEN") and not _cloudflare_exhausted_today():
        providers.append("cloudflare")
    if os.getenv("BFL_API_KEY"):
        providers.append("bfl")
    return providers


def is_configured() -> bool:
    return bool(configured_providers())


def _prompt(style: str, direction: str) -> str:
    style = style.strip() or "clean stylized 3D-printable figurine, simplified forms, smooth surfaces"
    return (
        f"Use the subject in the input image exactly. Restyle it as: {style}. "
        f"Generate one clean orthographic {direction} view intended for 3D reconstruction. "
        "Keep the same identity, proportions, clothing, hair and colors. Full body, centered, neutral standing pose, "
        "arms slightly away from the body, feet visible, plain pure white background, soft even studio lighting, "
        "no shadow on the background, no border, no text, no annotations."
    )


def _save_image(raw: bytes, path: str) -> None:
    image = Image.open(io.BytesIO(raw))
    image.convert("RGB").save(path)


def _cloudflare_one(prompt: str, image_bytes: bytes, seed: int) -> bytes:
    account = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
    token = os.getenv("CLOUDFLARE_API_TOKEN", "")
    model = os.getenv("CF_FLUX_MODEL", "@cf/black-forest-labs/flux-2-klein-9b")
    base = os.getenv("CLOUDFLARE_AI_BASE", "https://api.cloudflare.com/client/v4")
    url = f"{base.rstrip('/')}/accounts/{account}/ai/run/{model}"
    response = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}"},
        data={"prompt": prompt, "width": "1024", "height": "1024"},
        files={"input_image_0": ("source.png", image_bytes, "image/png")},
        timeout=120,
    )
    if response.status_code >= 400:
        raise FluxError(f"Cloudflare {response.status_code}: {response.text[:300]}")
    try:
        payload = response.json()
        b64 = payload["result"]["image"]
        return base64.b64decode(b64.split(",", 1)[-1])
    except Exception:
        if response.content.startswith(b"\x89PNG") or response.content.startswith(b"\xff\xd8"):
            return response.content
        raise FluxError(f"Cloudflare response was not an image: {response.text[:300]}")


def _cloudflare_views(image_path: str, out_dir: str, style: str, emit) -> dict:
    image_bytes = open(image_path, "rb").read()
    paths = {}
    for index, (name, direction) in enumerate(VIEW_DIRECTIONS):
        emit(10 + index * 3, f"Generating {name} view with Cloudflare FLUX")
        raw = _cloudflare_one(_prompt(style, direction), image_bytes, int(os.getenv("FLUX_SEED", "42")) + index)
        path = os.path.join(out_dir, f"view-{name}.png")
        _save_image(raw, path)
        paths[name] = path
    return paths


def _bfl_one(prompt: str, image_bytes: bytes, seed: int) -> bytes:
    key = os.getenv("BFL_API_KEY", "")
    model = os.getenv("BFL_FLUX_MODEL", "flux-2-klein-9b")
    base = os.getenv("BFL_API_BASE", "https://api.bfl.ai")
    body = {
        "prompt": prompt,
        "input_image": base64.b64encode(image_bytes).decode("ascii"),
        "width": 1024,
        "height": 1024,
        "seed": seed,
        "safety_tolerance": 2,
        "output_format": "png",
    }
    response = requests.post(
        f"{base.rstrip('/')}/v1/{model}",
        headers={"x-key": key, "content-type": "application/json"},
        json=body,
        timeout=60,
    )
    if response.status_code >= 400:
        raise FluxError(f"BFL {response.status_code}: {response.text[:300]}")
    payload = response.json()
    polling = payload.get("polling_url")
    if not polling:
        raise FluxError(f"BFL did not return a polling URL: {payload}")
    deadline = time.time() + 120
    while time.time() < deadline:
        poll = requests.get(polling, headers={"x-key": key}, timeout=30)
        if poll.status_code >= 400:
            raise FluxError(f"BFL poll {poll.status_code}: {poll.text[:300]}")
        result = poll.json()
        status = str(result.get("status", ""))
        if status == "Ready":
            sample = result.get("result", {}).get("sample")
            if not sample:
                raise FluxError(f"BFL returned no sample: {result}")
            image = requests.get(sample, timeout=60)
            image.raise_for_status()
            return image.content
        if status in {"Error", "Content Moderated", "Request Moderated", "Task not found"}:
            raise FluxError(f"BFL status: {status}")
        time.sleep(1.5)
    raise FluxError("BFL timed out")


def _bfl_views(image_path: str, out_dir: str, style: str, emit) -> dict:
    image_bytes = open(image_path, "rb").read()
    paths = {}
    for index, (name, direction) in enumerate(VIEW_DIRECTIONS):
        emit(10 + index * 3, f"Generating {name} view with BFL FLUX")
        raw = _bfl_one(_prompt(style, direction), image_bytes, int(os.getenv("FLUX_SEED", "42")) + index)
        path = os.path.join(out_dir, f"view-{name}.png")
        _save_image(raw, path)
        paths[name] = path
    return paths


def generate_views(image_path: str, out_dir: str, style: str, emit) -> tuple[dict, str]:
    providers = configured_providers()
    if not providers:
        raise FluxError("No FLUX provider configured (Cloudflare or BFL)")

    order = os.getenv("FLUX_PROVIDER", "auto").strip().lower()
    if order in {"cloudflare", "bfl"}:
        providers = [order] if order in providers else providers

    errors = []
    for provider in providers:
        try:
            if provider == "cloudflare":
                result = _cloudflare_views(image_path, out_dir, style, emit)
                _clear_cloudflare_exhausted()
                return result, "cloudflare"
            if provider == "bfl":
                return _bfl_views(image_path, out_dir, style, emit), "bfl"
        except Exception as exc:
            errors.append(f"{provider}: {exc}")
            text = str(exc).lower()
            if provider == "cloudflare" and ("429" in text or "quota" in text or "neuron" in text or "allocation" in text):
                _mark_cloudflare_exhausted()
            emit(9, f"{provider} unavailable, trying next provider")
    raise FluxError("; ".join(errors) or "FLUX failed")
