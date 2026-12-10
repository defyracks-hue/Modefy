#!/usr/bin/env python3
"""Fetch every model the Hi3D container loads at runtime.

At build time the Dockerfiles call this to bake the weights into the image; in
the sm120 image it runs on the instance instead, from the first job, so the
13 GB of weights live on the persistent data volume rather than in a layer that
Vast hosts struggled to pull. Four separate sources are fetched by three
different libraries:

* ``hi3d-official/Hi3Dv1.0`` - SPARC3D refinement, via ``sparc3d``'s loader,
  which accepts a local directory and rejects any symlink it did not expect.
* ``tencent/Hunyuan3D-2mini`` subfolder ``hunyuan3d-dit-v2-mini-turbo`` - the
  coarse DiT, via ``hy3dgen``'s ``smart_load_model``, which joins
  ``$HY3DGEN_MODELS/<repo>/<subfolder>``.
* ``facebook/dinov2-large`` and ``openai/clip-vit-large-patch14`` - the image
  conditioner, a separate download ``sparc3d`` does itself.
* ``u2net.onnx`` - background removal, via ``rembg``/``pooch`` into
  ``$U2NET_HOME``.

Files are streamed straight to their destination and checked against the sha256
Hugging Face publishes, never through ``hf_hub_download``: its ``local_dir``
mode writes a symlink into ``~/.cache/huggingface/hub``, and that directory is
a VOLUME in the Dockerfiles, so a mounted volume would hide the blobs and leave
a dangling link. A failed transfer resumes from the ``.partial`` file. The
commit and digests are recorded in ``bake-manifest.json`` so ``--verify`` runs
with no network access.

With ``BAKE_PROGRESS=1`` a ``[bake] weights NN%`` line is printed every 20% of
the planned bytes, which is what the instance log and job log show while the
first job waits for the weights.

Usage::

    python3 bake_weights.py                 # download and verify
    python3 bake_weights.py --group coarse  # bake one group into its own layer
    python3 bake_weights.py --verify       # verify an existing bake only
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

SPARC3D_ID = os.environ.get("BAKE_SPARC3D_MODEL", "hi3d-official/Hi3Dv1.0")
COARSE_ID = os.environ.get("BAKE_COARSE_MODEL", "tencent/Hunyuan3D-2mini")
COARSE_SUBFOLDER = os.environ.get("BAKE_COARSE_SUBFOLDER", "hunyuan3d-dit-v2-mini-turbo")
DINO_ID = os.environ.get("BAKE_DINO_MODEL", "facebook/dinov2-large")
CLIP_ID = os.environ.get("BAKE_CLIP_MODEL", "openai/clip-vit-large-patch14")
HF_ENDPOINT = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")

ROOT = Path(
    os.environ.get("BAKE_ROOT") or os.environ.get("HY3DGEN_MODELS") or "/root/.cache/hy3dgen"
)
SPARC3D_DIR = Path(os.environ.get("BAKE_SPARC3D_DIR", "/opt/hi3d-models/Hi3Dv1.0"))
U2NET_HOME = Path(os.environ.get("U2NET_HOME", "/opt/u2net-models"))

# The exact allowlist sparc3d.pipelines.loader._REQUIRED_FILES validates; it also
# rejects any other file and every symlink under the root.
SPARC3D_FILES = (
    "model_index.json",
    "scheduler/scheduler_config.json",
    "vae/config.json",
    "vae/model.safetensors",
    "transformer_512/config.json",
    "transformer_512/model.safetensors",
    "transformer_1024/config.json",
    "transformer_1024/model.safetensors",
)
# The weights are baked in several groups so each RUN becomes its own image
# layer (all under ~4 GB). As one 13 GB layer the pull failed on Vast hosts:
# docker restarts a failed layer from zero, every attempt died on that blob, and
# the image never produced a container. Smaller layers are pulled and retried
# independently.
SPARC3D_GROUPS = {
    "sparc3d-vae": (
        "model_index.json",
        "scheduler/scheduler_config.json",
        "vae/config.json",
        "vae/model.safetensors",
    ),
    "sparc3d-512": ("transformer_512/config.json", "transformer_512/model.safetensors"),
    "sparc3d-1024": ("transformer_1024/config.json", "transformer_1024/model.safetensors"),
}
GROUPS = (*SPARC3D_GROUPS, "coarse", "encoders", "u2net")
assert tuple(name for files in SPARC3D_GROUPS.values() for name in files) == SPARC3D_FILES
# transformers builds these three from config.json alone; rembg needs only u2net.onnx.
ENCODER_FILES = ("config.json", "model.safetensors", "preprocessor_config.json")
U2NET_URL = "https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2net.onnx"
# The .ckpt is never opened: from_pretrained defaults to use_safetensors=True,
# variant="fp16".
COARSE_FILES = ("config.yaml", "model.fp16.safetensors")
MANIFEST = "bake-manifest.json"


def coarse_dir() -> Path:
    return ROOT / COARSE_ID / COARSE_SUBFOLDER


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _release(repo_id: str) -> tuple[dict[str, tuple[int, str | None]], str]:
    from huggingface_hub import HfApi

    info = HfApi(endpoint=HF_ENDPOINT).model_info(repo_id, files_metadata=True)
    published: dict[str, tuple[int, str | None]] = {}
    for entry in info.siblings or []:
        lfs = entry.lfs or {}
        digest = lfs.get("sha256") if isinstance(lfs, dict) else None
        published[entry.rfilename] = (int(lfs.get("size") or entry.size or 0), digest)
    return published, info.sha


def _fetch(url: str, target: Path, size: int | None = None, attempts: int = 5) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".partial")
    print(f"fetching {url} ({'?' if size is None else f'{size / 1e9:.2f} GB'})", flush=True)
    for attempt in range(attempts):
        existing = partial.stat().st_size if partial.exists() else 0
        if size is not None and existing >= size:
            break
        headers = {"User-Agent": "modefy-hi3d-bake"}
        if existing:
            headers["Range"] = f"bytes={existing}-"
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=60) as response:
                append = existing > 0 and getattr(response, "status", 200) == 206
                mode = "ab" if append else "wb"
                with partial.open(mode) as handle:
                    while True:
                        chunk = response.read(8 << 20)
                        if not chunk:
                            break
                        handle.write(chunk)
                        if _progress is not None:
                            _progress.add(len(chunk))
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
            if attempt == attempts - 1:
                raise SystemExit(f"{url} failed after {attempts} attempts: {exc}") from exc
            time.sleep(2**attempt)
            continue
        break
    if size is not None and partial.stat().st_size != size:
        raise SystemExit(f"{partial} is {partial.stat().st_size} bytes, expected {size}")
    partial.replace(target)


def _bake_hf_repo(
    repo_id: str,
    base: Path,
    wanted: tuple[str, ...],
    recorded: dict[str, Any],
) -> str:
    published, revision = _release(repo_id)
    entry: dict[str, Any] = {"repo": repo_id, "revision": revision, "files": {}}
    for name in wanted:
        if name not in published:
            raise SystemExit(f"{repo_id} no longer ships {name}")
        size, digest = published[name]
        target = base / name
        url = f"{HF_ENDPOINT}/{repo_id}/resolve/{revision}/{name}"
        _fetch(url, target, size)
        actual = _sha256(target)
        if digest is not None and actual != digest:
            raise SystemExit(f"{target} does not match the sha256 published for {repo_id}/{name}")
        entry["files"][name] = [size, digest or actual]
    recorded[repo_id] = entry
    return revision


def _bake_sparc3d(recorded: dict[str, Any], files: tuple[str, ...]) -> None:
    published, revision = _release(SPARC3D_ID)
    entry: dict[str, Any] = {"repo": SPARC3D_ID, "revision": revision, "files": {}}
    for name in files:
        if name not in published:
            raise SystemExit(f"{SPARC3D_ID} no longer ships {name}")
        size, digest = published[name]
        target = SPARC3D_DIR / name
        _fetch(f"{HF_ENDPOINT}/{SPARC3D_ID}/resolve/{revision}/{name}", target, size)
        actual = _sha256(target)
        if digest is not None and actual != digest:
            raise SystemExit(f"{target} does not match the sha256 published for {name}")
        entry["files"][name] = [size, digest or actual]
    recorded[SPARC3D_ID] = entry


def _bake_u2net(recorded: dict[str, Any]) -> None:
    target = U2NET_HOME / "u2net.onnx"
    _fetch(U2NET_URL, target)
    recorded["rembg/u2net.onnx"] = {
        "url": U2NET_URL,
        "files": {"u2net.onnx": [target.stat().st_size, _sha256(target)]},
    }


def _remote_size(url: str) -> int:
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "modefy-hi3d-bake"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return int(response.headers.get("Content-Length") or 0)
    except (urllib.error.URLError, TimeoutError, OSError):
        return 0


class _Progress:
    def __init__(self, total: int):
        self.total = max(0, total)
        self.done = 0
        self.next_pct = 20
        self.enabled = os.environ.get("BAKE_PROGRESS", "").strip().lower() in {"1", "true", "yes"}

    def add(self, count: int) -> None:
        self.done += count
        if not self.enabled or self.total <= 0:
            return
        while self.next_pct <= 100 and self.done * 100 >= self.next_pct * self.total:
            print(
                f"[bake] weights {self.next_pct}% "
                f"({self.done / 1e9:.1f} / {self.total / 1e9:.1f} GB)",
                flush=True,
            )
            self.next_pct += 20


_progress: _Progress | None = None


def _planned_bytes(groups: tuple[str, ...]) -> int:
    total = 0
    for group in groups:
        if group in SPARC3D_GROUPS:
            published, _revision = _release(SPARC3D_ID)
            total += sum(published[name][0] for name in SPARC3D_GROUPS[group] if name in published)
        elif group == "coarse":
            published, _revision = _release(COARSE_ID)
            total += sum(
                published[f"{COARSE_SUBFOLDER}/{name}"][0]
                for name in COARSE_FILES
                if f"{COARSE_SUBFOLDER}/{name}" in published
            )
        elif group == "encoders":
            for repo_id in (DINO_ID, CLIP_ID):
                published, _revision = _release(repo_id)
                total += sum(published[name][0] for name in ENCODER_FILES if name in published)
        elif group == "u2net":
            total += _remote_size(U2NET_URL)
    return total


def _merge_manifest(target: dict[str, Any], fresh: dict[str, Any]) -> None:
    """Fold one group's entries into the manifest earlier layers already wrote.

    SPARC3D spans three layers, so the same repo appears in several runs; its
    files must accumulate instead of the last group replacing them.
    """
    for repo, entry in fresh.items():
        existing = target.get(repo)
        if not isinstance(existing, dict):
            target[repo] = entry
            continue
        existing.setdefault("files", {}).update(entry.get("files", {}))
        if entry.get("revision"):
            existing["revision"] = entry["revision"]
        if entry.get("url"):
            existing["url"] = entry["url"]


def download(groups: tuple[str, ...] = GROUPS) -> None:
    global _progress
    _progress = _Progress(_planned_bytes(groups))
    manifest_path = ROOT / MANIFEST
    recorded: dict[str, Any] = {}
    if manifest_path.is_file():
        try:
            existing = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            existing = {}
        if isinstance(existing, dict):
            recorded = existing
    for group in groups:
        fresh: dict[str, Any] = {}
        if group in SPARC3D_GROUPS:
            _bake_sparc3d(fresh, SPARC3D_GROUPS[group])
        elif group == "coarse":
            _bake_hf_repo(COARSE_ID, coarse_dir().parent, tuple(f"{COARSE_SUBFOLDER}/{n}" for n in COARSE_FILES), fresh)
        elif group == "encoders":
            _bake_hf_repo(DINO_ID, ROOT / "local" / DINO_ID, ENCODER_FILES, fresh)
            _bake_hf_repo(CLIP_ID, ROOT / "local" / CLIP_ID, ENCODER_FILES, fresh)
        elif group == "u2net":
            _bake_u2net(fresh)
        else:
            raise SystemExit(f"unknown bake group {group!r}; choose from {', '.join(GROUPS)}")
        _merge_manifest(recorded, fresh)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(recorded, indent=2) + "\n", encoding="utf-8")


def verify() -> None:
    manifest_path = ROOT / MANIFEST
    if not manifest_path.is_file():
        raise SystemExit(f"no {manifest_path}; run the bake first")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    roots = {
        SPARC3D_ID: SPARC3D_DIR,
        COARSE_ID: coarse_dir().parent,
        DINO_ID: ROOT / "local" / DINO_ID,
        CLIP_ID: ROOT / "local" / CLIP_ID,
        "rembg/u2net.onnx": U2NET_HOME,
    }
    total = 0
    for repo, entry in manifest.items():
        base = roots.get(repo)
        if base is None:
            raise SystemExit(f"manifest names an unknown source {repo!r}")
        for name, (size, digest) in entry["files"].items():
            path = base / name
            if path.is_symlink():
                raise SystemExit(f"{path} is a symlink; the bake must store real files")
            if not path.is_file():
                raise SystemExit(f"baked file missing: {path}")
            if path.stat().st_size != size:
                raise SystemExit(f"{path} is {path.stat().st_size} bytes, expected {size}")
            if _sha256(path) != digest:
                raise SystemExit(f"{path} does not match the sha256 recorded for {repo}")
            total += size
        print(f"  {repo}@{entry.get('revision', 'pinned')[:7]} {len(entry['files'])} files ok")

    index = json.loads((SPARC3D_DIR / "model_index.json").read_text(encoding="utf-8"))
    if index.get("_class_name") != "Sparc3DPipeline":
        raise SystemExit(f"{SPARC3D_DIR}/model_index.json is not a Sparc3DPipeline")
    for stale in SPARC3D_DIR.rglob("*"):
        if stale.is_symlink() or (stale.is_file() and stale.suffix == ".ckpt"):
            raise SystemExit(f"sparc3d rejects {stale}: unexpected symlink or unsafe checkpoint")
    print(f"baked {total / 1e9:.2f} GB -> {SPARC3D_DIR}, {ROOT}, {U2NET_HOME}")


def _parse_args(argv: list[str]) -> tuple[tuple[str, ...], bool]:
    groups: list[str] = []
    verify_only = False
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--verify":
            verify_only = True
        elif arg == "--group":
            index += 1
            if index >= len(argv):
                raise SystemExit("--group needs a value")
            groups.append(argv[index])
        elif arg.startswith("--group="):
            groups.append(arg.split("=", 1)[1])
        else:
            raise SystemExit(f"unknown argument {arg!r}")
        index += 1
    return (tuple(dict.fromkeys(groups)) if groups else GROUPS), verify_only


def main() -> None:
    groups, verify_only = _parse_args(sys.argv[1:])
    if not verify_only:
        download(groups)
    verify()


if __name__ == "__main__":
    main()
