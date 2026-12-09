import os
import sys

import numpy as np
import trimesh

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import run_job


def test_precleaned_mesh_skips_the_voxel_repair(monkeypatch, tmp_path):
    # A Y-up solid at Hi3D's ~1.6-unit scale.
    body = trimesh.creation.icosphere(subdivisions=3, radius=0.6)
    body.apply_transform(np.array([[1, 0, 0, 0], [0, 0, 1, 0], [0, -1, 0, 0], [0, 0, 0, 1]], dtype=np.float64))
    assert body.is_watertight

    called = {"repair": 0}

    def boom(*a, **k):
        called["repair"] += 1
        raise AssertionError("the voxel repair must not run on a precleaned mesh")

    monkeypatch.setattr(run_job, "_repair_print_mesh", boom)

    stats, files = run_job._finalize_export(
        body.copy(), {"rig": "none", "texture": False}, str(tmp_path), 100, False, 1.0, None,
        __import__("time").time(), 1024, "", "Hi3D v1.0", {}, precleaned=True,
    )

    assert called["repair"] == 0
    assert os.path.exists(os.path.join(tmp_path, "model.stl"))
    assert os.path.exists(os.path.join(tmp_path, "model.glb"))
    assert stats["heightMm"] == 100.0


def test_not_precleaned_still_runs_the_repair(monkeypatch, tmp_path):
    body = trimesh.creation.icosphere(subdivisions=3, radius=0.6)
    called = {"repair": 0}
    real = run_job._repair_print_mesh

    def counted(mesh, *a, **k):
        called["repair"] += 1
        return real(mesh, *a, **k)

    monkeypatch.setattr(run_job, "_repair_print_mesh", counted)
    run_job._finalize_export(
        body.copy(), {"rig": "none", "texture": False}, str(tmp_path), 100, False, 1.0, None,
        __import__("time").time(), 1024, "", "Hi3D v1.0", {},
    )
    assert called["repair"] == 1


def test_gpu_oriented_mesh_skips_the_host_clean(monkeypatch, tmp_path):
    body = trimesh.creation.icosphere(subdivisions=3, radius=0.6)

    def boom(*a, **k):
        raise AssertionError("a GPU-cleaned and oriented mesh must not be cleaned again")

    monkeypatch.setattr(run_job, "clean_mesh", boom)

    stats, files = run_job._finalize_export(
        body.copy(), {"rig": "none", "texture": False}, str(tmp_path), 100, False, 1.0, None,
        __import__("time").time(), 1024, "", "Hi3D v1.0", {}, precleaned=True, skip_host_clean=True,
    )

    assert os.path.exists(os.path.join(tmp_path, "model.stl"))
    assert os.path.exists(os.path.join(tmp_path, "model.glb"))
    assert stats["heightMm"] == 100.0


def test_precleaned_but_unoriented_mesh_still_cleans(monkeypatch, tmp_path):
    body = trimesh.creation.icosphere(subdivisions=3, radius=0.6)
    called = {"clean": 0}
    real = run_job.clean_mesh

    def counted(mesh):
        called["clean"] += 1
        return real(mesh)

    monkeypatch.setattr(run_job, "clean_mesh", counted)
    run_job._finalize_export(
        body.copy(), {"rig": "none", "texture": False}, str(tmp_path), 100, False, 1.0, None,
        __import__("time").time(), 1024, "", "Hi3D v1.0", {}, precleaned=True,
    )
    assert called["clean"] == 1
