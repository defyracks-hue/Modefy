import json
import os
import sys

sys.path.insert(0, "/opt/modefy/pipeline")
sys.path.insert(0, "/opt/modefy/pipeline/tests")
sys.path.insert(0, "/opt/modefy/docker-hi3d")

import pytest  # noqa: F401  (ensures conftest-free import path is fine)

from test_hi3d_api import FakeWorkspace, _write_image


def test_submit_carries_scheduler_and_prepare(tmp_path, monkeypatch):
    ws = FakeWorkspace(statuses=[{"status": "done", "progress": 100, "prepare": {"watertight": True}}])
    monkeypatch.setenv("HI3D_API_URL", ws.url)
    monkeypatch.setenv("HI3D_POLL_SECONDS", "0.01")
    import hi3d_api

    out = hi3d_api.generate(
        _write_image(tmp_path), str(tmp_path), lambda *a: None, "j",
        settings={
            "resolution": 1024,
            "num_inference_steps": 25,
            "scheduler": "euler",
            "prepare": True,
            "prepare_faces": 250000,
        },
    )
    ws.close()
    body = ws.posts[0]["body"].decode("utf-8", "replace")
    assert 'name="scheduler"' in body and "euler" in body
    assert 'name="prepare"' in body
    assert 'name="prepare_faces"' in body and "250000" in body
    assert out["prepare"] == {"watertight": True}
    assert out["scheduler"] == "euler"
