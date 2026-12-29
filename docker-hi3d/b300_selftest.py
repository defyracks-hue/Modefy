#!/usr/bin/env python3
"""GPU self-test for the B300 runtime: Triton warmup, SDPA shim and FP8 linear.

Run once on a B300 sandbox before a job (pipeline/modal_hi3d.py prewarm). Exits
non-zero if the GPU stack or the FP8 linear probe fails.
"""
from __future__ import annotations

import time


def main() -> int:
    import torch

    if not torch.cuda.is_available():
        print("SELFTEST_FAIL no CUDA device")
        return 1
    print("device", torch.cuda.get_device_name(0), "capability", torch.cuda.get_device_capability(0), flush=True)
    print("arch", torch.cuda.get_arch_list(), flush=True)

    try:
        import warm_triton

        warm_triton.main()
    except Exception as exc:
        print("selftest: warm_triton error", type(exc).__name__, exc, flush=True)

    # SDPA/flash-attn shim on the real device.
    try:
        from flash_attn import flash_attn_varlen_qkvpacked_func

        qkv = torch.randn(23, 3, 3, 8, device="cuda", dtype=torch.float16)
        cu = torch.tensor([0, 7, 19, 23], dtype=torch.int32, device="cuda")
        out = flash_attn_varlen_qkvpacked_func(qkv, cu, 12)
        assert out.shape == (23, 3, 8) and torch.isfinite(out).all()
        print("SDPA_OK", flush=True)
    except Exception as exc:
        print("SELFTEST_FAIL sdpa", type(exc).__name__, exc, flush=True)
        return 1

    try:
        import native_sparse

        torch.manual_seed(1)
        n, cin, cout = 256, 128, 128
        feats = torch.randn(n, cin, device="cuda", dtype=torch.float16)
        weight = torch.randn(cout, 3, 3, 3, cin, device="cuda", dtype=torch.float16)
        packed = native_sparse.pack_weight(weight)
        sources = torch.full((27, n), -1, dtype=torch.int32, device="cuda")
        sources[13] = torch.arange(n, dtype=torch.int32, device="cuda")
        mask = torch.rand(27, n, device="cuda") < 0.3
        sources = torch.where(mask, torch.randint(0, n, (27, n), device="cuda", dtype=torch.int32), sources)
        bias = torch.randn(cout, device="cuda", dtype=torch.float16)
        ref = native_sparse.dense_subm_conv3d(feats, packed, bias, sources)
        out = native_sparse.triton_subm_conv3d(feats, packed, bias, sources)
        torch.cuda.synchronize()
        diff = float((out.float() - ref.float()).abs().max())
        scale = max(float(ref.float().abs().max()), 1e-6)
        print("SPARSE_NATIVE maxdiff=", round(diff, 5), "rel=", round(diff / scale, 5), flush=True)
        if diff / scale > 0.005:
            print("SELFTEST_FAIL native sparse mismatch", flush=True)
            return 1
        print("SPARSE_NATIVE_OK", flush=True)
    except Exception as exc:
        print("SELFTEST_FAIL native sparse", type(exc).__name__, exc, flush=True)
        return 1

    # FP8 linear probe against the fp16 reference.
    try:
        from hi3d_fp8 import FP8Linear

        torch.manual_seed(0)
        linear = torch.nn.Linear(512, 512, bias=True).cuda().to(torch.float16)
        x = torch.randn(256, 512, device="cuda", dtype=torch.float16)
        with torch.no_grad():
            reference = linear(x)
            wrapped = FP8Linear(linear)
            started = time.time()
            output = wrapped(x)
            torch.cuda.synchronize()
        diff = (output.float() - reference.float()).abs()
        scale = max(float(reference.float().abs().max()), 1e-6)
        rel = float(diff.max()) / scale
        print(
            "fp8 fallback=", wrapped._failed, "rel_max=", round(rel, 5),
            "ms=", round((time.time() - started) * 1000, 2), flush=True,
        )
        if wrapped._failed:
            print("FP8_UNSUPPORTED", flush=True)
            return 1
        if rel > 0.15:
            print("SELFTEST_FAIL fp8 error too large", flush=True)
            return 1
        print("FP8_OK", flush=True)
    except Exception as exc:
        print("SELFTEST_FAIL fp8", type(exc).__name__, exc, flush=True)
        return 1
    try:
        import gpu_prepare
        import numpy as np
        import trimesh

        box = trimesh.creation.box(extents=[1.0, 1.0, 1.0])
        top = box.triangles_center[:, 2] > float(box.bounds[1][2]) - 1e-6
        faces = box.faces[~top]
        used, inverse = np.unique(faces.reshape(-1), return_inverse=True)
        open_box = trimesh.Trimesh(
            vertices=box.vertices[used], faces=inverse.reshape(-1, 3), process=False
        )
        prepared, report = gpu_prepare.clean_and_repair(open_box, device="cuda")
        if not report.get("gpu_prepare", {}).get("used") or not prepared.is_watertight:
            print("SELFTEST_FAIL gpu prepare", report, flush=True)
            return 1
        print(
            "GPU_PREPARE_OK faces=", len(prepared.faces),
            "filled=", report["gpu_prepare"].get("filledEdges"), flush=True,
        )
    except Exception as exc:
        print("SELFTEST_FAIL gpu prepare", type(exc).__name__, exc, flush=True)
        return 1
    print("SELFTEST_OK", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
