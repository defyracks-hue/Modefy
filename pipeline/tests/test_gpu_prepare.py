from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest
import trimesh

ROOT = Path(__file__).resolve().parents[2]
DOCKER_DIR = ROOT / "docker-hi3d"
if str(DOCKER_DIR) not in sys.path:
    sys.path.insert(0, str(DOCKER_DIR))

pytest.importorskip("torch")
import gpu_prepare  # noqa: E402


def _holed_box() -> trimesh.Trimesh:
    box = trimesh.creation.box(extents=[1.0, 1.0, 1.6])
    box.apply_scale(60.0 / 1.6)
    box = box.subdivide().subdivide().subdivide()
    centers = box.triangles_center
    keep = ~((centers[:, 0] > 12.0) & (centers[:, 1] > -12.0) & (centers[:, 1] < 12.0))
    faces = box.faces[keep]
    used, inverse = np.unique(faces.reshape(-1), return_inverse=True)
    return trimesh.Trimesh(vertices=box.vertices[used], faces=inverse.reshape(-1, 3), process=False)


def test_gpu_prepare_keeps_a_closed_mesh_unchanged():
    mesh = trimesh.creation.icosphere(subdivisions=2)
    out, report = gpu_prepare.clean_and_repair(mesh, device="cpu")
    assert len(out.faces) == len(mesh.faces)
    assert out.is_watertight is True
    assert report["repair"]["defectsAfter"] == {"boundaryEdges": 0, "pinchedEdges": 0}
    assert report["gpu_prepare"]["used"] is True


def test_gpu_prepare_removes_duplicate_face_and_near_duplicate_vertex():
    box = trimesh.creation.box(extents=[1.0, 1.0, 1.0])
    faces = np.vstack([box.faces, box.faces[:1]])
    vertices = np.vstack([box.vertices, box.vertices[:1] + np.array([1e-6, 0.0, 0.0])])
    mesh = trimesh.Trimesh(vertices=vertices, faces=faces, process=False)
    out, report = gpu_prepare.clean_and_repair(mesh, device="cpu")
    assert len(out.faces) == len(box.faces)
    assert report["gpu_prepare"]["mergedVertices"] >= 1
    assert report["gpu_prepare"]["removedFaces"] >= 1
    assert out.is_watertight is True


def test_gpu_prepare_fills_a_hole_and_closes_boundary_edges():
    mesh = _holed_box()
    out, report = gpu_prepare.clean_and_repair(mesh, device="cpu")
    assert out.is_watertight is True
    assert report["repair"]["defectsBefore"]["boundaryEdges"] > 0
    assert report["repair"]["defectsAfter"] == {"boundaryEdges": 0, "pinchedEdges": 0}
    assert report["gpu_prepare"]["filledEdges"] > 0


def test_gpu_prepare_repairs_a_non_manifold_edge():
    mesh = trimesh.Trimesh(
        vertices=np.array([[0, 0, 0], [1, 0, 0], [0, 1, 0], [0, -1, 0], [0, 0, 1]], dtype=float),
        faces=np.array([[0, 1, 2], [0, 1, 3], [1, 0, 4]]),
        process=False,
    )
    out, report = gpu_prepare.clean_and_repair(mesh, device="cpu")
    assert report["gpu_prepare"]["splitVertices"] > 0
    assert report["repair"]["defectsAfter"]["pinchedEdges"] == 0
    assert out.is_watertight is True
