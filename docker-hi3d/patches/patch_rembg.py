#!/usr/bin/env python3
"""Stop rembg importing pymatting at module import time.

rembg 2.0.69 imports pymatting at the top of bg.py even when alpha matting is
off. pymatting pulls numba/scipy/kdtree and takes 30-45s to import on the GPU
sandbox, while plain remove_background only needs onnxruntime. Move those
imports into alpha_matting_cutout, which is the only place that uses them.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


def main() -> int:
    if len(sys.argv) > 1:
        target = Path(sys.argv[1])
    else:
        spec = importlib.util.find_spec("rembg")
        if spec is None or not spec.origin:
            raise SystemExit("rembg is not installed")
        target = Path(spec.origin).with_name("bg.py")
    text = target.read_text(encoding="utf-8")
    top_imports = (
        "from pymatting.alpha.estimate_alpha_cf import estimate_alpha_cf\n"
        "from pymatting.foreground.estimate_foreground_ml import estimate_foreground_ml\n"
        "from pymatting.util.util import stack_images\n"
    )
    if top_imports not in text:
        if "def alpha_matting_cutout" in text and "from pymatting.alpha.estimate_alpha_cf import estimate_alpha_cf" in text:
            print("rembg bg.py already patched:", target)
            return 0
        raise SystemExit(f"unexpected rembg bg.py layout: {target}")
    text = text.replace(top_imports, "", 1)
    marker = "    if img.mode == \"RGBA\" or img.mode == \"CMYK\":\n"
    if marker not in text:
        raise SystemExit("alpha_matting_cutout marker not found")
    text = text.replace(
        marker,
        "    from pymatting.alpha.estimate_alpha_cf import estimate_alpha_cf\n"
        "    from pymatting.foreground.estimate_foreground_ml import estimate_foreground_ml\n"
        "    from pymatting.util.util import stack_images\n\n" + marker,
        1,
    )
    target.write_text(text, encoding="utf-8")
    print("patched rembg bg.py (lazy pymatting):", target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
