"""Pure-PyTorch stand-in for spconv (submanifold 3D convolution only).

spconv publishes no aarch64 wheels, and its CUDA sources predate sm_121, so the
GB10 (arm64, sm_121) image ships this module instead.  It implements the exact
subset SPARC3D/Hi3D imports, using spconv's kernel ordering and index-pair
layout, so the released weights load and run unchanged.
"""

from ._core import (
    ConvAlgo,
    IndiceData,
    SparseConvTensor,
    SubMConv3d,
    get_indice_pairs,
)

__version__ = "2.3.6+arm64"

__all__ = [
    "ConvAlgo",
    "IndiceData",
    "SparseConvTensor",
    "SubMConv3d",
    "get_indice_pairs",
    "__version__",
]
