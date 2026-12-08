"""Print-geometry preparation that runs on the GPU box instead of the Modefy host.

The host has four cores and 7 GB, so its single-threaded voxel repair is its
slowest export stage. Cleaning, hole closing and (where wheels exist) decimation
happen here instead, and the host skips its repair when the result is watertight.
"""

from __future__ import annotations

import os
import time
from typing import Any

import numpy as np
import trimesh

COMPONENT_FACE_RATIO = 0.005


def _component_face_sets(mesh: trimesh.Trimesh) -> list[np.ndarray]:
    labels = trimesh.graph.connected_component_labels(
        mesh.face_adjacency, node_count=len(mesh.faces)
    )
    return [np.where(labels == label)[0] for label in np.unique(labels)]


def filter_planes(mesh: trimesh.Trimesh) -> tuple[trimesh.Trimesh, int]:
    """Drop flat components that span the footprint, such as a generator's back-plate.

    Keeping one inflates the bounding box (a 90 mm figurine measures 490 mm) and
    makes the scaled print a flat slab.
    """
    if len(mesh.faces) == 0:
        return mesh, 0
    lo, hi = mesh.bounds
    ext = hi - lo
    keep = np.ones(len(mesh.faces), dtype=bool)
    dropped = 0
    for faces in _component_face_sets(mesh):
        points = mesh.vertices[np.unique(mesh.faces[faces])]
        size = points.max(axis=0) - points.min(axis=0)
        flat_xy = size[2] < 0.02 * ext[2] and size[0] > 0.5 * ext[0] and size[1] > 0.5 * ext[1]
        flat_yz = size[1] < 0.02 * ext[1] and size[0] > 0.5 * ext[0] and size[2] > 0.5 * ext[2]
        big_plate = size[0] > 0.8 * ext[0] and size[1] > 0.8 * ext[1] and size[2] < 0.05 * max(ext[0], ext[1])
        if flat_xy or flat_yz or big_plate:
            keep[faces] = False
            dropped += 1
    if keep.all():
        return mesh, 0
    kept = mesh.submesh([np.where(keep)[0]], append=True)
    if len(kept.faces) == 0:
        return mesh, 0
    return kept, dropped


def _pymeshlab(mesh: trimesh.Trimesh):
    import pymeshlab

    ms = pymeshlab.MeshSet()
    ms.add_mesh(pymeshlab.Mesh(vertex_matrix=mesh.vertices, face_matrix=mesh.faces))
    return ms


def _from_pymeshlab(ms) -> trimesh.Trimesh:
    out = ms.current_mesh()
    return trimesh.Trimesh(
        vertices=out.vertex_matrix(), faces=out.face_matrix(), process=False
    )


def _try_filter(ms, name: str, applied: list[str], **kwargs) -> bool:
    try:
        ms.apply_filter(name, **kwargs)
    except Exception:
        return False
    applied.append(name)
    return True


def clean(mesh: trimesh.Trimesh) -> tuple[trimesh.Trimesh, list[str]]:
    """Merge duplicates, drop degenerate faces, and make winding consistent.

    Filters go through three ordered passes because a repair can expose new
    duplicates, and every name is the versioned ``meshing_*`` form this
    pymeshlab release dispatches (the bare names raise "Filter does not exist").
    """
    applied: list[str] = []
    try:
        ms = _pymeshlab(mesh)
        for name in (
            "meshing_merge_close_vertices",
            "meshing_remove_duplicate_faces",
            "meshing_remove_duplicate_vertices",
            "meshing_remove_null_faces",
            "meshing_remove_folded_faces",
            "meshing_repair_non_manifold_edges",
            "meshing_repair_non_manifold_vertices",
            "meshing_re_orient_faces_coherently",
        ):
            _try_filter(ms, name, applied)
        _try_filter(ms, "meshing_merge_close_vertices", applied)
        out = _from_pymeshlab(ms)
        if len(out.faces) > 0:
            return out, applied
    except Exception:
        pass
    out = mesh.copy()
    out.merge_vertices()
    out.update_faces(out.nondegenerate_faces())
    out.update_faces(out.unique_faces())
    out.remove_unreferenced_vertices()
    try:
        out.fix_normals()
    except Exception:
        pass
    return out, ["trimesh-fallback"]


def close_holes(mesh: trimesh.Trimesh, max_hole_edges: int = 2000) -> trimesh.Trimesh:
    try:
        ms = _pymeshlab(mesh)
        ms.apply_filter("meshing_close_holes", maxholesize=max_hole_edges)
        out = _from_pymeshlab(ms)
    except Exception:
        return mesh
    return out if len(out.faces) > 0 else mesh


def decimate(mesh: trimesh.Trimesh, target: int) -> tuple[trimesh.Trimesh, str]:
    """Decimate only when fast_simplification is importable (it has no aarch64 wheel).

    pymeshlab's quadric filter took 80 s on a 2M-face mesh against 3 s for
    fast_simplification, so it is never worth using here; when neither is
    available the mesh is returned untouched and the host caps it cheaply.
    """
    if target <= 0 or len(mesh.faces) <= target:
        return mesh, ""
    try:
        import fast_simplification

        reduction = 1.0 - float(target) / float(len(mesh.faces))
        verts, faces = fast_simplification.simplify(
            np.asarray(mesh.vertices, dtype=np.float32),
            np.asarray(mesh.faces, dtype=np.int32),
            target_reduction=min(0.99, max(0.01, reduction)),
        )
        if len(faces) > 0:
            return trimesh.Trimesh(vertices=verts, faces=faces, process=False), "fast_simplification"
    except Exception:
        pass
    return mesh, ""


VOXEL_CELL_BUDGET = int(os.environ.get("HI3D_PREPARE_CELL_BUDGET", "200000000") or 200_000_000)


def _fit_pitch(extent, requested: float) -> float | None:
    pitch = float(requested)
    while pitch <= 64:
        grid = [max(1, int(round(float(x) / pitch))) for x in extent]
        if grid[0] * grid[1] * grid[2] <= VOXEL_CELL_BUDGET:
            return pitch
        pitch *= 1.15
    return None


def voxel_repair(mesh: trimesh.Trimesh, target_mm: float = 225.0) -> tuple[trimesh.Trimesh, dict[str, Any]]:
    """Voxel-remesh into a watertight solid at full print pitch.

    The host runs this same repair but must coarsen it to fit 7 GB, which gave a
    735k-face non-watertight result in 49 s. Here, at 0.56 mm on the rental's
    ~123 GB, it takes 36 s and comes out watertight at 2.47M faces.

    Hi3D exports in normalized units (~1.6 tall), so the mesh is scaled to
    ``target_mm`` first; a pitch derived from millimetres applied to that unit
    space is hundreds of times too coarse and collapses the model.
    """
    info: dict[str, Any] = {}
    height = float(mesh.extents[2]) if len(mesh.extents) else 0.0
    if height <= 1e-9:
        info["voxel"] = "skipped: flat mesh"
        return mesh, info
    work = mesh.copy()
    scale = float(target_mm) / height
    work.apply_scale(scale)
    requested = max(0.2, min(0.6, float(target_mm) / 200.0))
    pitch = _fit_pitch(work.extents, requested)
    if pitch is None:
        info["voxel"] = "skipped: grid too large"
        return mesh, info
    started = time.time()
    before = mesh.extents.copy()
    voxels = work.voxelized(pitch=pitch).fill()
    # Marching cubes clips the surface at the grid boundary, leaving open edges;
    # one empty cell of padding closes them. The few non-manifold edges that
    # remain come from degenerate cells: drop those faces, then fill the loops.
    padded = np.pad(voxels.matrix, 1, constant_values=False)
    remeshed = trimesh.voxel.VoxelGrid(padded, transform=voxels.transform).marching_cubes
    broken = trimesh.repair.broken_faces(remeshed)
    keep = np.ones(len(remeshed.faces), dtype=bool)
    if len(broken):
        keep[np.asarray(broken, dtype=np.int64)] = False
    out = trimesh.Trimesh(vertices=remeshed.vertices, faces=remeshed.faces[keep], process=False)
    out.remove_unreferenced_vertices()
    try:
        trimesh.repair.fill_holes(out)
    except Exception:
        pass
    try:
        out.fix_normals()
    except Exception:
        pass
    if len(out.faces) < 0.05 * len(mesh.faces) or float(out.extents[2]) <= 0:
        info["voxel"] = "discarded: repair collapsed the mesh"
        return mesh, info
    out.apply_scale(float(before[2]) / float(out.extents[2]))
    info["voxel"] = {"pitch": round(pitch, 3), "faces": int(len(out.faces)),
                     "seconds": round(time.time() - started, 1)}
    return out, info


def prepare(mesh: trimesh.Trimesh, target_faces: int = 0, target_mm: float = 225.0) -> tuple[trimesh.Trimesh, dict[str, Any]]:
    started = time.time()
    faces_before = int(len(mesh.faces))
    report: dict[str, Any] = {"facesBefore": faces_before}

    result, dropped = filter_planes(mesh)
    report["planesRemoved"] = int(dropped)

    result, applied = clean(result)
    report["filters"] = applied

    result = close_holes(result)
    if not (result.is_watertight and result.is_winding_consistent):
        result, info = voxel_repair(result, target_mm)
        report.update(info)
    result, decimator = decimate(result, int(target_faces))
    report["decimator"] = decimator

    result.update_faces(result.nondegenerate_faces())
    result.remove_unreferenced_vertices()
    report["facesAfter"] = int(len(result.faces))
    report["watertight"] = bool(result.is_watertight and result.is_winding_consistent)
    report["seconds"] = round(time.time() - started, 2)
    return result, report
