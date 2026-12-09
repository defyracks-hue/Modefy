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


def _staircase(sphere: trimesh.Trimesh, pitch: float) -> trimesh.Trimesh:
    work = sphere.copy()
    work.apply_scale(60.0 / float(work.extents[2]))
    return work.voxelized(pitch=pitch).fill().marching_cubes


def test_roughness_separates_a_staircase_from_real_detail():
    detail = trimesh.creation.icosphere(subdivisions=3)
    staircase = _staircase(detail, 1.0)
    hidden, natural = postprocess.needs_smoothing(detail)
    blocky, measured = postprocess.needs_smoothing(staircase)
    assert hidden is False, natural
    assert blocky is True, measured


def test_a_faceted_part_is_not_smoothed():
    """A box is axis-aligned but its 90 deg edges are intended, not a staircase."""
    need, measured = postprocess.needs_smoothing(trimesh.creation.box(extents=[1, 1, 1]))
    assert need is False, measured


def test_smoothing_flattens_a_staircase_without_collapsing_it():
    staircase = _staircase(trimesh.creation.icosphere(subdivisions=2), 1.0)
    smoothed, info = postprocess.smooth_surface(staircase.copy())
    assert isinstance(info["smoothing"], dict), info
    assert len(smoothed.faces) == len(staircase.faces)
    before = postprocess.roughness(staircase)["axisAlignedFraction"]
    after = postprocess.roughness(smoothed)["axisAlignedFraction"]
    assert after < before, (before, after)


def test_prepare_preserves_the_surface_instead_of_voxelizing_it():
    """The blockiness came from voxelizing a mesh that only had a few bad edges."""
    mesh = trimesh.creation.icosphere(subdivisions=3)
    out, report = postprocess.prepare(mesh.copy(), target_faces=0, target_mm=60.0)
    assert report["inPlaceRepair"] is True, report
    assert "voxel" not in report, report
    assert report["printReady"] is True, report
    assert len(out.faces) == len(mesh.faces)


def test_prepare_still_voxelizes_a_mesh_it_cannot_close(monkeypatch):
    """If closing fails outright, the voxel remesh is still there as last resort."""
    mesh = _holed_box()
    monkeypatch.setattr(postprocess, "close_holes", lambda m, *a, **k: m)
    out, report = postprocess.prepare(mesh, target_faces=0, target_mm=60.0)
    assert report["inPlaceRepair"] is False, report
    assert report["voxelFallback"]["fromFaces"] > 0, report
    assert isinstance(report.get("voxel"), dict), report
    assert out.is_watertight, report


def _flipped_patch(mesh: trimesh.Trimesh, fraction: float = 0.02) -> trimesh.Trimesh:
    """A mesh whose first faces are wound the wrong way, like a filled hole."""
    out = mesh.copy()
    count = max(1, int(len(out.faces) * fraction))
    faces = np.array(out.faces, copy=True)
    faces[:count] = faces[:count][:, ::-1]
    out.faces = faces
    return out


def test_orient_faces_repairs_a_flipped_patch():
    mesh = trimesh.creation.icosphere(subdivisions=3)
    broken = _flipped_patch(mesh)
    assert broken.is_winding_consistent is False

    fixed, info = postprocess.orient_faces(broken)

    assert info["flipped"] > 0, info
    assert fixed.is_winding_consistent is True
    assert fixed.is_watertight is True
    assert len(fixed.faces) == len(mesh.faces)
    assert abs(float(fixed.volume)) == pytest.approx(abs(float(mesh.volume)))


def test_orient_faces_is_a_noop_on_a_consistent_mesh():
    mesh = trimesh.creation.icosphere(subdivisions=2)
    before = np.array(mesh.faces, copy=True)

    out, info = postprocess.orient_faces(mesh)

    assert info["flipped"] == 0
    assert np.array_equal(out.faces, before)


def test_orient_faces_flips_a_consistent_inside_out_mesh():
    mesh = trimesh.creation.icosphere(subdivisions=2)
    mesh.invert()
    assert mesh.is_winding_consistent is True
    assert float(mesh.volume) < 0.0

    out, info = postprocess.orient_faces(mesh)

    assert info.get("inverted") is True, info
    assert float(out.volume) > 0.0
    assert out.is_winding_consistent is True


def test_prepare_caps_faces_and_orients_before_handing_the_mesh_back():
    """The host must not have to decimate or re-orient what the GPU already did."""
    pytest.importorskip("fast_simplification")
    mesh = _flipped_patch(trimesh.creation.icosphere(subdivisions=4))

    out, report = postprocess.prepare(mesh, target_faces=2000, target_mm=60.0)

    assert report["decimator"] == "fast_simplification", report
    assert len(out.faces) <= 2200, report
    assert out.is_winding_consistent is True, report
    assert report["windingConsistent"] is True, report


def test_prepare_reports_the_closure_it_measured():
    out, report = postprocess.prepare(trimesh.creation.icosphere(subdivisions=3), target_faces=0, target_mm=60.0)
    closure = report["closure"]
    assert set(closure) == {"boundaryEdges", "pinchedEdges", "edgeLimit"}, closure
    assert closure["boundaryEdges"] <= closure["edgeLimit"], closure
