"""Submanifold sparse convolution in plain PyTorch.

The implementation mirrors the pieces of ``spconv`` that SPARC3D touches:

* :class:`SparseConvTensor` -- features plus ``[batch, x, y, z]`` indices.
* :class:`SubMConv3d` -- a coordinate-preserving 3x3x3 convolution.
* :func:`get_indice_pairs` -- the per-kernel-offset index pairs, cached by the
  caller under an ``indice_key``.

Kernel offsets follow spconv's C-order over ``[kx, ky, kz]`` and pairs are laid
out as ``pairs[0, offset, i]`` = source row, ``pairs[1, offset, i]`` = target
row.  That is exactly what ``sparc3d.ops.sparse_backend`` assumes in its
large-input path.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Any, Optional, Sequence

import torch
from torch import nn

_BATCH_BITS = 4
_COORD_BITS = 20
_BATCH_SHIFT = 3 * _COORD_BITS  # 60; the top 4 bits hold the batch id


class ConvAlgo:
    """The algorithm names spconv exposes; only ``Native`` is meaningful here."""

    Native = "Native"
    MaskImplicitGemm = "MaskImplicitGemm"
    MaskSplitImplicitGemm = "MaskSplitImplicitGemm"


def _triple(value: Any, name: str) -> tuple[int, int, int]:
    if isinstance(value, int):
        return (value, value, value)
    values = tuple(int(item) for item in value)
    if len(values) != 3:
        raise ValueError(f"{name} must be an int or a length-3 sequence, got {value!r}")
    return values  # type: ignore[return-value]


def _pack_keys(coords: torch.Tensor, x: torch.Tensor, y: torch.Tensor, z: torch.Tensor) -> torch.Tensor:
    """Pack ``(batch, x, y, z)`` into one int64 key.

    Coordinates are at most 2048 (SPARC3D's extraction grid), so 20 bits each
    are plenty.  Batch ids stay below 16, which covers the inference pipeline.
    The top bit can be set once a batch id reaches 8; the keys are then negative,
    which ``torch.sort``/``searchsorted`` still order consistently, and keys from
    different batches can never compare equal.
    """
    batch = coords[:, 0]
    if int(batch.max()) >= (1 << _BATCH_BITS):
        raise ValueError(f"batch id {int(batch.max())} exceeds {1 << _BATCH_BITS}")
    return (batch << _BATCH_SHIFT) | (x << (2 * _COORD_BITS)) | (y << _COORD_BITS) | z


def _subm_pairs(
    indices: torch.Tensor,
    ksize: Sequence[int],
    spatial_shape: Optional[Sequence[int]] = None,
) -> tuple[torch.Tensor, torch.Tensor, torch.Tensor]:
    """Build spconv-compatible index pairs for a submanifold convolution.

    Returns ``(out_indices, pairs, counts)`` where ``pairs`` has shape
    ``[2, kernel_volume, n]`` and ``counts`` is ``[kernel_volume]``.
    """
    if indices.ndim != 2 or indices.shape[1] != 4:
        raise ValueError(f"indices must be [N, 4], got {tuple(indices.shape)}")
    device = indices.device
    coords = indices.to(torch.int64)
    n = coords.shape[0]
    if n == 0:
        raise ValueError("cannot build index pairs for an empty sparse tensor")

    kx, ky, kz = _triple(ksize, "ksize")
    volume = kx * ky * kz

    if spatial_shape is None:
        extent = (coords[:, 1:].max(dim=0).values + 1).tolist()
    else:
        extent = [int(v) for v in spatial_shape]
    if any(int(v) > (1 << _COORD_BITS) for v in extent):
        raise ValueError(
            f"spatial extent {extent} exceeds the {_COORD_BITS}-bit packing limit"
        )
    width, height, depth = extent

    keys = _pack_keys(coords, coords[:, 1], coords[:, 2], coords[:, 3])
    sorted_keys, order = torch.sort(keys)

    pairs = torch.zeros((2, volume, n), dtype=torch.int32, device=device)
    counts = torch.zeros((volume,), dtype=torch.int32, device=device)

    for offset in range(volume):
        ox = offset // (ky * kz)
        oy = (offset // kz) % ky
        oz = offset % kz
        dx, dy, dz = ox - (kx // 2), oy - (ky // 2), oz - (kz // 2)

        sx = coords[:, 1] + dx
        sy = coords[:, 2] + dy
        sz = coords[:, 3] + dz
        valid = (
            (sx >= 0) & (sx < width)
            & (sy >= 0) & (sy < height)
            & (sz >= 0) & (sz < depth)
        )

        shifted = _pack_keys(coords, sx, sy, sz)
        positions = torch.searchsorted(sorted_keys, shifted).clamp_(max=n - 1)
        match = valid & (sorted_keys[positions] == shifted)

        target = torch.nonzero(match, as_tuple=False).squeeze(1)  # output row
        source = order[positions[match]]  # input row
        count = int(target.numel())
        counts[offset] = count
        if count:
            pairs[0, offset, :count] = source.to(torch.int32)
            pairs[1, offset, :count] = target.to(torch.int32)

    return indices.to(torch.int32), pairs, counts


def get_indice_pairs(
    indices: torch.Tensor,
    batch_size: int,
    spatial_shape: Sequence[int],
    algo: Any = ConvAlgo.Native,
    ksize: Any = 3,
    stride: Any = 1,
    padding: Any = None,
    dilation: Any = 1,
    out_padding: Any = 0,
    subm: bool = True,
    transpose: bool = False,
    num_out_act_bound: int = -1,
):
    """Return ``(out_indices, pairs, counts)`` for a submanifold convolution."""
    if not subm:
        raise NotImplementedError("the arm64 spconv shim only implements submanifold convolution")
    if transpose:
        raise NotImplementedError("transposed sparse convolution is not implemented")
    if _triple(stride, "stride") != (1, 1, 1):
        raise NotImplementedError("only stride 1 is implemented")
    if _triple(dilation, "dilation") != (1, 1, 1):
        raise NotImplementedError("only dilation 1 is implemented")
    return _subm_pairs(indices, _triple(ksize, "ksize"), spatial_shape)


@dataclass
class IndiceData:
    """Cached index pairs for one tensor lineage and kernel size.

    The field order matches ``spconv.pytorch.core.IndiceData`` because
    ``sparc3d.ops.sparse_backend`` constructs it positionally.
    """

    out_indices: torch.Tensor
    indices: torch.Tensor
    indice_pairs: torch.Tensor
    indice_pair_num: torch.Tensor
    spatial_shape: Any
    out_spatial_shape: Any
    is_subm: bool
    algo: Any
    ksize: Any
    stride: Any
    dilation: Any
    padding: Any
    voxel_num: Any = None


class SparseConvTensor:
    """Sparse features with batch-first integer coordinates."""

    def __init__(
        self,
        features: torch.Tensor,
        indices: torch.Tensor,
        spatial_shape: Sequence[int],
        batch_size: int,
        indice_dict: Optional[dict[str, IndiceData]] = None,
    ) -> None:
        self.features = features
        self.indices = indices
        self.spatial_shape = list(spatial_shape)
        self.batch_size = int(batch_size)
        self.indice_dict: dict[str, IndiceData] = indice_dict if indice_dict is not None else {}

    def replace_feature(self, features: torch.Tensor) -> "SparseConvTensor":
        """Return a tensor with the same coordinates and new features."""
        return SparseConvTensor(
            features,
            self.indices,
            self.spatial_shape,
            self.batch_size,
            self.indice_dict,
        )

    def find_indice_pair(self, key: Optional[str]) -> Optional[IndiceData]:
        if key is None:
            return None
        return self.indice_dict.get(key)


class SubMConv3d(nn.Module):
    """Coordinate-preserving 3x3x3 sparse convolution."""

    def __init__(
        self,
        in_channels: int,
        out_channels: int,
        kernel_size: Any = 3,
        bias: bool = True,
        indice_key: Optional[str] = None,
        stride: Any = 1,
        padding: Any = None,
        dilation: Any = 1,
        groups: int = 1,
        **kwargs: Any,
    ) -> None:
        super().__init__()
        if groups != 1:
            raise NotImplementedError("grouped sparse convolution is not implemented")
        self.in_channels = int(in_channels)
        self.out_channels = int(out_channels)
        self.kernel_size = _triple(kernel_size, "kernel_size")
        self.stride = _triple(stride, "stride")
        self.dilation = _triple(dilation, "dilation")
        default_padding = self.kernel_size[0] // 2
        self.padding = _triple(default_padding if padding is None else padding, "padding")
        self.output_padding = (0, 0, 0)
        self.indice_key = indice_key
        self.groups = 1
        self._native_weight = None
        self._native_key = None
        self._native_failed = False

        weight = torch.empty(self.out_channels, *self.kernel_size, self.in_channels)
        nn.init.kaiming_uniform_(weight, a=math.sqrt(5))
        self.weight = nn.Parameter(weight)

        if bias:
            fan_in = self.in_channels * math.prod(self.kernel_size)
            bound = 1.0 / math.sqrt(fan_in)
            self.bias = nn.Parameter(torch.empty(self.out_channels).uniform_(-bound, bound))
        else:
            self.register_parameter("bias", None)

    def _indice_data(self, input: SparseConvTensor) -> IndiceData:
        data = input.find_indice_pair(self.indice_key)
        if data is not None:
            return data
        out_indices, pairs, counts = get_indice_pairs(
            input.indices,
            input.batch_size,
            input.spatial_shape,
            ConvAlgo.Native,
            self.kernel_size,
            self.stride,
            self.padding,
            self.dilation,
            self.output_padding,
            True,
            False,
        )
        data = IndiceData(
            out_indices=out_indices,
            indices=input.indices,
            indice_pairs=pairs,
            indice_pair_num=counts,
            spatial_shape=input.spatial_shape,
            out_spatial_shape=input.spatial_shape,
            is_subm=True,
            algo=ConvAlgo.Native,
            ksize=self.kernel_size,
            stride=self.stride,
            dilation=self.dilation,
            padding=self.padding,
        )
        if self.indice_key is not None:
            input.indice_dict[self.indice_key] = data
        return data

    def forward(self, input: SparseConvTensor) -> SparseConvTensor:
        data = self._indice_data(input)
        features = input.features
        backend = os.environ.get("HI3D_SPARSE_BACKEND", "auto").strip().lower()
        use_native = (
            backend != "shim"
            and not self._native_failed
            and features.is_cuda
            and features.dtype in (torch.float16, torch.bfloat16)
            and self.weight.dtype == features.dtype
            and features.shape[0] >= 16
            and self.in_channels <= int(os.environ.get("HI3D_SPARSE_MAX_CIN", "2048"))
        )
        if use_native:
            try:
                from native_sparse import build_dense_sources, native_subm_conv3d, pack_weight

                counts = getattr(data, "_counts_list", None)
                if counts is None:
                    counts = data.indice_pair_num.tolist()
                    data._counts_list = counts
                sources = getattr(data, "_dense_sources", None)
                if sources is None:
                    sources = build_dense_sources(data.indice_pairs, counts, features.shape[0])
                    data._dense_sources = sources
                key = (self.weight.data_ptr(), self.weight._version, self.weight.device)
                if self._native_key != key or self._native_weight is None:
                    self._native_weight = pack_weight(self.weight.detach())
                    self._native_key = key
                output = native_subm_conv3d(
                    features.contiguous(), self._native_weight, self.bias, sources
                )
                result = input.replace_feature(output)
                result.indices = data.out_indices
                return result
            except Exception:
                self._native_failed = True
                if os.environ.get("HI3D_SPARSE_DEBUG"):
                    import traceback
                    traceback.print_exc()
        counts = getattr(data, "_counts_list", None)
        if counts is None:
            counts = data.indice_pair_num.tolist()
            data._counts_list = counts
        weight = self.weight.reshape(self.out_channels, -1, self.in_channels)
        volume = weight.shape[1]
        center = volume // 2

        output = features @ weight[:, center].T
        chunk = 250_000
        for offset in range(volume):
            if offset == center:
                continue
            count = int(counts[offset])
            if count == 0:
                continue
            source = data.indice_pairs[0, offset, :count].long()
            target = data.indice_pairs[1, offset, :count].long()
            kernel = weight[:, offset]
            for start in range(0, count, chunk):
                stop = min(start + chunk, count)
                output.index_add_(
                    0,
                    target[start:stop],
                    features[source[start:stop]] @ kernel.T,
                )

        if self.bias is not None:
            output = output + self.bias

        result = input.replace_feature(output)
        result.indices = data.out_indices
        return result
