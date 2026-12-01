from __future__ import annotations

import numpy as np
import trimesh
from PIL import Image
from scipy import ndimage


def _normalize_mask(path: str, size: int = 512, fill: float = 0.84) -> np.ndarray:
    image = Image.open(path).convert("RGBA")
    alpha = np.array(image)[:, :, 3]
    if alpha.max() == 0:
        rgb = np.array(image.convert("RGB")).astype(np.int16)
        corners = np.concatenate([rgb[:8, :8].reshape(-1, 3), rgb[:8, -8:].reshape(-1, 3)])
        background = np.median(corners, axis=0)
        distance = np.linalg.norm(rgb - background, axis=2)
        mask = distance > 18
    else:
        mask = alpha > 24

    rows = np.where(mask.any(axis=1))[0]
    cols = np.where(mask.any(axis=0))[0]
    if not len(rows) or not len(cols):
        raise ValueError("empty silhouette")
    mask = mask[rows.min() : rows.max() + 1, cols.min() : cols.max() + 1]

    target = int(size * fill)
    height, width = mask.shape
    scale = target / max(height, width)
    new_w = max(1, round(width * scale))
    new_h = max(1, round(height * scale))
    resized = np.array(Image.fromarray((mask * 255).astype(np.uint8)).resize((new_w, new_h), Image.LANCZOS)) > 127

    canvas = np.zeros((size, size), dtype=bool)
    y0 = (size - new_h) // 2
    x0 = (size - new_w) // 2
    canvas[y0 : y0 + new_h, x0 : x0 + new_w] = resized
    return canvas


def build_hull(front_path: str, side_path: str, back_path: str | None = None, right_path: str | None = None, resolution: int = 96) -> trimesh.Trimesh:
    front = ndimage.binary_dilation(_normalize_mask(front_path), iterations=2)
    side = _normalize_mask(side_path)
    if right_path:
        right = _normalize_mask(right_path)[:, ::-1]
        overlap = (side & right).sum() / max(1, side.sum())
        if overlap > 0.55:
            side = side & right
    side = ndimage.binary_dilation(side, iterations=2)
    if back_path:
        back = ndimage.binary_dilation(_normalize_mask(back_path), iterations=2)
        if back.shape != front.shape:
            back = np.array(Image.fromarray(back.astype(np.uint8) * 255).resize((front.shape[1], front.shape[0]))) > 127
        front = front | back[::-1, :]

    res = resolution
    axis = np.linspace(-1.0, 1.0, res)
    x, y, z = np.meshgrid(axis, axis, axis, indexing="ij")
    size = front.shape[0]

    def sample(mask, a, b):
        ix = np.clip(((a + 1.0) * 0.5 * (size - 1)).round().astype(np.int32), 0, size - 1)
        iy = np.clip(((1.0 - b) * 0.5 * (size - 1)).round().astype(np.int32), 0, size - 1)
        return mask[iy, ix]

    occupied = sample(front, x, y) & sample(side, z, y)
    padded = np.pad(occupied.astype(np.float32), 1, mode="constant")
    import mcubes

    vertices, faces = mcubes.marching_cubes(padded, 0.5)
    vertices = (vertices - 1.0) / (res - 1) * 2.0 - 1.0
    mesh = trimesh.Trimesh(vertices=vertices, faces=faces, process=True)
    mesh.fix_normals()
    try:
        trimesh.smoothing.filter_humphrey(mesh, alpha=0.12, beta=0.35, iterations=4)
    except Exception:
        pass
    return mesh


def constrain(mesh: trimesh.Trimesh, front_path: str, side_path: str, back_path: str, right_path: str | None = None, resolution: int = 96) -> tuple[trimesh.Trimesh, dict]:
    hull = build_hull(front_path, side_path, back_path, right_path, resolution)
    hull.apply_transform(trimesh.transformations.rotation_matrix(np.pi / 2, [1, 0, 0]))
    lo, hi = mesh.bounds
    size = hi - lo
    center = (lo + hi) / 2
    extent = np.maximum(hull.extents, 1e-6)
    target = np.array([size[0] * 1.03, size[1] * 1.03, size[2] * 1.06], dtype=np.float64)
    hull.apply_scale(target / extent)
    hull.apply_translation(center - hull.bounds.mean(axis=0))
    try:
        clipped = trimesh.boolean.intersection([mesh, hull], engine="manifold")
    except Exception as exc:
        return mesh, {"applied": False, "reason": f"boolean failed: {exc}"}
    if clipped is None or len(clipped.faces) < 100:
        return mesh, {"applied": False, "reason": "empty intersection"}
    clipped.remove_unreferenced_vertices()
    clipped.fix_normals()
    ratio = abs(float(clipped.volume)) / max(1e-9, abs(float(mesh.volume)))
    if not clipped.is_watertight or ratio < 0.35 or ratio > 1.05:
        return mesh, {"applied": False, "reason": f"rejected hull (ratio {ratio:.2f})"}
    return clipped, {"applied": True, "ratio": round(ratio, 3)}
