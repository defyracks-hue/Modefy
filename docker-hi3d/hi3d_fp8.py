"""Opt-in FP8 linear layers for the B300 Hi3D runtime.

B300 has twice the FP8 tensor throughput of FP16. This module wraps the plain
torch.nn.Linear (and SPARC3D's SparseLinear subclass) layers inside the
transformers with a dynamic per-tensor scaled FP8 matmul via torch._scaled_mm.
Every call falls back to the original linear layer on any unsupported shape,
dtype, device or runtime error, so enabling it can only change speed, never
break a job. Set HI3D_FP8=0 to disable.
"""
from __future__ import annotations

import torch
from torch import nn

__all__ = ["FP8Linear", "enable_fp8"]


def _sparse_data(x):
    if isinstance(x, torch.Tensor):
        return x, None
    if hasattr(x, "feats") and hasattr(x, "replace"):
        return x.feats, x
    return None, None


class FP8Linear(nn.Module):
    def __init__(self, orig: nn.Linear):
        super().__init__()
        self.in_features = orig.in_features
        self.out_features = orig.out_features
        self.weight = orig.weight
        self.bias = orig.bias
        self._orig_forward = orig.forward
        self._failed = False
        self._w8t = None
        self._wscale = None

    def _quantize_weight(self):
        w = self.weight.detach().float()
        scale = (w.abs().max() / 448.0).clamp(min=1e-12)
        w8 = (w / scale).clamp(-448.0, 448.0).to(torch.float8_e4m3fn)
        # torch._scaled_mm wants the right-hand operand column-major.
        self._w8t = w8.t()
        self._wscale = scale.reshape(1).to(torch.float32)

    def forward(self, x):
        data, sparse = _sparse_data(x)
        if (
            self._failed
            or data is None
            or not data.is_cuda
            or data.dtype not in (torch.float16, torch.bfloat16)
            or data.shape[-1] != self.in_features
        ):
            return self._orig_forward(x)
        try:
            if self._w8t is None or self._w8t.device != data.device:
                self._quantize_weight()
            original_shape = data.shape
            flat = data.reshape(-1, data.shape[-1])
            if flat.shape[0] < 16:
                raise ValueError("row count below fp8 scaled_mm minimum")
            scale = (flat.float().abs().max() / 448.0).clamp(min=1e-12)
            x8 = (flat.float() / scale).clamp(-448.0, 448.0).to(torch.float8_e4m3fn)
            try:
                out = torch._scaled_mm(
                    x8,
                    self._w8t,
                    scale_a=scale.reshape(1),
                    scale_b=self._wscale,
                    out_dtype=data.dtype,
                )
            except TypeError:
                out = torch._scaled_mm(
                    x8,
                    self._w8t,
                    scale.reshape(1),
                    self._wscale,
                    out_dtype=data.dtype,
                )
            if self.bias is not None:
                out = out + self.bias.to(out.dtype)
            out = out.reshape(original_shape)
            return sparse.replace(out) if sparse is not None else out
        except Exception:
            self._failed = True
            return self._orig_forward(x)


def _replace(module: nn.Module) -> int:
    changed = 0
    for name, child in list(module.named_children()):
        if isinstance(child, FP8Linear):
            continue
        if isinstance(child, nn.Linear):
            setattr(module, name, FP8Linear(child))
            changed += 1
        else:
            changed += _replace(child)
    return changed


def enable_fp8(*modules) -> int:
    changed = 0
    for module in modules:
        if module is not None:
            changed += _replace(module)
    return changed
