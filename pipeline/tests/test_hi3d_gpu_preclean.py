import json
import os
import sys

import numpy as np
import pytest
import trimesh
from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import run_job


def _flipped_patch(mesh: trimesh.Trimesh, fraction: float = 0.02) -> trimesh.Trimesh:
    out = mesh.copy()
    count = max(1, int(len(out.faces) * fraction))
    faces = np.array(out.faces, copy=True)
    faces[:count] = faces[:count][:, ::-1]
    out.faces = faces
    return out


def test_clean_mesh_orients_a_flipped_patch():
    body = _flipped_patch(trimesh.creation.icosphere(subdivisions=3))
    assert body.is_winding_consistent is False

    cleaned = run_job.clean_mesh(body)

    assert cleaned.is_winding_consistent is True
    assert cleaned.is_watertight is True
    assert abs(float(cleaned.volume)) == pytest.approx(
        abs(float(trimesh.creation.icosphere(subdivisions=3).volume))
    )


def test_clean_mesh_never_runs_the_slow_traversal_on_a_big_mesh(monkeypatch, capsys):
    """Without the GPU helper, a large mesh must not burn minutes in trimesh."""
    monkeypatch.setattr(run_job, "_gpu_postprocess", lambda: None)
    monkeypatch.setattr(run_job, "WINDING_TRAVERSAL_FACE_LIMIT", 10)
    body = _flipped_patch(trimesh.creation.icosphere(subdivisions=3))
    called = {"count": 0}

    def boom(self, *args, **kwargs):
        called["count"] += 1

    monkeypatch.setattr(trimesh.Trimesh, "fix_normals", boom)

    run_job.clean_mesh(body)

    assert called["count"] == 0
    assert "Winding repair skipped" in capsys.readouterr().err


def _job_dir(tmp_path, options):
    Image.new("RGB", (48, 48), (90, 140, 200)).save(tmp_path / "input.png")
    (tmp_path / "job.json").write_text(
        json.dumps({"id": "gpu1", "options": options, "source": "input.png"})
    )
    return str(tmp_path)


def test_watertight_gpu_report_skips_host_repair(monkeypatch, tmp_path):
    job_dir = _job_dir(
        tmp_path,
        {"engine": "hi3d", "quality": "fine", "rig": "none", "texture": False,
         "hi3dPrepare": True, "hi3dScheduler": "euler", "heightMm": 225},
    )
    body = trimesh.creation.icosphere(subdivisions=3, radius=0.6)
    body.apply_transform(np.array([[1, 0, 0, 0], [0, 0, 1, 0], [0, -1, 0, 0], [0, 0, 0, 1]], dtype=np.float64))
    glb = tmp_path / "hi3d_refined.glb"
    body.export(str(glb))

    def fake_ensure(emit=None, **k):
        return "http://gpu.local"

    def fake_generate(image, job_dir_, emit, job_id, settings=None):
        assert settings["prepare"] is True
        assert settings["scheduler"] == "euler"
        return {
            "glb": str(glb),
            "id": "gpu1",
            "url": "http://gpu.local/jobs/gpu1",
            "prepare": {"watertight": True, "facesAfter": len(body.faces), "voxel": {"pitch": 0.6}},
            "scheduler": "FlowMatchEulerScheduler",
        }

    import hi3d_api
    import vast_hi3d

    monkeypatch.setenv("HI3D_GPU_BACKEND", "static")
    monkeypatch.setenv("HI3D_API_URL", "http://gpu.local")
    monkeypatch.setattr(hi3d_api, "configured", lambda: True)
    monkeypatch.setattr(vast_hi3d, "configured", lambda: False)
    monkeypatch.setattr(vast_hi3d, "ensure_ready", fake_ensure)
    monkeypatch.setattr(vast_hi3d, "mark_active", lambda: None)
    monkeypatch.setattr(vast_hi3d, "mark_idle", lambda: None)
    monkeypatch.setattr(hi3d_api, "generate", fake_generate)

    def boom(*a, **k):
        raise AssertionError("host voxel repair must be skipped when the GPU reports watertight")

    monkeypatch.setattr(run_job, "_repair_print_mesh", boom)

    sys.argv = [
        "run_job.py",
        "--dir", job_dir,
        "--image", os.path.join(job_dir, "input.png"),
        "--stage", "render",
    ]
    run_job.main()

    ckpt = json.loads((tmp_path / "checkpoint.json").read_text())
    assert ckpt["hi3d-refine"]["file"] == "hi3d_refined.glb"
    assert os.path.exists(os.path.join(job_dir, "model.stl"))
    assert os.path.exists(os.path.join(job_dir, "model.glb"))


def test_settings_ask_the_gpu_for_the_host_print_cap(monkeypatch):
    monkeypatch.delenv("MODEFY_HI3D_FACE_CEILING", raising=False)
    settings = run_job.hi3d_settings({"quality": "fine", "heightMm": 220})
    assert settings["prepare"] is True
    assert settings["prepare_faces"] == int(run_job.HI3D_FACE_CEILING_DEFAULT * 0.95)
    # An explicit budget is honoured (95% leaves room for the base cut's retriangulation).
    assert run_job.hi3d_settings({"quality": "fine", "hi3dTargetFaces": 100000})["prepare_faces"] == 95000
    assert run_job.hi3d_settings({"quality": "fine", "hi3dTargetFaces": 1_000_000})["prepare_faces"] == 950000
    assert "prepare_faces" not in run_job.hi3d_settings({"quality": "fine", "hi3dPrepare": False})


def test_the_hi3d_face_ceiling_comes_from_the_env(monkeypatch):
    monkeypatch.setenv("MODEFY_HI3D_FACE_CEILING", "2000000")

    assert run_job.hi3d_face_ceiling() == 2_000_000
    assert run_job.hi3d_settings({"quality": "fine"})["prepare_faces"] == 1_900_000
    # A 2M budget is no longer clamped to the old 300k print target.
    assert run_job.hi3d_settings({"quality": "fine", "hi3dTargetFaces": 2_000_000})["prepare_faces"] == 1_900_000


def test_an_invalid_face_ceiling_falls_back(monkeypatch):
    monkeypatch.setenv("MODEFY_HI3D_FACE_CEILING", "nope")

    assert run_job.hi3d_face_ceiling() == run_job.HI3D_FACE_CEILING_DEFAULT


def test_settings_carry_scheduler_prepare_and_target_mm():
    settings = run_job.hi3d_settings(
        {"quality": "fine", "hi3dScheduler": "euler", "hi3dPrepare": False, "heightMm": 225}
    )
    assert settings["scheduler"] == "euler"
    assert settings["prepare"] is False
    assert settings["target_mm"] == 225.0
    assert "scheduler" not in run_job.hi3d_settings({"quality": "fine"})
    assert run_job.hi3d_settings({"quality": "fine"})["prepare"] is True


def test_in_place_repair_report_skips_host_repair(monkeypatch, tmp_path):
    """An in-place repair is not watertight, and the host must not re-voxelize it."""
    job_dir = _job_dir(
        tmp_path,
        {"engine": "hi3d", "quality": "fine", "rig": "none", "texture": False,
         "hi3dPrepare": True, "hi3dScheduler": "euler", "heightMm": 225},
    )
    body = trimesh.creation.icosphere(subdivisions=3, radius=0.6)
    body.apply_transform(np.array([[1, 0, 0, 0], [0, 0, 1, 0], [0, -1, 0, 0], [0, 0, 0, 1]], dtype=np.float64))
    glb = tmp_path / "hi3d_refined.glb"
    body.export(str(glb))

    def fake_generate(image, job_dir_, emit, job_id, settings=None):
        return {
            "glb": str(glb),
            "id": "gpu2",
            "url": "http://gpu.local/jobs/gpu2",
            "prepare": {
                "watertight": False,
                "printReady": True,
                "inPlaceRepair": True,
                "closure": {"boundaryEdges": 0, "pinchedEdges": 7, "edgeLimit": 1500},
            },
        }

    import hi3d_api
    import vast_hi3d

    monkeypatch.setenv("HI3D_GPU_BACKEND", "static")
    monkeypatch.setenv("HI3D_API_URL", "http://gpu.local")
    monkeypatch.setattr(hi3d_api, "configured", lambda: True)
    monkeypatch.setattr(vast_hi3d, "configured", lambda: False)
    monkeypatch.setattr(vast_hi3d, "ensure_ready", lambda emit=None, **k: "http://gpu.local")
    monkeypatch.setattr(vast_hi3d, "mark_active", lambda: None)
    monkeypatch.setattr(vast_hi3d, "mark_idle", lambda: None)
    monkeypatch.setattr(hi3d_api, "generate", fake_generate)

    def boom(*a, **k):
        raise AssertionError("an in-place repaired surface must not reach the host voxel repair")

    monkeypatch.setattr(run_job, "_repair_print_mesh", boom)

    sys.argv = ["run_job.py", "--dir", job_dir, "--image", os.path.join(job_dir, "input.png"),
                "--stage", "render"]
    run_job.main()

    assert (tmp_path / "model.stl").exists()
