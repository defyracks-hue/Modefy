from __future__ import annotations

import os
import time
from typing import Any

import numpy as np
import torch
import trimesh


def available() -> bool:
    if os.environ.get("HI3D_GPU_PREPARE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return False
    try:
        return bool(torch.cuda.is_available())
    except Exception:
        return False


def _extent(vertices: torch.Tensor) -> float:
    if vertices.numel() == 0:
        return 1.0
    lo = vertices.amin(dim=0)
    hi = vertices.amax(dim=0)
    value = float(torch.linalg.vector_norm(hi - lo).item())
    return value if value > 1e-12 else 1.0


def _merge_vertices(vertices: torch.Tensor, faces: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor, int]:
    if vertices.numel() == 0:
        return vertices, faces, 0
    tol = max(_extent(vertices) * 1e-4, 1e-9)
    q = torch.round(vertices / tol).to(torch.int64)
    qmax = int(q.abs().max().item())
    if qmax < (1 << 20):
        offset = 1 << 20
        base = 1 << 21
        key = ((q[:, 0] + offset) * base + (q[:, 1] + offset)) * base + (q[:, 2] + offset)
        unique, inverse = torch.unique(key, return_inverse=True)
        count = int(unique.numel())
    else:
        unique, inverse = torch.unique(q, dim=0, return_inverse=True)
        count = int(unique.shape[0])
    merged = torch.zeros((count, 3), dtype=vertices.dtype, device=vertices.device)
    merged.index_add_(0, inverse, vertices)
    sizes = torch.bincount(inverse, minlength=count).clamp_min(1).to(vertices.dtype)
    merged = merged / sizes[:, None]
    if faces.numel():
        faces = inverse[faces]
    return merged, faces, int(vertices.shape[0] - count)


def _compact(vertices: torch.Tensor, faces: torch.Tensor) -> tuple[torch.Tensor, torch.Tensor]:
    if faces.numel() == 0:
        return vertices[:0], faces
    used, inverse = torch.unique(faces.reshape(-1), return_inverse=True)
    return vertices[used], inverse.reshape(faces.shape)


def _clean_faces(vertices: torch.Tensor, faces: torch.Tensor) -> torch.Tensor:
    if faces.numel() == 0:
        return faces
    same = (faces[:, 0] == faces[:, 1]) | (faces[:, 1] == faces[:, 2]) | (faces[:, 0] == faces[:, 2])
    faces = faces[~same]
    if faces.numel() == 0:
        return faces
    e1 = vertices[faces[:, 1]] - vertices[faces[:, 0]]
    e2 = vertices[faces[:, 2]] - vertices[faces[:, 0]]
    area = torch.linalg.vector_norm(torch.cross(e1, e2, dim=1), dim=1)
    scale = _extent(vertices)
    faces = faces[area > scale * scale * 1e-10]
    if faces.numel() == 0:
        return faces
    canonical = torch.sort(faces, dim=1).values
    vertex_count = int(vertices.shape[0])
    if vertex_count < (1 << 21):
        key = (canonical[:, 0] * vertex_count + canonical[:, 1]) * vertex_count + canonical[:, 2]
        order = torch.argsort(key, stable=True)
        sorted_keys = key[order]
        first = torch.ones_like(sorted_keys, dtype=torch.bool)
        first[1:] = sorted_keys[1:] != sorted_keys[:-1]
        keep = torch.zeros_like(first)
        keep[order[first]] = True
    else:
        order = torch.argsort(canonical[:, 2], stable=True)
        order = order[torch.argsort(canonical[order, 1], stable=True)]
        order = order[torch.argsort(canonical[order, 0], stable=True)]
        sorted_faces = canonical[order]
        first = torch.ones(sorted_faces.shape[0], dtype=torch.bool, device=vertices.device)
        first[1:] = (sorted_faces[1:] != sorted_faces[:-1]).any(dim=1)
        keep = torch.zeros_like(first)
        keep[order[first]] = True
    return faces[keep]


def _edge_topology(vertices: torch.Tensor, faces: torch.Tensor) -> dict[str, Any]:
    face_count = int(faces.shape[0])
    if face_count == 0:
        empty = torch.zeros(0, dtype=torch.int64, device=vertices.device)
        return {"empty": True, "slot_count": 0, "counts": empty, "src": empty, "dst": empty}
    src = faces.reshape(-1)
    dst = torch.roll(faces, -1, dims=1).reshape(-1)
    lo = torch.minimum(src, dst)
    hi = torch.maximum(src, dst)
    key = lo * int(vertices.shape[0]) + hi
    order = torch.argsort(key, stable=True)
    sorted_keys = key[order]
    starts = torch.ones(sorted_keys.numel(), dtype=torch.bool, device=vertices.device)
    starts[1:] = sorted_keys[1:] != sorted_keys[:-1]
    group_starts = torch.nonzero(starts, as_tuple=False).squeeze(1)
    end = torch.tensor([sorted_keys.numel()], dtype=torch.int64, device=vertices.device)
    counts = torch.diff(torch.cat((group_starts, end)))
    edge_ids = torch.repeat_interleave(
        torch.arange(group_starts.numel(), device=vertices.device), counts
    )
    return {
        "empty": False,
        "slot_count": int(sorted_keys.numel()),
        "order": order,
        "group_starts": group_starts,
        "counts": counts,
        "edge_ids": edge_ids,
        "src": src,
        "dst": dst,
    }


def _defect_counts(topology: dict[str, Any]) -> tuple[int, int, int]:
    if topology["empty"]:
        return 0, 0, 0
    counts = topology["counts"]
    boundary = int(torch.count_nonzero(counts == 1).item())
    pinched = int(torch.count_nonzero(counts > 2).item())
    return boundary, pinched, int(counts.numel())


def _split_nonmanifold_edges(
    vertices: torch.Tensor, faces: torch.Tensor, topology: dict[str, Any]
) -> tuple[torch.Tensor, torch.Tensor, int]:
    if topology["empty"]:
        return vertices, faces, 0
    counts = topology["counts"]
    if int(torch.count_nonzero(counts > 2).item()) == 0:
        return vertices, faces, 0
    order = topology["order"]
    edge_ids = topology["edge_ids"]
    group_starts = topology["group_starts"]
    sorted_slots = order
    slot_positions = torch.arange(sorted_slots.numel(), device=vertices.device)
    repeated_starts = torch.repeat_interleave(group_starts, counts)
    rank = slot_positions - repeated_starts
    group = rank // 2
    copy_mask = (counts[edge_ids] > 2) & (group > 0)
    copy_slots = sorted_slots[copy_mask]
    if copy_slots.numel() == 0:
        return vertices, faces, 0
    face_ids = copy_slots // 3
    corners = copy_slots % 3
    slot_a = face_ids * 3 + corners
    slot_b = face_ids * 3 + ((corners + 1) % 3)
    unique_slots = torch.unique(torch.cat((slot_a, slot_b)))
    old_flat = faces.reshape(-1)
    new_vertices = vertices[old_flat[unique_slots]].clone()
    new_ids = int(vertices.shape[0]) + torch.arange(
        unique_slots.numel(), dtype=torch.int64, device=vertices.device
    )
    new_faces = faces.clone()
    flat = new_faces.reshape(-1)
    flat[unique_slots] = new_ids
    return torch.cat((vertices, new_vertices), dim=0), new_faces, int(unique_slots.numel())


def _fill_holes(
    vertices: torch.Tensor,
    faces: torch.Tensor,
    topology: dict[str, Any],
    max_hole_edges: int = 2000,
    fill_all: bool = False,
) -> tuple[torch.Tensor, torch.Tensor, int]:
    if topology["empty"]:
        return vertices, faces, 0
    counts = topology["counts"]
    boundary_mask = counts[topology["edge_ids"]] == 1
    if not bool(boundary_mask.any().item()):
        return vertices, faces, 0
    boundary_slots = topology["order"][boundary_mask]
    src = topology["src"][boundary_slots]
    dst = topology["dst"][boundary_slots]
    src_np = src.detach().cpu().numpy().astype(np.int64, copy=False)
    dst_np = dst.detach().cpu().numpy().astype(np.int64, copy=False)
    adjacency: dict[int, list[int]] = {}
    edges = list(zip(src_np.tolist(), dst_np.tolist()))
    for index, (a, b) in enumerate(edges):
        adjacency.setdefault(a, []).append(index)
        adjacency.setdefault(b, []).append(index)
    odd = [vertex for vertex, incident in adjacency.items() if len(incident) % 2]
    if odd:
        raise RuntimeError("boundary graph has odd vertex degree")
    used = [False] * len(edges)
    cycles: list[list[int]] = []
    for start_edge in range(len(edges)):
        if used[start_edge]:
            continue
        a0, b0 = edges[start_edge]
        used[start_edge] = True
        stack_v = [a0, b0]
        stack_e = [start_edge]
        circuit: list[int] = []
        while stack_v:
            vertex = stack_v[-1]
            incident = adjacency[vertex]
            while incident and used[incident[-1]]:
                incident.pop()
            if not incident:
                stack_v.pop()
                if stack_e:
                    circuit.append(stack_e.pop())
                continue
            edge_index = incident.pop()
            if used[edge_index]:
                continue
            used[edge_index] = True
            a, b = edges[edge_index]
            stack_e.append(edge_index)
            stack_v.append(b if a == vertex else a)
        if not circuit:
            continue
        vertices_in_walk = [a0]
        for edge_index in reversed(circuit):
            a, b = edges[edge_index]
            vertices_in_walk.append(b if a == vertices_in_walk[-1] else a)
        ordered = list(reversed(circuit))
        pending_vertices = [vertices_in_walk[0]]
        pending_edges: list[int] = []
        for edge_index, next_vertex in zip(ordered, vertices_in_walk[1:]):
            if next_vertex in pending_vertices:
                cut = pending_vertices.index(next_vertex)
                cycles.append(pending_edges[cut:] + [edge_index])
                pending_vertices = pending_vertices[: cut + 1]
                pending_edges = pending_edges[:cut]
            else:
                pending_edges.append(edge_index)
                pending_vertices.append(next_vertex)
    selected_edges: list[int] = []
    selected_components: list[int] = []
    for cycle in cycles:
        if len(cycle) > max_hole_edges and not fill_all:
            continue
        component_id = len(selected_components)
        for edge_index in cycle:
            selected_edges.append(edge_index)
            selected_components.append(component_id)
    if not selected_edges:
        return vertices, faces, 0
    edge_sel = torch.as_tensor(selected_edges, dtype=torch.int64, device=vertices.device)
    comp_sel = torch.as_tensor(selected_components, dtype=torch.int64, device=vertices.device)
    src_sel = src[edge_sel]
    dst_sel = dst[edge_sel]
    component_count = int(comp_sel.max().item()) + 1
    sums = torch.zeros((component_count, 3), dtype=vertices.dtype, device=vertices.device)
    sums.index_add_(0, comp_sel, vertices[src_sel])
    sums.index_add_(0, comp_sel, vertices[dst_sel])
    sizes = torch.bincount(comp_sel, minlength=component_count).clamp_min(1).to(vertices.dtype)
    centroids = sums / (sizes * 2.0)[:, None]
    centroid_ids = int(vertices.shape[0]) + comp_sel
    cap = torch.stack((dst_sel, src_sel, centroid_ids), dim=1)
    return torch.cat((vertices, centroids), dim=0), torch.cat((faces, cap), dim=0), int(edge_sel.numel())


def clean_and_repair(
    mesh: trimesh.Trimesh,
    device: str | torch.device | None = None,
    max_rounds: int = 3,
    max_hole_edges: int = 2000,
) -> tuple[trimesh.Trimesh, dict[str, Any]]:
    started = time.perf_counter()
    target = torch.device(device) if device is not None else torch.device("cuda")
    vertices = torch.as_tensor(np.asarray(mesh.vertices), dtype=torch.float32, device=target)
    faces = torch.as_tensor(np.asarray(mesh.faces), dtype=torch.int64, device=target)
    filters: list[str] = []
    clean_started = time.perf_counter()
    vertices, faces, merged = _merge_vertices(vertices, faces)
    filters.append("gpu_merge_close_vertices")
    face_count_before = int(faces.shape[0])
    faces = _clean_faces(vertices, faces)
    removed_faces = face_count_before - int(faces.shape[0])
    filters.append("gpu_remove_null_and_duplicate_faces")
    vertices, faces = _compact(vertices, faces)
    topology = _edge_topology(vertices, faces)
    vertices, faces, split = _split_nonmanifold_edges(vertices, faces, topology)
    if split:
        filters.append("gpu_repair_non_manifold_edges")
        vertices, faces = _compact(vertices, faces)
        topology = _edge_topology(vertices, faces)
    clean_elapsed = round(time.perf_counter() - clean_started, 3)
    repair_started = time.perf_counter()
    boundary, pinched, unique_edges = _defect_counts(topology)
    defects_before = {"boundaryEdges": boundary, "pinchedEdges": pinched}
    rounds = 0
    filled_edges = 0
    if boundary or pinched:
        for rounds in range(1, max_rounds + 1):
            if boundary:
                vertices, faces, filled = _fill_holes(
                    vertices, faces, topology, max_hole_edges=max_hole_edges
                )
                filled_edges += filled
                if filled:
                    topology = _edge_topology(vertices, faces)
            if pinched:
                vertices, faces, split = _split_nonmanifold_edges(vertices, faces, topology)
                if split:
                    vertices, faces = _compact(vertices, faces)
                    topology = _edge_topology(vertices, faces)
            boundary, pinched, unique_edges = _defect_counts(topology)
            if boundary == 0 and pinched == 0:
                break
        if boundary:
            vertices, faces, filled = _fill_holes(
                vertices, faces, topology, max_hole_edges=max_hole_edges, fill_all=True
            )
            filled_edges += filled
            if filled:
                topology = _edge_topology(vertices, faces)
            boundary, pinched, unique_edges = _defect_counts(topology)
    repair_elapsed = round(time.perf_counter() - repair_started, 3)
    out = trimesh.Trimesh(
        vertices=vertices.detach().cpu().numpy().astype(np.float64),
        faces=faces.detach().cpu().numpy().astype(np.int64),
        process=False,
    )
    report = {
        "filters": filters,
        "repair": {
            "defectsBefore": defects_before,
            "repairRounds": rounds,
            "defectsAfter": {"boundaryEdges": boundary, "pinchedEdges": pinched},
        },
        "clean_s": clean_elapsed,
        "repair_s": repair_elapsed,
        "closure": {
            "boundaryEdges": boundary,
            "pinchedEdges": pinched,
            "uniqueEdges": unique_edges,
        },
        "gpu_prepare": {
            "used": True,
            "device": str(target),
            "mergedVertices": merged,
            "removedFaces": removed_faces,
            "splitVertices": split,
            "filledEdges": filled_edges,
            "seconds": round(time.perf_counter() - started, 3),
        },
    }
    return out, report
