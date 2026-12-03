import io
import os
import sys

import pytest
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import flux_views

SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "face.jpg")
STYLE = "clean stylized 3D-printable figurine"


def _png_bytes(size=(1024, 1024)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, (255, 255, 255)).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def recorded(monkeypatch):
    calls = []
    original = flux_views._prompt

    def spy(style, direction, strength=0.5, portrait=False):
        calls.append({"style": style, "direction": direction, "strength": strength, "portrait": portrait})
        return original(style, direction, strength, portrait)

    monkeypatch.setattr(flux_views, "_prompt", spy)
    monkeypatch.setattr(flux_views, "configured_providers", lambda: ["cloudflare"])
    monkeypatch.setattr(flux_views, "_cloudflare_one", lambda prompt, image_bytes, seed: _png_bytes())
    monkeypatch.setattr(flux_views, "_clear_cloudflare_exhausted", lambda: None)
    return calls


def test_portrait_uses_low_strength_and_identity_prompt(recorded, tmp_path):
    views, provider = flux_views.generate_views(
        SOURCE, str(tmp_path), STYLE, lambda *a: None, views=("front",), portrait=True
    )

    assert provider.startswith("cloudflare")
    assert list(views) == ["front"]
    assert os.path.exists(views["front"])
    assert recorded[0]["portrait"] is True
    assert recorded[0]["strength"] == flux_views.PORTRAIT_DEFAULT_STRENGTH
    assert recorded[0]["strength"] <= flux_views.PORTRAIT_STRENGTH_RANGE[1]
    assert "identity" in flux_views._prompt(recorded[0]["style"], "front view", recorded[0]["strength"], True).lower()


def test_portrait_clamps_a_high_strength(recorded, tmp_path):
    flux_views.generate_views(
        SOURCE, str(tmp_path), STYLE, lambda *a: None, views=("front",), strength=0.95, portrait=True
    )

    assert recorded[0]["strength"] == flux_views.PORTRAIT_STRENGTH_RANGE[1]


def test_non_portrait_keeps_the_documented_default(recorded, tmp_path):
    flux_views.generate_views(SOURCE, str(tmp_path), STYLE, lambda *a: None, views=("front",))

    assert recorded[0]["portrait"] is False
    assert recorded[0]["strength"] == 0.5
    assert recorded[0]["style"] == STYLE