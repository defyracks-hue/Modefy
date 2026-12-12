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

# The prompt never describes the subject as a figure, figurine, statue or toy, and never asks for a full
# body or visible feet: those words make the model invent legs on objects and cropped busts.
KEEP_SUBJECT = (
    "Keep the subject exactly as the photo shows it: same identity, proportions, scale, pose and crop. "
    "Keep the subject's silhouette and do not reshape or complete it. Never invent anatomy the photo "
    "does not show: no added limbs, legs, feet, arms or hands. If the photo is cropped, leave the "
    "hidden parts out instead of drawing them."
)


def configured_providers() -> list[str]:
    cf = bool(os.getenv("CLOUDFLARE_ACCOUNT_ID") and os.getenv("CLOUDFLARE_API_TOKEN"))
    bfl = bool(os.getenv("BFL_API_KEY"))
    providers: list[str] = []
    # FLUX 3.1 runs on Black Forest Labs only (Cloudflare Workers AI stops at FLUX.2), so BFL is
    # tried first. Cloudflare stays as the free fallback. The "exhausted today" marker is only
    # advice for the UI: a stale marker must not hide a working credential.
    if bfl:
        providers.append("bfl")
    if cf:
        providers.append("cloudflare")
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
            "Keep the subject recognisably the same, then restyle it. You may simplify and smooth forms "
            "and neaten clothing and hair, but keep the same silhouette and stance."
        )
    return (
        "Boldly restyle the subject. Preserve identity, silhouette and key features, but take creative freedom "
        "with surface detail, materials and colours."
    )


def _prompt(style: str, direction: str, strength: float = 0.5, portrait: bool = False) -> str:
    style = style.strip()
    identity = (
        " Preserve the person's identity exactly: same face shape, eyes, nose, mouth, skin and hair. "
        "Do not restyle the face."
        if portrait
        else ""
    )
    style_clause = f"Style direction: {style}. " if style else ""
    return (
        f"{_strength_directive(strength)} Use the subject in the input image. {style_clause}"
        f"Generate one clean orthographic view ({direction}) intended for 3D reconstruction. "
        f"{KEEP_SUBJECT} Centre the subject with plain pure white background, soft even studio lighting, "
        "no shadow on the background, no border, no text, no annotations."
        f"{identity}"
    )


def _save_image(raw: bytes, path: str) -> None:
    image = Image.open(io.BytesIO(raw))
    image.convert("RGB").save(path)


def _output_size(image_bytes: bytes, max_side: int = 1024, step: int = 16) -> tuple[int, int]:
    """A multiple-of-16 size at the photo's aspect ratio, longest side around max_side."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as image:
            width, height = image.size
    except Exception:
        return max_side, max_side
    if not width or not height:
        return max_side, max_side
    scale = max_side / max(width, height)
    long_side = max_side
    short_side = int(round(min(width, height) * scale))
    short_side = max(step, (short_side // step) * step)
    return (long_side, short_side) if width >= height else (short_side, long_side)


def _cloudflare_one(prompt: str, image_bytes: bytes, seed: int) -> bytes:
    account = os.getenv("CLOUDFLARE_ACCOUNT_ID", "")
    token = os.getenv("CLOUDFLARE_API_TOKEN", "")
    model = os.getenv("CF_FLUX_MODEL", "@cf/black-forest-labs/flux-2-klein-9b")
    base = os.getenv("CLOUDFLARE_AI_BASE", "https://api.cloudflare.com/client/v4")
    url = f"{base.rstrip('/')}/accounts/{account}/ai/run/{model}"
    # Keep the photo's aspect ratio instead of forcing a 1024 square: a square canvas is what makes
    # the model extend a cropped subject downwards and invent legs to fill the frame.
    width, height = _output_size(image_bytes)
    response = requests.post(
        url,
        headers={"Authorization": f"Bearer {token}"},
        data={"prompt": prompt, "width": str(width), "height": str(height)},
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
        emit(10 + index * 3, f"Generating {name} view with {_provider_label('cloudflare')}")
        raw = _cloudflare_one(
            _prompt(style, direction, strength, portrait), image_bytes, int(os.getenv("FLUX_SEED", "42")) + index
        )
        path = os.path.join(out_dir, f"view-{name}.png")
        _save_image(raw, path)
        paths[name] = path
    return paths


def _bfl_body(prompt: str, image_bytes: bytes, seed: int) -> dict:
    """FLUX 3.x takes `images` and keeps the source framing; FLUX.2 took `input_image` and a seed."""
    model = os.getenv("BFL_FLUX_MODEL", "flux-3.1-image")
    encoded = "data:image/png;base64," + base64.b64encode(image_bytes).decode("ascii")
    if model.startswith("flux-3"):
        return {
            "prompt": prompt,
            "images": [encoded],
            # Same aspect and pixel count as the photo, so the model never pads or crops the subject
            # into a tall full-body composition it then has to fill with invented legs.
            "aspect_ratio": "match_first_image",
            "resolution": os.getenv("BFL_FLUX_RESOLUTION", "2MP"),
            "mode": os.getenv("BFL_FLUX_MODE", "quality"),
            "safety_tolerance": 2,
            "output_format": "png",
        }
    return {
        "prompt": prompt,
        "input_image": base64.b64encode(image_bytes).decode("ascii"),
        "width": 1024,
        "height": 1024,
        "seed": seed,
        "safety_tolerance": 2,
        "output_format": "png",
    }


def _bfl_one(prompt: str, image_bytes: bytes, seed: int) -> bytes:
    key = os.getenv("BFL_API_KEY", "")
    model = os.getenv("BFL_FLUX_MODEL", "flux-3.1-image")
    base = os.getenv("BFL_API_BASE", "https://api.bfl.ai")
    body = _bfl_body(prompt, image_bytes, seed)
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
    deadline = time.time() + 300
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
        emit(10 + index * 3, f"Generating {name} view with {_provider_label('bfl')}")
        raw = _bfl_one(
            _prompt(style, direction, strength, portrait), image_bytes, int(os.getenv("FLUX_SEED", "42")) + index
        )
        path = os.path.join(out_dir, f"view-{name}.png")
        _save_image(raw, path)
        paths[name] = path
    return paths


def _restyle_prompt(prompt: str, strength: float = 0.5, portrait: bool = False) -> str:
    prompt = prompt.strip()
    strength = min(1.0, max(0.0, float(strength)))
    identity = (
        " Preserve the person's identity exactly: same face shape, eyes, nose, mouth, skin and hair. "
        "Do not alter the face."
        if portrait
        else ""
    )

    # Empty prompt = cleanup pass (background/text removal) where preservation matters.
    if not prompt:
        return (
            f"{_strength_directive(strength)} Use the subject in the input image. "
            "Remove the background and any text, logos or annotations, and clean up the subject. "
            f"{KEEP_SUBJECT} Keep the original crop and camera framing. "
            "Plain pure white background, soft even studio lighting, no shadow on the background, "
            "no border, no text, no annotations, no watermark."
            f"{identity}"
        )

    # User prompt = explicit edit. Make the instruction primary; keep preservation only as
    # needed for the selected strength so the instruction is not cancelled by conflicting rules.
    if strength <= 0.35:
        return (
            "Edit the input image subtly. "
            f"{prompt} "
            "Keep the subject recognizably the same (identity, proportions, pose, and camera framing). "
            "Apply only the changes the instruction asks for; avoid unrelated redesign."
            " No text, no watermark, no border."
            f"{identity}"
        )
    if strength <= 0.7:
        return (
            "Edit the input image. "
            f"{prompt} "
            "Preserve the subject's core identity and overall pose, but make the requested changes clearly visible. "
            "Do not let the original materials, colors, or background override the instruction."
            " No text, no watermark, no border."
            f"{identity}"
        )
    return (
        "Transform the input image. "
        f"{prompt} "
        "Keep only the core subject recognizable; follow the instruction over preserving the original look, "
        "materials, colors, silhouette details, or background."
        " No text, no watermark, no border."
        f"{identity}"
    )


def _generate_one(provider: str, prompt: str, image_bytes: bytes, seed: int) -> bytes:
    if provider == "cloudflare":
        return _cloudflare_one(prompt, image_bytes, seed)
    if provider == "bfl":
        return _bfl_one(prompt, image_bytes, seed)
    raise FluxError(f"Unknown FLUX provider: {provider}")


def _provider_label(provider: str) -> str:
    if provider == "bfl":
        return "BFL FLUX 3.1" if os.getenv("BFL_FLUX_MODEL", "flux-3.1-image").startswith("flux-3") else "BFL FLUX"
    return "Cloudflare FLUX 2"


def _provider_order(providers: list[str]) -> list[str]:
    """FLUX_PROVIDER=bfl|cloudflare pins one provider; auto keeps the configured order."""
    order = os.getenv("FLUX_PROVIDER", "auto").strip().lower()
    if order in {"cloudflare", "bfl"} and order in providers:
        return [order]
    return providers


def generate_restyle(
    image_path: str,
    out_path: str,
    prompt: str,
    strength: float | None = None,
    portrait: bool = False,
) -> tuple[str, str]:
    """Image-to-image a single restyled photo. Returns (provider, note)."""
    providers = _provider_order(configured_providers())
    if not providers:
        raise FluxError("No FLUX provider configured. Add a BFL key (FLUX 3.1) or a free Cloudflare account to restyle.")

    if portrait:
        low, high = PORTRAIT_STRENGTH_RANGE
        strength = PORTRAIT_DEFAULT_STRENGTH if strength is None else min(max(float(strength), low), high)
    else:
        strength = 0.5 if strength is None else max(0.0, min(1.0, float(strength)))

    image_bytes = open(image_path, "rb").read()
    full_prompt = _restyle_prompt(prompt, strength, portrait)
    seed = int(os.getenv("FLUX_SEED", "42"))
    print(f"[restyle] provider_order={providers} strength={strength:.2f} portrait={portrait} prompt={full_prompt}", flush=True)
    errors = []
    for provider in providers:
        try:
            raw = _generate_one(provider, full_prompt, image_bytes, seed)
            _save_image(raw, out_path)
            if provider == "cloudflare":
                _clear_cloudflare_exhausted()
            return _provider_label(provider), f"strength={strength:.2f}"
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
    providers = _provider_order(configured_providers())
    if not providers:
        raise FluxError("No FLUX provider configured (BFL FLUX 3.1 or Cloudflare)")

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

    errors = []
    for provider in providers:
        try:
            if provider == "cloudflare":
                result = _cloudflare_views(image_path, out_dir, style, emit, wanted, strength, portrait)
                _clear_cloudflare_exhausted()
                result, note = _fix_profiles(result)
                if note:
                    emit(22, note)
                return result, _provider_label(provider) + (f"; {note}" if note else "")
            if provider == "bfl":
                result = _bfl_views(image_path, out_dir, style, emit, wanted, strength, portrait)
                result, note = _fix_profiles(result)
                if note:
                    emit(22, note)
                return result, _provider_label(provider) + (f"; {note}" if note else "")
        except Exception as exc:
            errors.append(f"{provider}: {exc}")
            text = str(exc).lower()
            if provider == "cloudflare" and ("429" in text or "quota" in text or "neuron" in text or "allocation" in text):
                _mark_cloudflare_exhausted()
            emit(9, f"{provider} unavailable, trying next provider")
    raise FluxError("; ".join(errors) or "FLUX failed")
