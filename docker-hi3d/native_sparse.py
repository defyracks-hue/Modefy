from __future__ import annotations

import os
from typing import Any

import torch

__all__ = [
    "build_dense_sources",
    "native_subm_conv3d",
    "triton_subm_conv3d",
    "dense_subm_conv3d",
    "native_available",
]

_TRITON_FAILED = False


def triton_available() -> bool:
    if _TRITON_FAILED:
        return False
    try:
        import triton  # noqa: F401
        import triton.language as tl  # noqa: F401
        return torch.cuda.is_available()
    except Exception:
        return False


def native_available() -> bool:
    return triton_available()


def build_dense_sources(
    pairs: torch.Tensor,
    counts: torch.Tensor,
    n: int,
) -> torch.Tensor:
    volume = int(pairs.shape[1])
    device = pairs.device
    sources = torch.full((volume, n), -1, dtype=torch.int32, device=device)
    count_values = counts.tolist() if hasattr(counts, "tolist") else counts
    for offset in range(volume):
        count = int(count_values[offset])
        if count <= 0:
            continue
        source = pairs[0, offset, :count].to(torch.int32)
        target = pairs[1, offset, :count].to(torch.int64)
        sources[offset].scatter_(0, target, source)
    return sources


def pack_weight(weight: torch.Tensor) -> torch.Tensor:
    out_channels = weight.shape[0]
    kvol = 1
    for dim in weight.shape[1:-1]:
        kvol *= int(dim)
    in_channels = weight.shape[-1]
    return (
        weight.reshape(out_channels, kvol, in_channels)
        .permute(1, 2, 0)
        .contiguous()
    )


def dense_subm_conv3d(
    features: torch.Tensor,
    packed_weight: torch.Tensor,
    bias: torch.Tensor | None,
    sources: torch.Tensor,
    chunk_rows: int | None = None,
) -> torch.Tensor:
    n, cin = features.shape
    kvol, _, cout = packed_weight.shape
    if chunk_rows is None:
        elem_budget = int(os.environ.get("HI3D_SPARSE_CHUNK_ELEMS", "64000000"))
        chunk_rows = max(64, min(8192, int(elem_budget / max(1, kvol * cin))))
    w_flat = packed_weight.reshape(kvol * cin, cout)
    zero = torch.zeros((1, cin), dtype=features.dtype, device=features.device)
    padded = torch.cat((features, zero), dim=0)
    output = torch.empty((n, cout), dtype=features.dtype, device=features.device)
    for start in range(0, n, chunk_rows):
        stop = min(start + chunk_rows, n)
        rows = stop - start
        src = sources[:, start:stop]
        valid = src >= 0
        safe = torch.where(valid, src.to(torch.int64), n)
        gathered = padded[safe]
        flat = gathered.permute(1, 0, 2).reshape(rows, kvol * cin)
        out = flat @ w_flat
        if bias is not None:
            out = out + bias.to(out.dtype)
        output[start:stop] = out
    return output


def _define_kernel():
    import triton
    import triton.language as tl

    @triton.jit
    def _subm_conv3d_kernel(
        x_ptr,
        w_ptr,
        b_ptr,
        out_ptr,
        src_ptr,
        N,
        CIN,
        COUT,
        KVOL,
        stride_xn,
        stride_xc,
        stride_wk,
        stride_wc,
        stride_wn,
        stride_sk,
        stride_sn,
        stride_on,
        stride_oc,
        HAS_BIAS: tl.constexpr,
        BLOCK_M: tl.constexpr,
        BLOCK_N: tl.constexpr,
        BLOCK_K: tl.constexpr,
    ):
        pid_m = tl.program_id(0)
        pid_n = tl.program_id(1)
        offs_m = pid_m * BLOCK_M + tl.arange(0, BLOCK_M)
        offs_n = pid_n * BLOCK_N + tl.arange(0, BLOCK_N)
        mask_m = offs_m < N
        mask_n = offs_n < COUT
        acc = tl.zeros((BLOCK_M, BLOCK_N), dtype=tl.float32)
        for offset in range(0, KVOL):
            src = tl.load(
                src_ptr + offset * stride_sk + offs_m * stride_sn,
                mask=mask_m,
                other=-1,
            )
            valid = src >= 0
            src_safe = tl.where(valid, src, 0)
            for c0 in range(0, tl.cdiv(CIN, BLOCK_K)):
                offs_k = c0 * BLOCK_K + tl.arange(0, BLOCK_K)
                mask_k = offs_k < CIN
                x = tl.load(
                    x_ptr
                    + src_safe[:, None] * stride_xn
                    + offs_k[None, :] * stride_xc,
                    mask=mask_m[:, None] & mask_k[None, :] & valid[:, None],
                    other=0.0,
                )
                w = tl.load(
                    w_ptr
                    + offset * stride_wk
                    + offs_k[:, None] * stride_wc
                    + offs_n[None, :] * stride_wn,
                    mask=mask_k[:, None] & mask_n[None, :],
                    other=0.0,
                )
                acc += tl.dot(x, w, out_dtype=tl.float32)
        if HAS_BIAS:
            b = tl.load(b_ptr + offs_n, mask=mask_n, other=0.0)
            acc += b[None, :].to(tl.float32)
        out = acc.to(out_ptr.dtype.element_ty)
        tl.store(
            out_ptr + offs_m[:, None] * stride_on + offs_n[None, :] * stride_oc,
            out,
            mask=mask_m[:, None] & mask_n[None, :],
        )

    return _subm_conv3d_kernel


_KERNEL = None


def _kernel():
    global _KERNEL
    if _KERNEL is None:
        _KERNEL = _define_kernel()
    return _KERNEL


def triton_subm_conv3d(
    features: torch.Tensor,
    packed_weight: torch.Tensor,
    bias: torch.Tensor | None,
    sources: torch.Tensor,
    block_m: int | None = None,
    block_n: int | None = None,
    block_k: int | None = None,
    num_warps: int | None = None,
    num_stages: int | None = None,
) -> torch.Tensor:
    global _TRITON_FAILED
    import triton

    x = features.contiguous()
    w = packed_weight.contiguous()
    src = sources.contiguous()
    n, cin = x.shape
    kvol, _, cout = w.shape
    output = torch.empty((n, cout), dtype=x.dtype, device=x.device)
    bm = int(block_m or os.environ.get("HI3D_SPARSE_BLOCK_M", "64"))
    bn = int(block_n or os.environ.get("HI3D_SPARSE_BLOCK_N", "64"))
    bk = int(block_k or os.environ.get("HI3D_SPARSE_BLOCK_K", "32"))
    warps = int(num_warps or os.environ.get("HI3D_SPARSE_WARPS", "4"))
    stages = int(num_stages or os.environ.get("HI3D_SPARSE_STAGES", "2"))
    grid = (triton.cdiv(n, bm), triton.cdiv(cout, bn))
    try:
        _kernel()[grid](
            x,
            w,
            bias if bias is not None else x,
            output,
            src,
            n,
            cin,
            cout,
            kvol,
            x.stride(0),
            x.stride(1),
            w.stride(0),
            w.stride(1),
            w.stride(2),
            src.stride(0),
            src.stride(1),
            output.stride(0),
            output.stride(1),
            HAS_BIAS=bias is not None,
            BLOCK_M=bm,
            BLOCK_N=bn,
            BLOCK_K=bk,
            num_warps=warps,
            num_stages=stages,
        )
    except Exception:
        _TRITON_FAILED = True
        raise
    return output


def native_subm_conv3d(
    features: torch.Tensor,
    packed_weight: torch.Tensor,
    bias: torch.Tensor | None,
    sources: torch.Tensor,
) -> torch.Tensor:
    backend = os.environ.get("HI3D_SPARSE_BACKEND", "triton").strip().lower()
    if backend == "dense":
        return dense_subm_conv3d(features, packed_weight, bias, sources)
    return triton_subm_conv3d(features, packed_weight, bias, sources)
