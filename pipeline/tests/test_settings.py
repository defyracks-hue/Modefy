import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import run_job


def test_portrait_preset_uses_high_fidelity_shape_and_texture():
    settings = run_job.hunyuan_detail_settings({"quality": "portrait", "texture": True})

    assert settings["steps"] == 50
    assert settings["octree_resolution"] == 384
    assert settings["max_faces"] == 200000
    assert settings["texture"] is True
    assert settings["texture_views"] == run_job.PORTRAIT_TEXTURE_VIEWS
    assert settings["texture_resolution"] == run_job.PORTRAIT_TEXTURE_RESOLUTION
    assert settings["texture_downsample"] is False


def test_existing_presets_are_unchanged():
    balanced = run_job.hunyuan_detail_settings({"quality": "balanced"})
    high = run_job.hunyuan_detail_settings({"quality": "high"})

    assert balanced["octree_resolution"] == 320
    assert balanced["texture_views"] == 6
    assert balanced["texture_resolution"] == 512
    assert balanced["texture_downsample"] is True
    assert high["max_faces"] == run_job.PRINT_TARGET_FACES
    assert high["texture_downsample"] is False


def test_unknown_quality_falls_back_to_balanced():
    settings = run_job.hunyuan_detail_settings({"quality": "nonsense"})

    assert settings["octree_resolution"] == 320


def test_environment_can_override_portrait_texture(monkeypatch):
    monkeypatch.setenv("HY3D_TEXTURE_VIEWS", "6")
    monkeypatch.setenv("HY3D_TEXTURE_RESOLUTION", "512")

    settings = run_job.hunyuan_detail_settings({"quality": "portrait"})

    assert settings["texture_views"] == 6
    assert settings["texture_resolution"] == 512