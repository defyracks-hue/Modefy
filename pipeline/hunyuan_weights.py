from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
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
EXPECTED = {DIT: 7366389768, PAINT: 3925293863, DINO: 4546005432, ESRGAN: 67040989, U2NET: 175997641}


def _have(root: Path, rel: str) -> bool:
    return (root / rel).is_file()


def _hub(root: Path, repo_id: str, patterns: list[str]) -> None:
    if not patterns:
        return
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
    for path in root.rglob("*"):
        if path.is_symlink() and path.is_file():
            target = path.resolve()
            path.unlink()
            shutil.copy2(target, path)
    missing = [rel for rel in REQUIRED if not _have(root, rel) or (root / rel).stat().st_size != EXPECTED[rel]]
    if missing:
        raise SystemExit(f"incomplete or wrong size: {missing}")
    total = sum(p.stat().st_size for p in root.rglob("*") if p.is_file())
    print(f"weights ready: {total / 2**30:.1f} GB in {root}", flush=True)


def publish(root: Path, dataset_id: str) -> None:
    metadata = {
        "title": "Hunyuan3D 2.1 weights",
        "id": dataset_id,
        "licenses": [{"name": "other"}],
        "description": "Cached Hunyuan3D 2.1 weights. See the Tencent Hunyuan 3D 2.1 Community License.",
    }
    (root / "dataset-metadata.json").write_text(json.dumps(metadata))
    kaggle = os.environ.get("KAGGLE_BIN", str(Path(__file__).resolve().parent.parent / ".venv-kaggle" / "bin" / "kaggle"))
    env = dict(os.environ)
    env.setdefault("KAGGLE_CONFIG_DIR", "/var/lib/modefy/.kaggle")
    status = subprocess.run([kaggle, "datasets", "status", dataset_id], env=env, text=True, capture_output=True)
    exists = status.returncode == 0 and "ready" in (status.stdout + status.stderr).lower()
    if exists:
        cmd = [kaggle, "datasets", "version", "-p", str(root), "-m", "Refresh Hunyuan weights", "--dir-mode", "zip"]
    else:
        cmd = [kaggle, "datasets", "create", "-p", str(root), "--dir-mode", "zip"]
    subprocess.run(cmd, env=env, check=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=os.environ.get("HUNYUAN_WEIGHTS_DIR", "/opt/modefy/weights-hunyuan"))
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--dataset-id", default=os.environ.get("KAGGLE_WEIGHTS_DATASET", "defyracks/hunyuan3d-2-1-weights"))
    args = ap.parse_args()
    root = Path(args.dir)
    fetch(root)
    if args.publish:
        publish(root, args.dataset_id)


if __name__ == "__main__":
    main()
