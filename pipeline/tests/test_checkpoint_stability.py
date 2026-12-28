import json
import os
import sys

import numpy as np
import trimesh
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import run_job


def _setup(tmp_path):
    Image.new("RGB", (48, 48), (30, 90, 160)).save(tmp_path / "input.png")
    (tmp_path / "job.json").write_text(
        json.dumps({"id": "ck1", "options": {"engine": "hi3d", "quality": "fine"}, "source": "input.png"})
    )
    return str(tmp_path)


def test_checkpoint_survives_a_new_presentation_setting(monkeypatch, tmp_path):
    job_dir = _setup(tmp_path)
    image = os.path.join(job_dir, "input.png")
    current = run_job.hi3d_settings({"engine": "hi3d", "quality": "fine"})
    # The release before prepare_faces existed hashed every key it sent, so a
    # checkpoint from that release must still be found by the candidate keys.
    old = {k: v for k, v in current.items() if k != "prepare_faces"}
    assert old != current

    body = trimesh.creation.icosphere(subdivisions=2, radius=1.0)
    glb = tmp_path / "hi3d_refined.glb"
    body.export(str(glb))

    old_key = run_job._fingerprint("hi3d-refine", {"engine": "hi3d", "settings": old}, [image])
    run_job._checkpoint_put(job_dir, "hi3d-refine", old_key, str(glb), url="http://gpu/j1")

    key = run_job._refine_key_candidates(current, [image])
    assert run_job._checkpoint_get(job_dir, "hi3d-refine", key) is not None, (
        "a checkpoint written before a presentation-only setting was added must still match"
    )


def test_presentation_setting_does_not_change_the_refine_key():
    image = "/tmp/does-not-exist.png"
    base = run_job.hi3d_settings({"engine": "hi3d", "quality": "fine"})
    toggled = dict(base, prepare=False, target_mm=300.0)
    assert run_job._refine_key(base, [image]) == run_job._refine_key(toggled, [image])


def test_generation_setting_does_change_the_refine_key():
    image = "/tmp/does-not-exist.png"
    base = run_job.hi3d_settings({"engine": "hi3d", "quality": "fine"})
    changed = dict(base, resolution=512)
    assert run_job._refine_key(base, [image]) != run_job._refine_key(changed, [image])
    rescheduled = dict(base, scheduler="euler")
    assert run_job._refine_key(base, [image]) != run_job._refine_key(rescheduled, [image])


def test_fresh_hi3d_job_calls_generate(monkeypatch, tmp_path):
    job_dir = _setup(tmp_path)
    image = os.path.join(job_dir, "input.png")
    calls = {"generate": 0}

    def fake_generate(image, job_dir_, emit, job_id, settings=None):
        calls["generate"] += 1
        glb = tmp_path / "out.glb"
        body = trimesh.creation.icosphere(subdivisions=2, radius=0.6)
        body.apply_transform(np.array([[1, 0, 0, 0], [0, 0, 1, 0], [0, -1, 0, 0], [0, 0, 0, 1]], dtype=np.float64))
        body.export(str(glb))
        return {"glb": str(glb), "id": "j", "url": "http://gpu/j", "prepare": {"watertight": True}}

    import hi3d_api
    import vast_hi3d

    monkeypatch.setenv("HI3D_GPU_BACKEND", "static")
    monkeypatch.setenv("HI3D_API_URL", "http://gpu.local")
    monkeypatch.setattr(hi3d_api, "configured", lambda: True)
    monkeypatch.setattr(vast_hi3d, "configured", lambda: False)
    monkeypatch.setattr(vast_hi3d, "ensure_ready", lambda **k: "http://gpu.local")
    monkeypatch.setattr(vast_hi3d, "mark_active", lambda: None)
    monkeypatch.setattr(vast_hi3d, "mark_idle", lambda: None)
    monkeypatch.setattr(hi3d_api, "generate", fake_generate)

    sys.argv = ["run_job.py", "--dir", job_dir, "--image", image, "--stage", "render"]
    run_job.main()

    assert calls["generate"] == 1, "a fresh job must reach hi3d_generate, not die on an undefined name"
    assert os.path.exists(os.path.join(job_dir, "model.stl"))


def test_legacy_sidecar_without_new_keys_still_adopts(monkeypatch, tmp_path):
    job_dir = _setup(tmp_path)
    image = os.path.join(job_dir, "input.png")
    body = trimesh.creation.icosphere(subdivisions=2, radius=0.6)
    body.apply_transform(np.array([[1, 0, 0, 0], [0, 0, 1, 0], [0, -1, 0, 0], [0, 0, 0, 1]], dtype=np.float64))
    glb = tmp_path / "hi3d_refined.glb"
    body.export(str(glb))

    current = run_job.hi3d_settings({"engine": "hi3d", "quality": "fine"})
    legacy = {k: v for k, v in current.items() if k not in ("prepare", "target_mm")}
    (tmp_path / "hi3d_refined.glb.json").write_text(
        json.dumps({"input": run_job._file_digest(image), "settings": legacy, "url": "http://old"})
    )

    import hi3d_api
    import vast_hi3d

    def boom(*a, **k):
        raise AssertionError("must adopt the legacy sidecar, not call the GPU")

    monkeypatch.setattr(hi3d_api, "configured", lambda: True)
    monkeypatch.setattr(vast_hi3d, "configured", lambda: False)
    monkeypatch.setattr(vast_hi3d, "ensure_ready", boom)
    monkeypatch.setattr(hi3d_api, "generate", boom)

    sys.argv = ["run_job.py", "--dir", job_dir, "--image", image, "--stage", "render", "--resume"]
    run_job.main()
    assert os.path.exists(os.path.join(job_dir, "model.glb"))
