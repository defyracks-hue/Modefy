#!/usr/bin/env python3
"""Compile the Triton voxelizer kernels once, at container start.

SPARC3D voxelizes the coarse mesh with Triton kernels that are JIT-compiled on
first use. On the GB10 (sm_121) that first compile is slow enough to look like a
hang: the job logs "coarse done" and refinement never starts. Compiling here,
before any job, turns that into a startup delay that prints what it is doing,
and with ``TRITON_CACHE_DIR`` on the data volume the result is reused by every
later job on the same instance.

Any failure is reported and swallowed: this runs before the server starts, so it
must never stop the container from serving.
"""

from __future__ import annotations

import os
import sys
import time


def _log(message: str) -> None:
    print(f"[warm-triton] {message}", flush=True)


def main() -> int:
    try:
        import torch
    except Exception as exc:
        _log(f"torch unavailable ({exc}); skipping warmup")
        return 0
    if not torch.cuda.is_available():
        _log("no CUDA device visible; skipping warmup")
        return 0

    cache = os.environ.get("TRITON_CACHE_DIR")
    _log(f"device={torch.cuda.get_device_name(0)} cache={cache or '(triton default)'}")
    started = time.time()
    try:
        import trimesh
        from sparc3d.ops import adaptive_vox

        mesh = trimesh.creation.icosphere(subdivisions=3, radius=1.0)
        coords = adaptive_vox(mesh, resolution=64, target_num=80_000, device="cuda")
        torch.cuda.synchronize()
        _log(f"voxelized {len(mesh.faces)} faces -> {coords.shape[0]} voxels in {time.time() - started:.1f}s")
    except Exception as exc:
        _log(f"warmup failed after {time.time() - started:.1f}s: {type(exc).__name__}: {exc}")
        return 0
    try:
        import native_sparse

        x = torch.randn(128, 128, device="cuda", dtype=torch.float16)
        w = native_sparse.pack_weight(torch.randn(128, 3, 3, 3, 128, device="cuda", dtype=torch.float16))
        src = torch.zeros((27, 128), device="cuda", dtype=torch.int32)
        src += torch.arange(128, device="cuda", dtype=torch.int32)
        native_sparse.triton_subm_conv3d(x, w, None, src)
        torch.cuda.synchronize()
        _log("native sparse kernel warm")
    except Exception as exc:
        _log(f"native sparse warmup skipped: {type(exc).__name__}: {exc}")
    try:
        import hi3d_fp8

        qx = torch.randn(64, 256, device="cuda", dtype=torch.float16)
        hi3d_fp8.row_quantize(qx)
        torch.cuda.synchronize()
        _log("fp8 quantization kernel warm")
    except Exception as exc:
        _log(f"fp8 quant warmup skipped: {type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
