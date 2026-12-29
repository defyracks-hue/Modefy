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
    print("SELFTEST_OK", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
