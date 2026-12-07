import io
import os
import sys

import pytest
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import flux_views

SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "face.jpg")
STYLE = "smooth matte surface"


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


def _assert_no_figure_words(text: str) -> None:
    lowered = text.lower()
    for banned in ("figure", "figurine", "statue", "toy", "full body", "full-body", "feet visible", "standing pose"):
        assert banned not in lowered, f"prompt still asks for a {banned!r}: {text}"


def test_view_prompt_does_not_ask_for_a_figure():
    prompt = flux_views._prompt("", "front view", 0.5)

    _assert_no_figure_words(prompt)
    assert "never invent anatomy" in prompt.lower()
    assert "no added limbs" in prompt.lower()


def test_restyle_prompt_does_not_ask_for_a_figure():
    prompt = flux_views._restyle_prompt("", 0.5)

    _assert_no_figure_words(prompt)


def test_restyle_prompt_keeps_the_users_own_wording():
    prompt = flux_views._restyle_prompt("put it on a halloween base", 0.5)

    assert "put it on a halloween base" in prompt
    assert "original crop" in prompt.lower()


def test_portrait_uses_low_strength_and_identity_prompt(recorded, tmp_path):
    views, provider = flux_views.generate_views(
        SOURCE, str(tmp_path), STYLE, lambda *a: None, views=("front",), portrait=True
    )

    assert provider.startswith("Cloudflare")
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


def test_bfl_body_uses_flux_3_1_fields(monkeypatch):
    monkeypatch.setenv("BFL_FLUX_MODEL", "flux-3.1-image")

    body = flux_views._bfl_body("a wide landscape", _png_bytes((900, 500)), seed=7)

    assert body["images"][0].startswith("data:image/png;base64,")
    assert body["aspect_ratio"] == "match_first_image"
    assert "input_image" not in body
    assert "width" not in body and "height" not in body


def test_bfl_body_keeps_the_flux_2_shape_for_an_old_model(monkeypatch):
    monkeypatch.setenv("BFL_FLUX_MODEL", "flux-2-klein-9b")

    body = flux_views._bfl_body("a photo", _png_bytes(), seed=7)

    assert "input_image" in body
    assert body["seed"] == 7


def test_output_size_follows_the_photo_instead_of_a_square(monkeypatch):
    width, height = flux_views._output_size(_png_bytes((640, 592)))

    assert (width, height) != (1024, 1024)
    assert width >= height
    assert width % 16 == 0 and height % 16 == 0
    assert abs((width / height) - (640 / 592)) < 0.05


def test_bfl_is_tried_before_cloudflare(monkeypatch):
    monkeypatch.setenv("BFL_API_KEY", "test-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "a" * 32)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-token")

    assert flux_views.configured_providers() == ["bfl", "cloudflare"]


def test_flux_provider_env_can_pin_a_provider(monkeypatch):
    monkeypatch.setenv("BFL_API_KEY", "test-key")
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "a" * 32)
    monkeypatch.setenv("CLOUDFLARE_API_TOKEN", "test-token")
    monkeypatch.setenv("FLUX_PROVIDER", "cloudflare")

    assert flux_views._provider_order(flux_views.configured_providers()) == ["cloudflare"]
