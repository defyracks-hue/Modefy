#!/usr/bin/env python3
"""CPU checks for the amd64 / sm_103 (NVIDIA B300) Hi3D image.

The GitHub Actions arm64 runner has no GPU, so this script validates the parts
that can be checked without one:

* the x86_64 CUDA 13 torch build carries sm_103 kernels;
* every runtime module imports (sparc3d, hy3dgen, pymeshlab, rembg, ...);
* the pure-PyTorch spconv layer matches a brute-force submanifold convolution,
  including the chunked large-input path;
* the flash-attn compatibility layer matches a manual softmax attention.

Run it inside the built image with::

    docker run --rm <image> python3 /app/b300_smoke_test.py
"""

from __future__ import annotations

import math
import sys

import torch


def check_torch() -> None:
    print("python", sys.version.split()[0])
    print("torch", torch.__version__, "cuda", torch.version.cuda)
    arch = torch.cuda.get_arch_list()
    print("arch", arch)
    assert torch.version.cuda, "torch is not a CUDA build"
    assert torch.version.cuda.startswith("13."), torch.version.cuda
    assert any(a in ("sm_103", "sm_100") for a in arch), f"no B300 kernels in {arch}"


def check_imports() -> None:
    import cv2  # noqa: F401
    import diffusers
    import flash_attn
    import gpu_prepare  # noqa: F401
    import hi3d_fp8  # noqa: F401
    import huggingface_hub
    import fast_simplification  # noqa: F401
    import native_sparse  # noqa: F401
    import pymeshlab  # noqa: F401
    import rembg  # noqa: F401
    import spconv
    import transformers
    from hy3dgen.shapegen import Hunyuan3DDiTFlowMatchingPipeline  # noqa: F401
    from sparc3d import Sparc3DPipeline  # noqa: F401
    from sparc3d.ops import sparse_backend

    print(
        "stack",
        "transformers", transformers.__version__,
        "diffusers", diffusers.__version__,
        "hub", huggingface_hub.__version__,
        "spconv", spconv.__version__,
        "flash_attn", flash_attn.__version__,
    )
    assert hasattr(sparse_backend, "Conv3d")


def _reference_subm(features, weight, bias, coords):
    """Brute-force submanifold convolution over a 3x3x3 kernel."""
    out_channels, _, _, _, in_channels = weight.shape
    kernel = weight.reshape(out_channels, 27, in_channels)
    reference = torch.zeros(
        features.shape[0], out_channels, dtype=features.dtype, device=features.device
    )
    lookup = {tuple(int(v) for v in row): i for i, row in enumerate(coords.tolist())}
    for offset in range(27):
        ox, oy, oz = offset // 9, (offset // 3) % 3, offset % 3
        dx, dy, dz = ox - 1, oy - 1, oz - 1
        for i, row in enumerate(coords.tolist()):
            source = lookup.get((row[0], row[1] + dx, row[2] + dy, row[3] + dz))
            if source is not None:
                reference[i] += features[source] @ kernel[:, offset].T
    if bias is not None:
        reference = reference + bias
    return reference


def check_spconv() -> None:
    from sparc3d.ops import sparse_backend

    torch.manual_seed(0)
    grid = torch.cartesian_prod(torch.arange(4), torch.arange(4), torch.arange(4))
    keep = torch.randperm(grid.shape[0])[:40]
    coords = torch.cat([torch.zeros(40, 1, dtype=torch.long), grid[keep]], dim=1).int()
    features = torch.randn(40, 6)

    conv = sparse_backend.Conv3d(6, 5, kernel_size=3, bias=True)
    with torch.no_grad():
        conv.weight.normal_()
        conv.bias.normal_()

    tensor = sparse_backend.sparse_tensor(features, coords)
    output = conv(tensor).features
    reference = _reference_subm(
        features, conv.weight.detach(), conv.bias.detach(), coords
    )
    error = (output - reference).abs().max().item()
    print("submanifold conv max error", error)
    assert error < 1e-5

    # The chunked path used for >2 GiB feature matrices must agree as well.
    with torch.no_grad():
        large = conv._large_forward(tensor).features
    error = (large - reference).abs().max().item()
    print("submanifold conv large-path max error", error)
    assert error < 1e-5


def _manual_attention(q, k, v):
    scores = (q @ k.transpose(-2, -1)) / math.sqrt(q.shape[-1])
    return torch.softmax(scores, dim=-1) @ v


def check_attention() -> None:
    import flash_attn

    torch.manual_seed(0)
    total, heads, dim = 23, 3, 8
    cu = torch.tensor([0, 7, 19, 23], dtype=torch.int32)
    qkv = torch.randn(total, 3, heads, dim)

    output = flash_attn.flash_attn_varlen_qkvpacked_func(qkv, cu, max_seqlen=12)
    reference = torch.empty(total, heads, dim)
    for i in range(len(cu) - 1):
        start, stop = int(cu[i]), int(cu[i + 1])
        reference[start:stop] = _manual_attention(
            qkv[start:stop, 0].transpose(0, 1),
            qkv[start:stop, 1].transpose(0, 1),
            qkv[start:stop, 2].transpose(0, 1),
        ).transpose(0, 1)
    error = (output - reference).abs().max().item()
    print("varlen qkv attention max error", error)
    assert error < 1e-5

    # Uniform lengths take the batched fast path; verify it too.
    uniform = torch.randn(3 * 12, 3, heads, dim)
    cu_uniform = torch.tensor([0, 12, 24, 36], dtype=torch.int32)
    output = flash_attn.flash_attn_varlen_qkvpacked_func(uniform, cu_uniform, max_seqlen=12)
    reference = torch.empty_like(output)
    for i in range(3):
        start, stop = i * 12, (i + 1) * 12
        reference[start:stop] = _manual_attention(
            uniform[start:stop, 0].transpose(0, 1),
            uniform[start:stop, 1].transpose(0, 1),
            uniform[start:stop, 2].transpose(0, 1),
        ).transpose(0, 1)
    error = (output - reference).abs().max().item()
    print("uniform qkv attention max error", error)
    assert error < 1e-5

    q = torch.randn(23, heads, dim)
    kv = torch.randn(29, 2, heads, dim)
    cu_q = torch.tensor([0, 7, 19, 23], dtype=torch.int32)
    cu_k = torch.tensor([0, 9, 21, 29], dtype=torch.int32)
    output = flash_attn.flash_attn_varlen_kvpacked_func(q, kv, cu_q, cu_k, 12, 12)
    reference = torch.empty(23, heads, dim)
    for i in range(3):
        qs, qe = int(cu_q[i]), int(cu_q[i + 1])
        ks, ke = int(cu_k[i]), int(cu_k[i + 1])
        reference[qs:qe] = _manual_attention(
            q[qs:qe].transpose(0, 1),
            kv[ks:ke, 0].transpose(0, 1),
            kv[ks:ke, 1].transpose(0, 1),
        ).transpose(0, 1)
    error = (output - reference).abs().max().item()
    print("varlen kv attention max error", error)
    assert error < 1e-5


def check_pymeshlab() -> None:
    """Run the meshing + io filters Hi3D postprocessing uses.

    Importing pymeshlab is not enough: several plugin libraries link system
    libs (OpenGL, harfbuzz) and are skipped silently when those are missing,
    which only shows up when the coarse mesh is postprocessed.
    """
    import os
    import tempfile

    import pymeshlab

    ms = pymeshlab.MeshSet()
    ms.create_cube()
    before = ms.current_mesh().face_number()
    ms.apply_filter(
        "meshing_decimation_quadric_edge_collapse",
        targetfacenum=6,
        qualitythr=1.0,
    )
    after = ms.current_mesh().face_number()
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "cube.ply")
        ms.save_current_mesh(path)
        ms.load_new_mesh(path)
    reloaded = ms.current_mesh().face_number()
    print("pymeshlab decimation", before, "->", after, "reload", reloaded)
    assert before == 12 and 0 < after <= 6 and reloaded == after


def check_sparse_tensor() -> None:
    """Exercise SPARC3D's SparseTensor wrapper and its state-dict layout."""
    from sparc3d.nn.sparse.basic import SparseTensor
    from sparc3d.nn.sparse.conv import SparseConv3d

    torch.manual_seed(1)
    grid = torch.cartesian_prod(torch.arange(4), torch.arange(4), torch.arange(4))
    keep = torch.randperm(grid.shape[0])[:36]
    coords = torch.cat([torch.zeros(36, 1, dtype=torch.long), grid[keep]], dim=1).int()
    feats = torch.randn(36, 4)

    tensor = SparseTensor(feats=feats, coords=coords)
    conv = SparseConv3d(4, 6, 3)
    with torch.no_grad():
        conv.conv.weight.normal_()
        conv.conv.bias.normal_()

    state = conv.state_dict()
    assert list(state) == ["conv.weight", "conv.bias"], list(state)
    assert tuple(state["conv.weight"].shape) == (6, 3, 3, 3, 4), state["conv.weight"].shape

    with torch.no_grad():
        out = conv(tensor)
        direct = conv.conv(tensor.backend_data())

    assert out.feats.shape == (36, 6), out.feats.shape
    assert torch.equal(out.coords, tensor.coords)
    error = (out.feats - direct.features).abs().max().item()
    print("SparseConv3d wrapper max error", error)
    assert error < 1e-5


def check_print_postprocess() -> None:
    """The GPU print-prep path must run on this image, not fall back silently."""
    import tempfile
    import sys

    sys.path.insert(0, "/app")
    import trimesh
    import postprocess

    body = trimesh.creation.box(extents=[0.4, 0.4, 1.0])
    body.apply_translation([0, 0, 0.5])
    plate = trimesh.creation.box(extents=[1.0, 1.0, 0.01])
    plate.apply_translation([0, 0, 0.005])
    mesh = trimesh.util.concatenate([body, plate])

    out, report = postprocess.prepare(mesh, target_faces=12)
    print("print prep", report)
    assert report["planesRemoved"] >= 1, report
    assert len(out.faces) <= len(mesh.faces)
    assert out.is_watertight, report
    assert report["inPlaceRepair"] is True, report
    assert "voxel" not in report, report

    smooth_body = trimesh.creation.icosphere(subdivisions=3)
    _, smooth_report = postprocess.prepare(smooth_body, target_faces=0, target_mm=100.0)
    print("print prep (smooth input)", smooth_report)
    assert smooth_report["inPlaceRepair"] is True, smooth_report
    assert "voxel" not in smooth_report, smooth_report

    dense = trimesh.creation.icosphere(subdivisions=4)
    decimated, method = postprocess.decimate(dense, 500)
    print("decimate", method, len(dense.faces), "->", len(decimated.faces))
    assert method == "fast_simplification", (
        "fast_simplification must be importable in this image; if it is missing the "
        "GPU prep silently keeps 2M faces and the host pays for the cap"
    )
    assert len(decimated.faces) < len(dense.faces)

    # The host's print stage must find the cap and the winding already done: a 2M
    # face refinement once cost 15 minutes re-orienting on the 4-core host.
    capped, cap_report = postprocess.prepare(
        trimesh.creation.icosphere(subdivisions=4), target_faces=1500, target_mm=100.0
    )
    print("print prep (capped)", cap_report)
    assert cap_report["decimator"] == "fast_simplification", cap_report
    assert len(capped.faces) <= 1700, cap_report
    assert capped.is_winding_consistent, cap_report


def check_tbb() -> None:
    """numba's TBB layer needs TBB_INTERFACE_VERSION >= 12060 when it finds one.

    pymeshlab bundles an outdated libtbb that can shadow the distro library for
    numba's CDLL lookup, which disables the layer with a warning on every import.
    A missing TBB is fine: numba falls back to another threading layer silently.
    """
    from ctypes import CDLL, c_int

    found = []
    for name in ("libtbb.so.12", "libtbb.so.2"):
        try:
            lib = CDLL(name)
        except OSError as exc:
            print(f"tbb: {name} not loadable ({exc})")
            continue
        version = lib.TBB_runtime_interface_version
        version.restype = c_int
        value = version()
        found.append(value)
        print(f"tbb: {name} TBB_INTERFACE_VERSION={value}")
        assert value >= 12060, f"{name} is too old for numba ({value} < 12060)"
    if not found:
        print("tbb: not installed; numba uses another threading layer")


def main() -> None:
    check_torch()
    check_tbb()
    check_imports()
    check_pymeshlab()
    check_print_postprocess()
    check_spconv()
    check_sparse_tensor()
    check_attention()
    print("arm64 smoke test OK")


if __name__ == "__main__":
    main()
