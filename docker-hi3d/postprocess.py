"""Print-geometry preparation that runs on the GPU box instead of the Modefy host.

The host has four cores and 7 GB, so its single-threaded voxel repair and its
per-face winding walk are its slowest export stage. Cleaning, hole closing,
orientation and decimation happen here instead, and the host skips its repair when
the result is watertight.
"""

from __future__ import annotations

import os
import time
from typing import Any

import numpy as np
import trimesh

COMPONENT_FACE_RATIO = 0.005
DEFECT_RATIO_LIMIT = float(os.environ.get("HI3D_DEFECT_RATIO_LIMIT", "0.001"))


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
            # Splitting keeps every face; the default method deletes the faces on
            # a non-manifold edge, which is what left decimated surfaces full of
            # boundary edges and unwoundable patches.
            extra = {"method": "Split Vertices"} if name == "meshing_repair_non_manifold_edges" else {}
            _try_filter(ms, name, applied, **extra)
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


def _boundary_and_pinches(mesh: trimesh.Trimesh) -> tuple[int, int]:
    """Count edges with exactly one face (holes) and edges shared by more than two."""
    edges = np.asarray(mesh.edges_sorted, dtype=np.int64)
    if len(edges) == 0:
        return 0, 0
    # Encode the vertex pair as one integer: np.unique(axis=0) on millions of
    # rows is much slower than a 1-D sort of the same keys.
    key = edges[:, 0] * (int(mesh.vertices.shape[0]) + 1) + edges[:, 1]
    _, counts = np.unique(key, return_counts=True)
    boundary = int(np.count_nonzero(counts == 1))
    pinched = int(np.count_nonzero(counts > 2))
    return boundary, pinched


def drop_specks(mesh: trimesh.Trimesh, ratio: float = COMPONENT_FACE_RATIO) -> tuple[trimesh.Trimesh, int]:
    """Drop disconnected crumbs smaller than ``ratio`` of the model.

    A generator leaves dozens of floating shards that no slicer can use and that
    keep the mesh from ever closing; the real surface is always one large piece.
    """
    if len(mesh.faces) == 0:
        return mesh, 0
    labels = trimesh.graph.connected_component_labels(mesh.face_adjacency, node_count=len(mesh.faces))
    _, counts = np.unique(labels, return_counts=True)
    keep = np.isin(labels, np.where(counts >= ratio * len(mesh.faces))[0])
    dropped = int(np.count_nonzero(~keep))
    if dropped == 0:
        return mesh, 0
    kept = mesh.submesh([np.where(keep)[0]], append=True)
    if len(kept.faces) == 0:
        return mesh, 0
    return kept, dropped


def repair_surface(mesh: trimesh.Trimesh, max_rounds: int = 3) -> tuple[trimesh.Trimesh, dict[str, Any]]:
    """Close holes and split pinched edges without touching the surface.

    Voxel remeshing replaced a handful of bad edges with a 0.5 mm staircase, so
    the defects are cleared in place instead. Hole filling re-creates the pinched
    edges it just closed, so each round splits them again; this converges to a
    fixed point well below the threshold that used to trigger the remesh.
    """
    info: dict[str, Any] = {}
    boundary, pinched = _boundary_and_pinches(mesh)
    info["defectsBefore"] = {"boundaryEdges": boundary, "pinchedEdges": pinched}
    if boundary == 0 and pinched == 0:
        return mesh, info
    work = mesh
    rounds = 0
    for rounds in range(1, max_rounds + 1):
        if boundary:
            work = close_holes(work)
        if pinched:
            try:
                ms = _pymeshlab(work)
                ms.apply_filter("meshing_repair_non_manifold_edges", method="Split Vertices")
                split = _from_pymeshlab(ms)
                if len(split.faces) > 0:
                    work = split
            except Exception:
                pass
        work.merge_vertices()
        boundary, pinched = _boundary_and_pinches(work)
        if boundary == 0 and pinched == 0:
            break
    if boundary:
        trimesh.repair.fill_holes(work)
        boundary, pinched = _boundary_and_pinches(work)
    info["repairRounds"] = rounds
    info["defectsAfter"] = {"boundaryEdges": boundary, "pinchedEdges": pinched}
    return work, info


def clipped_surface(mesh: trimesh.Trimesh, defect_ratio: float = DEFECT_RATIO_LIMIT) -> tuple[bool, dict[str, Any]]:
    """Is the surface closed enough to slice, without remeshing it?

    A real Hi3D refinement converges to ~34 open edges out of 1.5M (0.002%); the
    old gate called that broken and replaced the whole surface with a 0.5 mm
    staircase. Slicers need a shell, not a mathematically perfect one, so only a
    genuinely torn mesh (open edges above ``defect_ratio``) is remeshed.
    """
    boundary, pinched = _boundary_and_pinches(mesh)
    total = int(len(mesh.edges_unique))
    limit = max(8, int(round(defect_ratio * total)))
    info = {"boundaryEdges": boundary, "pinchedEdges": pinched, "edgeLimit": limit}
    return boundary <= limit, info


def roughness(mesh: trimesh.Trimesh) -> dict[str, Any]:
    """How faceted the surface is: axis-aligned normals and adjacent-face angles."""
    if len(mesh.faces) < 2:
        return {"axisAlignedFraction": 0.0, "medianAdjacentAngleDeg": 0.0}
    normals = np.asarray(mesh.face_normals, dtype=np.float64)
    axis_aligned = float(np.mean(np.max(np.abs(normals), axis=1) > 0.999))
    adjacency = mesh.face_adjacency
    if len(adjacency) == 0:
        return {"axisAlignedFraction": axis_aligned, "medianAdjacentAngleDeg": 0.0}
    first, second = adjacency[:, 0], adjacency[:, 1]
    cos = np.einsum("ij,ij->i", normals[first], normals[second])
    angles = np.degrees(np.arccos(np.clip(cos, -1.0, 1.0)))
    return {
        "axisAlignedFraction": round(axis_aligned, 4),
        "medianAdjacentAngleDeg": round(float(np.median(angles)), 2),
    }


SMOOTH_MIN_ADJACENT_ANGLE_DEG = float(os.environ.get("HI3D_SMOOTH_MIN_ANGLE_DEG", "2.0"))
SMOOTH_AXIS_ALIGNED_LIMIT = float(os.environ.get("HI3D_SMOOTH_MAX_AXIS_ALIGNED", "0.10"))
SMOOTH_STEPS = int(os.environ.get("HI3D_SMOOTH_STEPS", "3") or 3)


def needs_smoothing(mesh: trimesh.Trimesh) -> tuple[bool, dict[str, Any]]:
    """Smooth only a measurably rough surface, never a clean Hi3D refinement.

    Measured on real output: an untouched refinement has a 7.3 deg median angle
    between neighbouring faces and 0.5% axis-aligned normals, while a voxel
    remesh has 0.0 deg and 27-32%. Anything at or above the angle floor is real
    detail that smoothing would erode.
    """
    measured = roughness(mesh)
    # Both signals must agree: a voxel staircase is axis-aligned *and* has zero
    # angle between neighbours, while a legitimately faceted solid (a box, a
    # sheet, a machined part) is also axis-aligned but keeps sharp 90 deg edges
    # that smoothing would round off.
    rough = (
        measured["medianAdjacentAngleDeg"] < SMOOTH_MIN_ADJACENT_ANGLE_DEG
        and measured["axisAlignedFraction"] > SMOOTH_AXIS_ALIGNED_LIMIT
    )
    return rough, measured


def smooth_surface(mesh: trimesh.Trimesh, steps: int = SMOOTH_STEPS) -> tuple[trimesh.Trimesh, dict[str, Any]]:
    """Taubin smoothing: low-pass without the volume shrink of a plain Laplacian."""
    info: dict[str, Any] = {}
    if steps <= 0:
        info["smoothing"] = "disabled"
        return mesh, info
    try:
        ms = _pymeshlab(mesh)
        ms.apply_filter("apply_coord_taubin_smoothing", stepsmoothnum=int(steps))
        smoothed = _from_pymeshlab(ms)
    except Exception as exc:
        info["smoothing"] = f"skipped: {type(exc).__name__}: {exc}"
        return mesh, info
    if len(smoothed.faces) == 0:
        info["smoothing"] = "skipped: empty result"
        return mesh, info
    info["smoothing"] = {"filter": "taubin", "steps": int(steps), "faces": int(len(smoothed.faces))}
    return smoothed, info


def voxel_repair(mesh: trimesh.Trimesh, target_mm: float = 225.0) -> tuple[trimesh.Trimesh, dict[str, Any]]:
    """Voxel-remesh into a watertight solid. Last resort, never the default.

    This is what made printed models look blocky: it replaces the surface with a
    marching-cubes staircase at ``max(0.2, min(0.6, target_mm/200))`` mm. It only
    runs when ``prepare`` still cannot close the mesh after in-place repair, and
    the report says so.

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


def _traverses(faces: np.ndarray, index: np.ndarray, a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """True where ``faces[index]`` runs the shared edge from vertex ``a`` to ``b``."""
    tri = faces[index]
    return (
        ((tri[:, 0] == a) & (tri[:, 1] == b))
        | ((tri[:, 1] == a) & (tri[:, 2] == b))
        | ((tri[:, 2] == a) & (tri[:, 0] == b))
    )


def orient_faces(mesh: trimesh.Trimesh) -> tuple[trimesh.Trimesh, dict[str, Any]]:
    """Orient the face winding without trimesh's per-face walk.

    ``trimesh.repair.fix_winding`` traverses the face graph in Python one pair at a
    time and costs ~0.4 ms per face: 15.5 minutes for the 2M-face refinement of job
    mxf502f8wv5uf, all of it on the 4-core host. Winding is a parity problem on the
    same graph, so the flips are solved here from vectorised edge-direction tests
    plus one breadth-first pass per connected component. A flip set is applied only
    when it strictly reduces same-direction edges, so a non-orientable decimated
    mesh keeps the decimator's own winding. The mesh is modified in place, like
    trimesh's version.
    """
    started = time.time()
    info: dict[str, Any] = {"flipped": 0}

    def fix_inversion() -> None:
        if mesh.is_watertight and float(mesh.volume) < 0.0:
            mesh.invert()
            info["inverted"] = True

    if len(mesh.faces) < 2:
        fix_inversion()
        info["seconds"] = round(time.time() - started, 2)
        return mesh, info
    # Cheap when the mesh is already consistent, and it builds the edge cache the
    # rest of this function reads.
    if mesh.is_winding_consistent:
        fix_inversion()
        info["seconds"] = round(time.time() - started, 2)
        return mesh, info
    faces = np.asarray(mesh.faces, dtype=np.int64)
    total = len(faces)
    pairs = np.asarray(mesh.face_adjacency, dtype=np.int64)
    if len(pairs) == 0:
        fix_inversion()
        info["seconds"] = round(time.time() - started, 2)
        return mesh, info
    # face_adjacency_edges are the sorted shared vertices, aligned with the pairs.
    shared = np.asarray(mesh.face_adjacency_edges, dtype=np.int64)
    a, b = shared[:, 0], shared[:, 1]
    # Neighbours that traverse the shared edge the same way disagree, and exactly
    # one of the two must flip, so the required flip is their XOR.
    same = _traverses(faces, pairs[:, 0], a, b) == _traverses(faces, pairs[:, 1], a, b)
    # Aggressive decimation can leave the same face pair sharing two edges, and the
    # parity constraint then depends on which edge is chosen. Keep the first row
    # per pair, the same commitment trimesh's fix_winding makes.
    pair_key = pairs[:, 0] * total + pairs[:, 1]
    _, first = np.unique(pair_key, return_index=True)
    if len(first) < len(pairs):
        first.sort()
        pairs, shared, same = pairs[first], shared[first], same[first]
        a, b = shared[:, 0], shared[:, 1]

    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import breadth_first_order, connected_components

    graph = coo_matrix(
        (np.ones(len(pairs), dtype=np.int8), (pairs[:, 0], pairs[:, 1])), shape=(total, total)
    ).tocsr()
    _, labels = connected_components(graph, directed=False)
    by_label = np.argsort(labels, kind="stable")
    roots = by_label[np.r_[0, np.flatnonzero(np.diff(labels[by_label])) + 1]]

    # The flip bit of an adjacency is found by binary search on its canonical key
    # instead of a dict of millions of tuples.
    key = np.minimum(pairs[:, 0], pairs[:, 1]) * total + np.maximum(pairs[:, 0], pairs[:, 1])
    ordered = np.argsort(key)
    keys, bits = key[ordered], same[ordered]

    # A bytearray keeps the per-face parity loop (one pass over the spanning tree)
    # at list-indexing cost instead of numpy scalar cost.
    state = bytearray(total)
    for root in roots:
        order, pred = breadth_first_order(
            graph, int(root), directed=False, return_predecessors=True
        )
        # breadth_first_order marks unreachable nodes -9999 in both arrays, and
        # its predecessors are indexed by node, not by position in the order.
        valid = order >= 0
        order = order[valid]
        if len(order) < 2:
            continue
        child = order[1:]
        parent = pred[child]
        edge_key = np.minimum(parent, child) * total + np.maximum(parent, child)
        edge_bit = bits[np.searchsorted(keys, edge_key)]
        for c, p, e in zip(child.tolist(), parent.tolist(), edge_bit.tolist()):
            state[c] = state[p] ^ e
    flip = np.frombuffer(state, dtype=np.uint8)
    after = int(np.count_nonzero(same ^ flip[pairs[:, 0]] ^ flip[pairs[:, 1]]))
    before = int(np.count_nonzero(same))
    if after >= before:
        # A non-orientable mesh has no flip set that satisfies every edge; leaving
        # the decimator's own winding is better than trading 843 bad edges for
        # thousands. Only apply the orientation when it strictly improves things.
        info["skipped"] = {"before": before, "after": after}
        fix_inversion()
        info["seconds"] = round(time.time() - started, 2)
        return mesh, info
    flip = flip.astype(bool)
    flipped = int(np.count_nonzero(flip))
    if flipped:
        fixed = faces.copy()
        fixed[flip] = fixed[flip][:, ::-1]
        mesh.faces = fixed
    # Parity only fixes orientation relative to the root, so a component can end up
    # inverted as a whole. A closed mesh says which way it faces by its volume.
    fix_inversion()
    info["flipped"] = flipped
    info["seconds"] = round(time.time() - started, 2)
    return mesh, info


def _gpu_prepare_available() -> bool:
    if os.environ.get("HI3D_GPU_PREPARE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    try:
        from gpu_prepare import available

        return available()
    except Exception:
        return False


def prepare(mesh: trimesh.Trimesh, target_faces: int = 0, target_mm: float = 225.0) -> tuple[trimesh.Trimesh, dict[str, Any]]:
    started = time.time()
    faces_before = int(len(mesh.faces))
    report: dict[str, Any] = {"facesBefore": faces_before}
    step_times: dict[str, float] = {}

    def _step(name: str, step_started: float) -> float:
        now = time.time()
        step_times[name] = round(now - step_started, 2)
        return now

    step_started = time.time()
    result, dropped_planes = filter_planes(mesh)
    report["planesRemoved"] = int(dropped_planes)
    step_started = _step("filter_planes_s", step_started)

    result, specks = drop_specks(result)
    report["specksRemoved"] = int(specks)
    step_started = _step("drop_specks_s", step_started)

    gpu_report = None
    if _gpu_prepare_available():
        try:
            from gpu_prepare import clean_and_repair

            result, gpu_report = clean_and_repair(result)
            report["filters"] = gpu_report["filters"]
            report.update(gpu_report["repair"])
            report["gpu_prepare"] = gpu_report["gpu_prepare"]
            step_times["clean_s"] = gpu_report["clean_s"]
            step_times["repair_surface_s"] = gpu_report["repair_s"]
            step_started = time.time()
        except Exception as exc:
            gpu_report = None
            report["gpu_prepare"] = {"used": False, "error": f"{type(exc).__name__}: {exc}"}
    if gpu_report is None:
        result, applied = clean(result)
        report["filters"] = applied
        step_started = _step("clean_s", step_started)

        result, repair = repair_surface(result)
        report.update(repair)
        step_started = _step("repair_surface_s", step_started)

    result, oriented = orient_faces(result)
    report["orient"] = oriented
    step_started = _step("orient_s", step_started)

    rough, measured = needs_smoothing(result)
    report["roughness"] = measured
    if rough:
        result, smoothing = smooth_surface(result)
        report.update(smoothing)
    else:
        report["smoothing"] = "skipped: surface already smooth"
    step_started = _step("smooth_s", step_started)

    if gpu_report is not None and gpu_report.get("closure"):
        closure_counts = dict(gpu_report["closure"])
        unique_edges = int(closure_counts.pop("uniqueEdges", 0))
        limit = max(8, int(round(DEFECT_RATIO_LIMIT * max(0, unique_edges))))
        closure = {**closure_counts, "edgeLimit": limit}
        closed_enough = closure_counts["boundaryEdges"] <= limit
    else:
        closed_enough, closure = clipped_surface(result)
    report["closure"] = closure
    if not closed_enough:
        repaired = result
        result, info = voxel_repair(result, target_mm)
        report.update(info)
        report["voxelFallback"] = {
            "defectsBefore": closure,
            "fromFaces": int(len(repaired.faces)),
        }
    report["inPlaceRepair"] = "voxel" not in report
    step_started = _step("closure_s", step_started)

    result, decimator = decimate(result, int(target_faces))
    report["decimator"] = decimator
    if decimator:
        try:
            trimesh.repair.fill_holes(result)
        except Exception:
            pass
        result, reoriented = orient_faces(result)
        report["orientAfterDecimate"] = reoriented
    step_started = _step("decimate_s", step_started)

    result.update_faces(result.nondegenerate_faces())
    result.remove_unreferenced_vertices()
    report["facesAfter"] = int(len(result.faces))
    report["watertight"] = bool(result.is_watertight and result.is_winding_consistent)
    report["windingConsistent"] = bool(result.is_winding_consistent)
    report["hostClean"] = False
    report["printReady"] = bool(report["watertight"] or report["inPlaceRepair"])
    report["timings"] = step_times
    report["seconds"] = round(time.time() - started, 2)
    return result, report
