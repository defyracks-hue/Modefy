"""Variable-length attention in plain PyTorch.

flash-attn has no aarch64 wheels and its CUDA sources need a toolchain that
matches the GB10's sm_121, so the arm64 image ships this module.  It implements
the two entry points SPARC3D calls and dispatches to PyTorch's fused
``scaled_dot_product_attention`` (which uses the Flash-Attention kernels inside
PyTorch on sm_121).

Sequences of equal length take a batched path; the variable-length fallback
loops over segments.  SPARC3D's serialized attention pads every patch to the
same length, so the fast path covers the hot loop.
"""

from __future__ import annotations

import os

import torch
import torch.nn.functional as F

__version__ = "2.7.4.post1+modefy-shim"

__all__ = [
    "flash_attn_func",
    "flash_attn_qkvpacked_func",
    "flash_attn_varlen_func",
    "flash_attn_varlen_kvpacked_func",
    "flash_attn_varlen_qkvpacked_func",
    "__version__",
]


_SDPA_NAMES = {
    "flash": "FLASH_ATTENTION",
    "flash_attention": "FLASH_ATTENTION",
    "cudnn": "CUDNN_ATTENTION",
    "efficient": "EFFICIENT_ATTENTION",
    "mem_efficient": "EFFICIENT_ATTENTION",
    "math": "MATH",
}


def _sdpa_priority():
    """Return (sdpa_kernel, [SDPBackend...]) from HI3D_SDPA_BACKENDS, or None."""
    raw = os.environ.get("HI3D_SDPA_BACKENDS", "").strip()
    if not raw:
        return None
    try:
        from torch.nn.attention import SDPBackend, sdpa_kernel
    except Exception:
        return None
    order = []
    for name in raw.split(","):
        attr = _SDPA_NAMES.get(name.strip().lower())
        if attr and hasattr(SDPBackend, attr):
            backend = getattr(SDPBackend, attr)
            if backend not in order:
                order.append(backend)
    return (sdpa_kernel, order) if order else None


def _sdpa(q, k, v, dropout_p, softmax_scale, causal):
    # PyTorch's CPU SDPA does not accept half precision, so upcast there.  On
    # CUDA the tensors keep their dtype and the fused kernels are used.
    if q.device.type == "cpu" and q.dtype in (torch.float16, torch.bfloat16):
        out = F.scaled_dot_product_attention(
            q.float(), k.float(), v.float(),
            dropout_p=dropout_p, is_causal=causal, scale=softmax_scale,
        )
        return out.to(q.dtype)

    def call():
        return F.scaled_dot_product_attention(
            q, k, v, dropout_p=dropout_p, is_causal=causal, scale=softmax_scale,
        )

    if q.is_cuda:
        priority = _sdpa_priority()
        if priority is not None:
            sdpa_kernel, order = priority
            if order:
                try:
                    with sdpa_kernel(order):
                        return call()
                except Exception:
                    return call()
    return call()


def _lengths(cu_seqlens) -> list[int]:
    if isinstance(cu_seqlens, torch.Tensor):
        values = [int(v) for v in cu_seqlens.detach().to("cpu").tolist()]
    else:
        values = [int(v) for v in cu_seqlens]
    return [values[i + 1] - values[i] for i in range(len(values) - 1)]


def _uniform(segments: list[int]) -> int | None:
    if not segments:
        return None
    first = segments[0]
    if first <= 0 or any(length != first for length in segments):
        return None
    return first


def flash_attn_varlen_qkvpacked_func(
    qkv,
    cu_seqlens,
    max_seqlen=None,
    dropout_p=0.0,
    softmax_scale=None,
    causal=False,
    return_attn_probs=False,
    **kwargs,
):
    """Self-attention over packed ``[total, 3, heads, dim]`` qkv."""
    total, three, heads, dim = qkv.shape
    segments = _lengths(cu_seqlens)
    length = _uniform(segments)
    batch = len(segments)

    if length is not None and total == batch * length:
        packed = qkv.reshape(batch, length, three, heads, dim)
        q = packed[:, :, 0].permute(0, 2, 1, 3)
        k = packed[:, :, 1].permute(0, 2, 1, 3)
        v = packed[:, :, 2].permute(0, 2, 1, 3)
        out = _sdpa(q, k, v, dropout_p, softmax_scale, causal)
        return out.permute(0, 2, 1, 3).reshape(total, heads, dim)

    out = torch.empty(total, heads, dim, dtype=qkv.dtype, device=qkv.device)
    starts = [0]
    for value in segments:
        starts.append(starts[-1] + value)
    for i, seg in enumerate(segments):
        if seg == 0:
            continue
        start, stop = starts[i], starts[i + 1]
        q = qkv[start:stop, 0].transpose(0, 1).unsqueeze(0)
        k = qkv[start:stop, 1].transpose(0, 1).unsqueeze(0)
        v = qkv[start:stop, 2].transpose(0, 1).unsqueeze(0)
        out[start:stop] = _sdpa(q, k, v, dropout_p, softmax_scale, causal)[0].transpose(0, 1)
    return out


def flash_attn_varlen_kvpacked_func(
    q,
    kv,
    cu_seqlens_q,
    cu_seqlens_k,
    max_seqlen_q=None,
    max_seqlen_k=None,
    dropout_p=0.0,
    softmax_scale=None,
    causal=False,
    return_attn_probs=False,
    **kwargs,
):
    """Cross-attention with packed ``[total_q, heads, dim]`` queries."""
    total_q, heads, dim = q.shape
    total_kv = kv.shape[0]
    q_segments = _lengths(cu_seqlens_q)
    k_segments = _lengths(cu_seqlens_k)
    batch = len(q_segments)
    q_len = _uniform(q_segments)
    k_len = _uniform(k_segments)

    if (
        q_len is not None
        and k_len is not None
        and total_q == batch * q_len
        and total_kv == batch * k_len
    ):
        q_b = q.reshape(batch, q_len, heads, dim).permute(0, 2, 1, 3)
        kv_b = kv.reshape(batch, k_len, 2, heads, dim)
        k_b = kv_b[:, :, 0].permute(0, 2, 1, 3)
        v_b = kv_b[:, :, 1].permute(0, 2, 1, 3)
        out = _sdpa(q_b, k_b, v_b, dropout_p, softmax_scale, causal)
        return out.permute(0, 2, 1, 3).reshape(total_q, heads, dim)

    out = torch.empty(total_q, heads, dim, dtype=q.dtype, device=q.device)
    q_starts = [0]
    for value in q_segments:
        q_starts.append(q_starts[-1] + value)
    k_starts = [0]
    for value in k_segments:
        k_starts.append(k_starts[-1] + value)
    for i in range(batch):
        qs, qe = q_starts[i], q_starts[i + 1]
        ks, ke = k_starts[i], k_starts[i + 1]
        if qe <= qs or ke <= ks:
            continue
        q_i = q[qs:qe].transpose(0, 1).unsqueeze(0)
        k_i = kv[ks:ke, 0].transpose(0, 1).unsqueeze(0)
        v_i = kv[ks:ke, 1].transpose(0, 1).unsqueeze(0)
        out[qs:qe] = _sdpa(q_i, k_i, v_i, dropout_p, softmax_scale, causal)[0].transpose(0, 1)
    return out


def flash_attn_func(
    q,
    k,
    v,
    dropout_p=0.0,
    softmax_scale=None,
    causal=False,
    return_attn_probs=False,
    **kwargs,
):
    """Dense attention over ``[batch, seq, heads, dim]`` tensors."""
    out = _sdpa(
        q.permute(0, 2, 1, 3),
        k.permute(0, 2, 1, 3),
        v.permute(0, 2, 1, 3),
        dropout_p,
        softmax_scale,
        causal,
    )
    return out.permute(0, 2, 1, 3)


def flash_attn_qkvpacked_func(
    qkv,
    dropout_p=0.0,
    softmax_scale=None,
    causal=False,
    return_attn_probs=False,
    **kwargs,
):
    """Dense self-attention over ``[batch, seq, 3, heads, dim]`` qkv."""
    q = qkv[:, :, 0].permute(0, 2, 1, 3)
    k = qkv[:, :, 1].permute(0, 2, 1, 3)
    v = qkv[:, :, 2].permute(0, 2, 1, 3)
    out = _sdpa(q, k, v, dropout_p, softmax_scale, causal)
    return out.permute(0, 2, 1, 3)


def flash_attn_varlen_func(
    q,
    k,
    v,
    cu_seqlens_q,
    cu_seqlens_k,
    max_seqlen_q=None,
    max_seqlen_k=None,
    dropout_p=0.0,
    softmax_scale=None,
    causal=False,
    return_attn_probs=False,
    **kwargs,
):
    """Variable-length attention with packed query, key and value tensors."""
    total_q, heads, dim = q.shape
    q_segments = _lengths(cu_seqlens_q)
    k_segments = _lengths(cu_seqlens_k)
    batch = len(q_segments)
    q_len = _uniform(q_segments)
    k_len = _uniform(k_segments)

    if (
        q_len is not None
        and k_len is not None
        and q.shape[0] == batch * q_len
        and k.shape[0] == batch * k_len
    ):
        q_b = q.reshape(batch, q_len, heads, dim).permute(0, 2, 1, 3)
        k_b = k.reshape(batch, k_len, heads, dim).permute(0, 2, 1, 3)
        v_b = v.reshape(batch, k_len, heads, dim).permute(0, 2, 1, 3)
        out = _sdpa(q_b, k_b, v_b, dropout_p, softmax_scale, causal)
        return out.permute(0, 2, 1, 3).reshape(total_q, heads, dim)

    out = torch.empty(total_q, heads, dim, dtype=q.dtype, device=q.device)
    q_starts = [0]
    for value in q_segments:
        q_starts.append(q_starts[-1] + value)
    k_starts = [0]
    for value in k_segments:
        k_starts.append(k_starts[-1] + value)
    for i in range(batch):
        qs, qe = q_starts[i], q_starts[i + 1]
        ks, ke = k_starts[i], k_starts[i + 1]
        if qe <= qs or ke <= ks:
            continue
        out[qs:qe] = _sdpa(
            q[qs:qe].transpose(0, 1).unsqueeze(0),
            k[ks:ke].transpose(0, 1).unsqueeze(0),
            v[ks:ke].transpose(0, 1).unsqueeze(0),
            dropout_p,
            softmax_scale,
            causal,
        )[0].transpose(0, 1)
    return out
