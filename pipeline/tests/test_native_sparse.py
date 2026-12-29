from __future__ import annotations

import sys
from pathlib import Path

import torch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "docker-hi3d"))

import native_sparse  # noqa: E402


def test_pack_weight_shape_and_dense_conv_matches_explicit_loop():
    torch.manual_seed(0)
    n, cin, cout = 7, 3, 4
    features = torch.randn(n, cin)
    weight = torch.randn(cout, 3, 3, 3, cin)
    bias = torch.randn(cout)
    packed = native_sparse.pack_weight(weight)
    assert packed.shape == (27, cin, cout)

    sources = torch.full((27, n), -1, dtype=torch.int32)
    for offset in range(27):
        sources[offset] = torch.randint(0, n, (n,), dtype=torch.int32)
    sources[13] = torch.arange(n, dtype=torch.int32)

    out = native_sparse.dense_subm_conv3d(features, packed, bias, sources)

    reference = torch.zeros(n, cout)
    flat_weight = weight.reshape(cout, 27, cin)
    for offset in range(27):
        for row in range(n):
            source = int(sources[offset, row])
            if source >= 0:
                reference[row] += features[source] @ flat_weight[:, offset, :].T
    reference = reference + bias
    assert torch.allclose(out, reference, atol=1e-5, rtol=1e-5)


def test_build_dense_sources_maps_pairs_to_output_rows():
    pairs = torch.zeros((2, 3, 4), dtype=torch.int32)
    counts = torch.tensor([2, 0, 3], dtype=torch.int32)
    pairs[0, 0, :2] = torch.tensor([3, 1], dtype=torch.int32)
    pairs[1, 0, :2] = torch.tensor([0, 2], dtype=torch.int32)
    pairs[0, 2, :3] = torch.tensor([0, 1, 2], dtype=torch.int32)
    pairs[1, 2, :3] = torch.tensor([1, 2, 3], dtype=torch.int32)
    sources = native_sparse.build_dense_sources(pairs, counts, 4)
    assert sources[0].tolist() == [3, -1, 1, -1]
    assert sources[1].tolist() == [-1, -1, -1, -1]
    assert sources[2].tolist() == [-1, 0, 1, 2]
