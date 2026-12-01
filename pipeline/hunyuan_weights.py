from __future__ import annotations

import argparse
import os
import shutil
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from huggingface_hub import snapshot_download

DIT = "tencent/Hunyuan3D-2.1/hunyuan3d-dit-v2-1/model.fp16.ckpt"
PAINT = "tencent/Hunyuan3D-2.1/hunyuan3d-paintpbr-v2-1/unet/diffusion_pytorch_model.bin"
DINO = "facebook/dinov2-giant/model.safetensors"
ESRGAN = "RealESRGAN_x4plus.pth"
U2NET = "u2net/u2net.onnx"
REQUIRED = (DIT, PAINT, DINO, ESRGAN, U2NET)


def _have(root: Path, rel: str) -> bool:
    return (root / rel).is_file()


def _hub(root: Path, repo_id: str, patterns: list[str]) -> None:
    snapshot_download(
        repo_id=repo_id,
        allow_patterns=patterns,
        local_dir=str(root / repo_id),
        max_workers=8,
    )


def _url(root: Path, link: str, rel: str) -> None:
    target = root / rel
    if target.is_file():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_suffix(target.suffix + ".part")
    urllib.request.urlretrieve(link, partial)
    os.replace(partial, target)


def fetch(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    jobs = [
        lambda: _hub(
            root,
            "tencent/Hunyuan3D-2.1",
            ([] if _have(root, DIT) else ["hunyuan3d-dit-v2-1/*"])
            + ([] if _have(root, PAINT) else ["hunyuan3d-paintpbr-v2-1/*"]),
        ),
        lambda: _hub(
            root,
            "facebook/dinov2-giant",
            [] if _have(root, DINO) else ["*.json", "*.safetensors", "*.txt"],
        ),
        lambda: _url(root, "https://github.com/xinntao/Real-ESRGAN/releases/download/v0.1.0/RealESRGAN_x4plus.pth", ESRGAN),
        lambda: _url(root, "https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2net.onnx", U2NET),
    ]
    with ThreadPoolExecutor(len(jobs)) as pool:
        for done in pool.map(lambda job: job(), jobs):
            print("ready", flush=True)
    for repo_id in ("tencent/Hunyuan3D-2.1", "facebook/dinov2-giant"):
        shutil.rmtree(root / repo_id / ".cache", ignore_errors=True)
    missing = [rel for rel in REQUIRED if not _have(root, rel)]
    if missing:
        raise SystemExit(f"incomplete: {missing}")
    total = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    print(f"weights ready: {total / 2**30:.1f} GB in {root}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.environ.get("HUNYUAN_WEIGHTS_DIR", "/opt/modefy/weights-hunyuan"))
    args = ap.parse_args()
    fetch(Path(args.dir))


if __name__ == "__main__":
    main()
