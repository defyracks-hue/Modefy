from __future__ import annotations

import sys
from pathlib import Path

import pytest
import numpy as np
import trimesh

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "docker-hi3d", ROOT / "pipeline"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import server  # noqa: E402
import postprocess  # noqa: E402


class _StubScheduler:
    num_inference_steps = 25
    sigma_min = 0.001
    time_rescale_factor = 1.0
    order = 2

    def __init__(self, **kwargs):
        self.kwargs = kwargs


class _FallbackScheduler(_StubScheduler):
    order = 1


class _Pipeline:
    def __init__(self, scheduler):
        self.scheduler = scheduler


def test_select_scheduler_swaps_to_euler_and_keeps_settings(monkeypatch):
    import types

    heun = _StubScheduler()
    heun.num_inference_steps = 30
    heun.time_rescale_factor = 2.0
    pipeline = _Pipeline(heun)

    module = types.ModuleType("sparc3d.schedulers.flow_match_euler")
    module.FlowMatchEulerScheduler = _FallbackScheduler
    monkeypatch.setitem(sys.modules, "sparc3d", types.ModuleType("sparc3d"))
    monkeypatch.setitem(sys.modules, "sparc3d.schedulers", types.ModuleType("sparc3d.schedulers"))
    monkeypatch.setitem(sys.modules, "sparc3d.schedulers.flow_match_euler", module)

    name = server._select_scheduler(pipeline, "euler")

    assert isinstance(pipeline.scheduler, _FallbackScheduler)
    assert name == "FlowMatchEulerScheduler"
    assert pipeline.scheduler is not heun
    assert pipeline.scheduler.kwargs["num_inference_steps"] == 30
    assert pipeline.scheduler.kwargs["time_rescale_factor"] == 2.0
    assert pipeline.scheduler.kwargs["sigma_min"] == 0.001


def test_select_scheduler_default_keeps_configured_scheduler():
    heun = _StubScheduler()
    pipeline = _Pipeline(heun)
    before = id(pipeline.scheduler)
    assert server._select_scheduler(pipeline, "heun") == "_StubScheduler"
    assert server._select_scheduler(pipeline, "") == "_StubScheduler"
    assert server._select_scheduler(pipeline, "bogus") == "_StubScheduler"
    assert id(pipeline.scheduler) == before


def _plated_box() -> trimesh.Trimesh:
    body = trimesh.creation.box(extents=[0.4, 0.4, 1.0])
    body.apply_translation([0, 0, 0.5])
    plate = trimesh.creation.box(extents=[1.0, 1.0, 0.01])
    plate.apply_translation([0, 0, 0.005])
    return trimesh.util.concatenate([body, plate])


def _holed_box() -> trimesh.Trimesh:
    box = trimesh.creation.box(extents=[1.0, 1.0, 1.6])
    box.apply_scale(60.0 / 1.6)
    box = box.subdivide().subdivide().subdivide()
    centers = box.triangles_center
    keep = ~((centers[:, 0] > 12.0) & (centers[:, 1] > -12.0) & (centers[:, 1] < 12.0))
    faces = box.faces[keep]
    used, inverse = np.unique(faces.reshape(-1), return_inverse=True)
    return trimesh.Trimesh(vertices=box.vertices[used], faces=inverse.reshape(-1, 3), process=False)


def test_filter_planes_drops_a_flat_full_footprint_component():
    mesh = _plated_box()
    filtered, dropped = postprocess.filter_planes(mesh)
    assert dropped == 1
    assert filtered.extents[2] == pytest.approx(1.0, abs=0.05)
    assert len(filtered.faces) < len(mesh.faces)


def test_filter_planes_keeps_a_single_body():
    body = trimesh.creation.icosphere(radius=0.5)
    filtered, dropped = postprocess.filter_planes(body)
    assert dropped == 0
    assert len(filtered.faces) == len(body.faces)


def test_decimate_reaches_the_face_target():
    mesh = trimesh.creation.icosphere(subdivisions=4)
    out, method = postprocess.decimate(mesh, 500)
    assert method
    assert len(out.faces) <= len(mesh.faces)
    assert abs(len(out.faces) - 500) < 0.2 * len(mesh.faces)


def test_prepare_reports_what_it_did():
    mesh = _plated_box()
    out, report = postprocess.prepare(mesh, target_faces=0)
    assert report["planesRemoved"] == 1
    assert report["facesAfter"] == len(out.faces)
    assert report["facesAfter"] < report["facesBefore"]
    assert "seconds" in report


def test_prepare_returns_a_watertight_mesh_from_an_open_one():
    mesh = _holed_box()
    assert not mesh.is_watertight
    out, report = postprocess.prepare(mesh, target_faces=0, target_mm=60.0)
    assert out.is_watertight
    assert report["watertight"] is True
    assert report["facesAfter"] == len(out.faces)


def test_voxel_repair_closes_a_mesh_hole_filling_cannot(monkeypatch):
    mesh = _holed_box()
    monkeypatch.setattr(postprocess, "close_holes", lambda m, *a, **k: m)
    out, report = postprocess.prepare(mesh, target_faces=0, target_mm=60.0)
    assert isinstance(report.get("voxel"), dict)
    assert out.is_watertight
    assert out.extents[2] == pytest.approx(60.0, rel=0.1)
    assert len(out.faces) > 100


def test_voxel_repair_rejects_a_collapsed_result(monkeypatch):
    mesh = _holed_box()
    tiny = trimesh.creation.box(extents=[1, 1, 1])

    class _Voxels:
        points = [[0, 0, 0]]
        matrix = np.zeros((2, 2, 2), dtype=bool)
        transform = np.eye(4)

        def fill(self):
            return self

        @property
        def marching_cubes(self):
            return tiny

    class _VoxelGrid:
        def __init__(self, *a, **k):
            self.marching_cubes = tiny

    monkeypatch.setattr(trimesh.Trimesh, "voxelized", lambda self, pitch: _Voxels())
    monkeypatch.setattr(trimesh.voxel, "VoxelGrid", _VoxelGrid)
    out, info = postprocess.voxel_repair(mesh, 60.0)
    assert out is mesh
    assert info["voxel"] == "discarded: repair collapsed the mesh"
