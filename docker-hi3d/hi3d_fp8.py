from __future__ import annotations

import os

import torch
from torch import nn

__all__ = ["FP8Linear", "enable_fp8", "row_quantize"]


def _sparse_data(x):
    if isinstance(x, torch.Tensor):
        return x, None
    if hasattr(x, "feats") and hasattr(x, "replace"):
        return x.feats, x
    return None, None


def _define_quant_kernel():
    import triton
    import triton.language as tl

    @triton.jit
    def _row_quant_kernel(
        x_ptr,
        out_ptr,
        scale_ptr,
        M,
        K,
        BLOCK_M: tl.constexpr,
        BLOCK_K: tl.constexpr,
    ):
        pid = tl.program_id(0)
        rows = pid * BLOCK_M + tl.arange(0, BLOCK_M)
        mask_m = rows < M
        max_abs = tl.zeros((BLOCK_M,), dtype=tl.float32)
        for k0 in range(0, K, BLOCK_K):
            cols = k0 + tl.arange(0, BLOCK_K)
            mask_k = cols < K
            x = tl.load(
                x_ptr + rows[:, None] * K + cols[None, :],
                mask=mask_m[:, None] & mask_k[None, :],
                other=0.0,
            ).to(tl.float32)
            block_max = tl.max(tl.abs(x), axis=1)
            max_abs = tl.maximum(max_abs, block_max)
        scale = tl.maximum(max_abs / 448.0, 1e-12)
        inv = 1.0 / scale
        for k0 in range(0, K, BLOCK_K):
            cols = k0 + tl.arange(0, BLOCK_K)
            mask_k = cols < K
            x = tl.load(
                x_ptr + rows[:, None] * K + cols[None, :],
                mask=mask_m[:, None] & mask_k[None, :],
                other=0.0,
            ).to(tl.float32)
            q = x * inv[:, None]
            q = tl.maximum(tl.minimum(q, 448.0), -448.0)
            tl.store(
                out_ptr + rows[:, None] * K + cols[None, :],
                q.to(tl.float8e4nv),
                mask=mask_m[:, None] & mask_k[None, :],
            )
        tl.store(scale_ptr + rows, scale, mask=mask_m)

    return _row_quant_kernel


_QUANT_KERNEL = None


def row_quantize(
    x: torch.Tensor,
    *,
    block_m: int = 16,
    block_k: int = 256,
    num_warps: int = 4,
) -> tuple[torch.Tensor, torch.Tensor]:
    global _QUANT_KERNEL
    if _QUANT_KERNEL is None:
        _QUANT_KERNEL = _define_quant_kernel()
    import triton

    m, k = x.shape
    out = torch.empty((m, k), dtype=torch.float8_e4m3fn, device=x.device)
    scale = torch.empty((m,), dtype=torch.float32, device=x.device)
    grid = (triton.cdiv(m, block_m),)
    _QUANT_KERNEL[grid](
        x,
        out,
        scale,
        m,
        k,
        BLOCK_M=block_m,
        BLOCK_K=block_k,
        num_warps=num_warps,
    )
    return out, scale.view(m, 1)


class FP8Linear(nn.Module):
    def __init__(self, orig: nn.Linear):
        super().__init__()
        self.in_features = orig.in_features
        self.out_features = orig.out_features
        self.weight = orig.weight
        self.bias = orig.bias
        self._orig = orig
        self._w8 = None
        self._wscale = None
        self._key = None
        self._failed = False

    def _prepare(self):
        key = (
            self.weight.data_ptr(),
            self.weight._version,
            self.weight.device,
            self.weight.dtype,
        )
        if self._key == key and self._w8 is not None:
            return
        if self.weight.dtype not in (torch.float16, torch.bfloat16):
            raise ValueError("unsupported weight dtype")
        w = self.weight.detach().float()
        w_scale = (w.abs().amax(dim=1, keepdim=True) / 448.0).clamp(min=1e-12)
        w8 = (w / w_scale).clamp(-448.0, 448.0).to(torch.float8_e4m3fn)
        self._w8 = w8.t()
        self._wscale = w_scale.t().contiguous()
        self._key = key

    def forward(self, x):
        data, sparse = _sparse_data(x)
        if (
            self._failed
            or data is None
            or not data.is_cuda
            or data.dtype not in (torch.float16, torch.bfloat16)
            or data.shape[-1] != self.in_features
            or data.numel() == 0
        ):
            return self._orig.forward(x)
        try:
            flat = data.reshape(-1, self.in_features).contiguous()
            if flat.shape[0] < 64:
                return self._orig.forward(x)
            self._prepare()
            x8, row_scale = row_quantize(flat)
            bias = None
            if self.bias is not None:
                bias = self.bias.to(data.dtype).contiguous()
            out = torch._scaled_mm(
                x8,
                self._w8,
                scale_a=row_scale,
                scale_b=self._wscale,
                bias=bias,
                out_dtype=data.dtype,
                use_fast_accum=True,
            )
            if out.dtype != data.dtype:
                out = out.to(data.dtype)
            out = out.reshape(*data.shape[:-1], self.out_features)
            return sparse.replace(out) if sparse is not None else out
        except Exception:
            self._failed = True
            if os.environ.get("HI3D_FP8_VERBOSE"):
                import traceback
                traceback.print_exc()
            return self._orig.forward(x)


def _replace(module: nn.Module, min_dim: int, min_params: int) -> int:
    changed = 0
    for name, child in list(module.named_children()):
        if isinstance(child, FP8Linear):
            continue
        if isinstance(child, nn.Linear):
            if min(child.in_features, child.out_features) < min_dim:
                continue
            if child.in_features * child.out_features < min_params:
                continue
            setattr(module, name, FP8Linear(child))
            changed += 1
        else:
            changed += _replace(child, min_dim, min_params)
    return changed


def enable_fp8(*modules, min_dim: int | None = None, min_params: int | None = None) -> int:
    if min_dim is None:
        try:
            min_dim = int(os.environ.get("HI3D_FP8_MIN_DIM", "512"))
        except ValueError:
            min_dim = 512
    if min_params is None:
        try:
            min_params = int(os.environ.get("HI3D_FP8_MIN_PARAMS", "8000000"))
        except ValueError:
            min_params = 8_000_000
    changed = 0
    for module in modules:
        if module is not None:
            changed += _replace(module, min_dim, min_params)
    return changed
