from __future__ import annotations

import base64
import datetime
import io
import json
import os
import time

import numpy as np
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
    ("front", "front view with the subject facing the camera"),
    ("left", "strict left profile view: the subject's face and nose point to the LEFT edge of the image"),
    ("right", "strict right profile view: the subject's face and nose point to the RIGHT edge of the image"),
    ("back", "rear view of the subject seen from directly behind"),
)
DEFAULT_VIEWS = ("left", "right", "back")
PORTRAIT_STYLE = "photorealistic, identity-preserving, keep the exact facial features and proportions, no stylisation"
PORTRAIT_DEFAULT_STRENGTH = 0.20
PORTRAIT_STRENGTH_RANGE = (0.10, 0.35)


def configured_providers() -> list[str]:
    cf = bool(os.getenv("CLOUDFLARE_ACCOUNT_ID") and os.getenv("CLOUDFLARE_API_TOKEN"))
    bfl = bool(os.getenv("BFL_API_KEY"))
    providers: list[str] = []
    # Cloudflare Workers AI is free — try it first. BFL FLUX is the paid fallback when Cloudflare
    # is not configured or when a request hits a Cloudflare quota/limit.
    if cf:
        providers.append("cloudflare")
    if bfl:
        providers.append("bfl")
    return providers


def is_configured() -> bool:
    return bool(configured_providers())


def _strength_directive(strength: float) -> str:
    """FLUX.2 has no numeric denoise/strength input, so the distance from the photo is expressed in the prompt."""
    strength = min(1.0, max(0.0, float(strength)))
    if strength <= 0.2:
        return (
            "Stay extremely close to the input photo. Keep the subject's exact identity, proportions, clothing, "
            "hair, colours and pose. Only remove the background and clean the silhouette; do not restyle, "
            "redesign or add detail."
        )
    if strength <= 0.45:
        return (
            "Stay close to the input photo. Keep the subject's identity, proportions, clothing and colours. "
            "Clean the background, tidy stray details and lightly simplify surfaces, but do not redesign the subject."
        )
    if strength <= 0.7:
        return (
            "Keep the subject recognisably the same, then restyle it. You may simplify and smooth forms, "
            "neaten clothing and hair, and adjust the pose to a neutral standing stance."
        )
    return (
        "Boldly restyle the subject. Preserve identity and key features, but take creative freedom with "
        "proportions, surface detail, clothing and pose."
    )


def _prompt(style: str, direction: str, strength: float = 0.5, portrait: bool = False) -> str:
    style = style.strip() or "clean stylized 3D-printable figurine, simplified forms, smooth surfaces"
    identity = (
        " Preserve the person's identity exactly: same face shape, eyes, nose, mouth, skin and hair. "
        "Do not restyle the face."
        if portrait
        else ""
    )
    return (
        f"{_strength_directive(strength)} Use the subject in the input image. Style direction: {style}. "
        f"Generate one clean orthographic {direction} view intended for 3D reconstruction. "
        "Keep the same identity, proportions, clothing, hair and colors. Full body, centered, neutral standing pose, "
        "arms slightly away from the body, feet visible, plain pure white background, soft even studio lighting, "
        "no shadow on the background, no border, no text, no annotations."
        f"{identity}"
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


def _cloudflare_views(image_path: str, out_dir: str, style: str, emit, wanted, strength: float, portrait: bool = False) -> dict:
    image_bytes = open(image_path, "rb").read()
    paths = {}
    for index, (name, direction) in enumerate(wanted):
        emit(10 + index * 3, f"Generating {name} view with Cloudflare FLUX")
        raw = _cloudflare_one(
            _prompt(style, direction, strength, portrait), image_bytes, int(os.getenv("FLUX_SEED", "42")) + index
        )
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


def _bfl_views(image_path: str, out_dir: str, style: str, emit, wanted, strength: float, portrait: bool = False) -> dict:
    image_bytes = open(image_path, "rb").read()
    paths = {}
    for index, (name, direction) in enumerate(wanted):
        emit(10 + index * 3, f"Generating {name} view with BFL FLUX")
        raw = _bfl_one(
            _prompt(style, direction, strength, portrait), image_bytes, int(os.getenv("FLUX_SEED", "42")) + index
        )
        path = os.path.join(out_dir, f"view-{name}.png")
        _save_image(raw, path)
        paths[name] = path
    return paths


def _restyle_prompt(prompt: str, strength: float = 0.5, portrait: bool = False) -> str:
    prompt = prompt.strip()
    identity = (
        " Preserve the person's identity exactly: same face shape, eyes, nose, mouth, skin and hair. "
        "Do not restyle the face."
        if portrait
        else ""
    )
    instruction = (
        prompt
        if prompt
        else "Remove the background and any text, logos or annotations, and clean up the subject."
    )
    return (
        f"{_strength_directive(strength)} Use the subject in the input image. {instruction} "
        "Produce one image of the same subject, centered, full body, neutral pose, arms slightly away "
        "from the body. Plain pure white background, soft even studio lighting, no shadow on the "
        "background, no border, no text, no annotations, no watermark."
        f"{identity}"
    )


def _generate_one(provider: str, prompt: str, image_bytes: bytes, seed: int) -> bytes:
    if provider == "cloudflare":
        return _cloudflare_one(prompt, image_bytes, seed)
    if provider == "bfl":
        return _bfl_one(prompt, image_bytes, seed)
    raise FluxError(f"Unknown FLUX provider: {provider}")


def generate_restyle(
    image_path: str,
    out_path: str,
    prompt: str,
    strength: float | None = None,
    portrait: bool = False,
) -> tuple[str, str]:
    """Image-to-image a single restyled photo. Returns (provider, note)."""
    providers = configured_providers()
    if not providers:
        raise FluxError("No FLUX provider configured. Add a Cloudflare AI or BFL key to enable image restyling.")

    if portrait:
        low, high = PORTRAIT_STRENGTH_RANGE
        strength = PORTRAIT_DEFAULT_STRENGTH if strength is None else min(max(float(strength), low), high)
    else:
        strength = 0.5 if strength is None else max(0.0, min(1.0, float(strength)))

    order = os.getenv("FLUX_PROVIDER", "auto").strip().lower()
    if order in {"cloudflare", "bfl"}:
        providers = [order] if order in providers else providers

    image_bytes = open(image_path, "rb").read()
    full_prompt = _restyle_prompt(prompt, strength, portrait)
    seed = int(os.getenv("FLUX_SEED", "42"))
    errors = []
    for provider in providers:
        try:
            raw = _generate_one(provider, full_prompt, image_bytes, seed)
            _save_image(raw, out_path)
            if provider == "cloudflare":
                _clear_cloudflare_exhausted()
            return provider, ""
        except Exception as exc:
            errors.append(f"{provider}: {exc}")
            text = str(exc).lower()
            if provider == "cloudflare" and ("429" in text or "quota" in text or "neuron" in text or "allocation" in text):
                _mark_cloudflare_exhausted()
    raise FluxError("; ".join(errors) or "FLUX restyle failed")


def _same_side(left_path: str, right_path: str) -> tuple[bool, float, float]:
    a = np.asarray(Image.open(left_path).convert("L").resize((256, 256)), dtype=np.float32)
    b = np.asarray(Image.open(right_path).convert("L").resize((256, 256)), dtype=np.float32)
    same = float(np.abs(a - b).mean())
    mirrored = float(np.abs(a - b[:, ::-1]).mean())
    return same < mirrored * 0.85, same, mirrored


def _fix_profiles(views: dict) -> tuple[dict, str]:
    """FLUX often returns the left profile for the "right" prompt; a duplicate side teaches MV nothing."""
    left, right = views.get("left"), views.get("right")
    if not left or not right:
        return views, ""
    duplicate, same, mirrored = _same_side(left, right)
    if not duplicate:
        return views, ""
    Image.open(left).convert("RGB").transpose(Image.FLIP_LEFT_RIGHT).save(right)
    return views, f"right mirrored from left (FLUX repeated the left profile: {same:.0f} vs mirror {mirrored:.0f})"


def generate_views(
    image_path: str,
    out_dir: str,
    style: str,
    emit,
    views: tuple[str, ...] | list[str] | None = None,
    strength: float | None = None,
    portrait: bool = False,
) -> tuple[dict, str]:
    providers = configured_providers()
    if not providers:
        raise FluxError("No FLUX provider configured (Cloudflare or BFL)")

    if portrait:
        low, high = PORTRAIT_STRENGTH_RANGE
        strength = PORTRAIT_DEFAULT_STRENGTH if strength is None else min(max(float(strength), low), high)
        style = PORTRAIT_STYLE
    else:
        strength = 0.5 if strength is None else max(0.0, min(1.0, float(strength)))

    requested = tuple(views) if views else DEFAULT_VIEWS
    wanted = [item for item in VIEW_DIRECTIONS if item[0] in requested]
    if not wanted:
        raise FluxError("No known views requested")

    order = os.getenv("FLUX_PROVIDER", "auto").strip().lower()
    if order in {"cloudflare", "bfl"}:
        providers = [order] if order in providers else providers

    errors = []
    for provider in providers:
        try:
            if provider == "cloudflare":
                result = _cloudflare_views(image_path, out_dir, style, emit, wanted, strength, portrait)
                _clear_cloudflare_exhausted()
                result, note = _fix_profiles(result)
                if note:
                    emit(22, note)
                return result, "cloudflare" + (f"; {note}" if note else "")
            if provider == "bfl":
                result = _bfl_views(image_path, out_dir, style, emit, wanted, strength, portrait)
                result, note = _fix_profiles(result)
                if note:
                    emit(22, note)
                return result, "bfl" + (f"; {note}" if note else "")
        except Exception as exc:
            errors.append(f"{provider}: {exc}")
            text = str(exc).lower()
            if provider == "cloudflare" and ("429" in text or "quota" in text or "neuron" in text or "allocation" in text):
                _mark_cloudflare_exhausted()
            emit(9, f"{provider} unavailable, trying next provider")
    raise FluxError("; ".join(errors) or "FLUX failed")
