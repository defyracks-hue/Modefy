"""Face preparation for portrait likeness mode.

Detects the largest face in a photo, crops it square with a margin, restores and
upscales it, and embeds it with ArcFace so the likeness of a generated model can
be measured against the source photo.

Runs offline: every model is read from --model-dir, nothing is downloaded.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from PIL import Image

EXIT_NO_FACE = 2
EXIT_NO_RESTORER = 3

DEFAULT_MODEL_DIR = os.environ.get("MODEFY_FACE_MODEL_DIR", "weights-hunyuan")
DEFAULT_UPSCALE = int(os.environ.get("MODEFY_FACE_UPSCALE", "1024"))
DEFAULT_MARGIN = float(os.environ.get("MODEFY_FACE_MARGIN", "0.25"))
DEFAULT_DET_SIZE = int(os.environ.get("MODEFY_FACE_DET_SIZE", "640"))
EMBEDDING_DIM = 512


@dataclass
class FaceResult:
    source: str
    crop: str
    restored: str
    detector: str
    detection_score: float
    restorer: str
    upscale: int
    embedding_dim: int = EMBEDDING_DIM
    embedding_norm: float = 0.0
    face_box: list[float] = field(default_factory=list)
    original_size: list[int] = field(default_factory=list)
    restored_size: list[int] = field(default_factory=list)

    def to_json(self) -> str:
        return json.dumps(self.__dict__, indent=2, sort_keys=True)


def _load_detector(model_dir: str):
    from insightface.app import FaceAnalysis

    app = FaceAnalysis(name="buffalo_l", root=model_dir, providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(DEFAULT_DET_SIZE, DEFAULT_DET_SIZE))
    return app


def detect_largest_face(app, image_rgb: np.ndarray) -> Optional[tuple[list[float], float]]:
    faces = app.get(image_rgb)
    if not faces:
        return None
    best = max(faces, key=lambda f: float((f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])))
    return [float(v) for v in best.bbox], float(getattr(best, "det_score", 0.0))


def crop_square(image_rgb: np.ndarray, bbox: list[float], margin: float) -> np.ndarray:
    height, width = image_rgb.shape[:2]
    x1, y1, x2, y2 = bbox
    side = max(x2 - x1, y2 - y1) * (1.0 + 2.0 * margin)
    cx, cy = (x1 + x2) / 2.0, (y1 + y2) / 2.0
    left = max(0, int(round(cx - side / 2.0)))
    top = max(0, int(round(cy - side / 2.0)))
    right = min(width, left + int(round(side)))
    bottom = min(height, top + int(round(side)))
    side_px = min(right - left, bottom - top)
    if side_px < 8:
        raise ValueError("face crop is degenerate")
    return image_rgb[top:top + side_px, left:left + side_px]


def _codeformer_path(model_dir: str) -> Optional[str]:
    candidate = os.path.join(model_dir, "CodeFormer", "codeformer.pth")
    return candidate if os.path.exists(candidate) else None


def _gfpgan_path(model_dir: str) -> Optional[str]:
    for name in ("GFPGANv1.4.pth", "GFPGANv1.3.pth", "GFPGANCleanv1-NoCE-C2.pth"):
        candidate = os.path.join(model_dir, name)
        if os.path.exists(candidate):
            return candidate
    return None


def _realesrgan_path(model_dir: str) -> Optional[str]:
    candidate = os.path.join(model_dir, "RealESRGAN_x4plus.pth")
    return candidate if os.path.exists(candidate) else None


def _restore_spandrel(image_rgb: np.ndarray, model_dir: str, upscale: int, tile: int = 192, pad: int = 16) -> np.ndarray:
    import torch
    from spandrel import ModelLoader

    descriptor = ModelLoader().load_from_file(_realesrgan_path(model_dir))
    net = descriptor.model.to("cpu").eval()
    scale = int(descriptor.scale)
    height, width = image_rgb.shape[:2]
    canvas = np.zeros((height * scale, width * scale, 3), dtype=np.uint8)
    for top in range(0, height, tile):
        for left in range(0, width, tile):
            bottom, right = min(height, top + tile), min(width, left + tile)
            t0, l0 = max(0, top - pad), max(0, left - pad)
            b0, r0 = min(height, bottom + pad), min(width, right + pad)
            patch = image_rgb[t0:b0, l0:r0].astype(np.float32) / 255.0
            tensor = torch.from_numpy(np.transpose(patch, (2, 0, 1))[None])
            with torch.no_grad():
                out = net(tensor).clamp(0.0, 1.0)
            out = (out[0].numpy().transpose(1, 2, 0) * 255.0).astype(np.uint8)
            canvas[top * scale:bottom * scale, left * scale:right * scale] = out[
                (top - t0) * scale:(bottom - t0) * scale, (left - l0) * scale:(right - l0) * scale
            ]
    if upscale and upscale != height * scale:
        canvas = np.asarray(Image.fromarray(canvas).resize((upscale, upscale), Image.LANCZOS))
    return canvas


def _restore_codeformer(image_rgb: np.ndarray, model_dir: str, upscale: int) -> np.ndarray:
    from codeformer.basicsr.utils import img2tensor, tensor2img
    from codeformer.basicsr.archs.rrdbnet_arch import RRDBNet
    from codeformer.facelib.utils.face_restoration_helper import FaceRestoreHelper
    from basicsr.utils.registry import ARCH_REGISTRY  # noqa: F401  (CodeFormer registers here)
    import torch
    from codeformer.basicsr.utils.registry import ARCH_REGISTRY as CF_REGISTRY

    net = CF_REGISTRY.build(
        dict(
            type="CodeFormer",
            dim_embd=512,
            codebook_size=1024,
            n_head=8,
            n_layers=9,
            connect_list=["32", "64", "128", "256"],
        )
    )
    checkpoint = torch.load(_codeformer_path(model_dir), map_location="cpu")
    state = checkpoint.get("params_ema", checkpoint.get("params", checkpoint))
    net.load_state_dict(state)
    net.eval()

    helper = FaceRestoreHelper(
        upscale_factor=upscale // 512 if upscale >= 512 else 1,
        face_size=512,
        use_parse=True,
        device="cpu",
    )
    helper.read_image(image_rgb)
    helper.get_face_landmarks_5(only_center_face=True, resize=640, eye_dist_threshold=5)
    helper.align_warp_face()
    for cropped in helper.cropped_faces:
        tensor = img2tensor(cropped / 255.0, bgr2rgb=True, float32=True).unsqueeze(0)
        with torch.no_grad():
            _, _, restored = net(tensor, w=0.7, adain=True)
        restored = tensor2img(restored, rgb2bgr=True, min_max=(-1, 1))
        helper.add_restored_face(restored)
    helper.get_inverse_affine(None)
    out = helper.paste_faces_to_input_image()
    return out[:, :, ::-1]


def _restore_gfpgan(image_rgb: np.ndarray, model_dir: str, upscale: int) -> np.ndarray:
    from gfpgan import GFPGANer

    restorer = GFPGANer(
        model_path=_gfpgan_path(model_dir),
        upscale=upscale,
        arch="clean",
        channel_multiplier=2,
        bg_upsampler=None,
    )
    _, _, restored = restorer.enhance(image_rgb[:, :, ::-1], has_aligned=False, only_center_face=True, paste_back=True)
    return restored[:, :, ::-1]


def _restore_realesrgan(image_rgb: np.ndarray, model_dir: str, upscale: int) -> np.ndarray:
    import torch
    from basicsr.archs.rrdbnet_arch import RRDBNet
    from realesrgan import RealESRGANer

    model = RRDBNet(num_in_ch=3, num_out_ch=3, num_feat=64, num_block=23, num_grow_ch=32, scale=4)
    upsampler = RealESRGANer(
        scale=4,
        model_path=_realesrgan_path(model_dir),
        model=model,
        tile=256,
        tile_pad=10,
        pre_pad=0,
        half=False,
        device=torch.device("cpu"),
    )
    out, _ = upsampler.enhance(image_rgb[:, :, ::-1], outscale=upscale)
    return out[:, :, ::-1]


def restore_face(image_rgb: np.ndarray, model_dir: str, upscale: int, prefer: str = "auto") -> tuple[np.ndarray, str]:
    order = ["realesrgan_spandrel", "codeformer", "gfpgan", "realesrgan"]
    if prefer != "auto":
        order = [prefer]
    errors = []
    for backend in order:
        try:
            if backend == "realesrgan_spandrel" and _realesrgan_path(model_dir):
                return _restore_spandrel(image_rgb, model_dir, upscale), "realesrgan-spandrel"
            if backend == "codeformer" and _codeformer_path(model_dir):
                return _restore_codeformer(image_rgb, model_dir, upscale), "codeformer"
            if backend == "gfpgan" and _gfpgan_path(model_dir):
                return _restore_gfpgan(image_rgb, model_dir, upscale), "gfpgan"
            if backend == "realesrgan" and _realesrgan_path(model_dir):
                return _restore_realesrgan(image_rgb, model_dir, upscale), "realesrgan"
            errors.append(f"{backend}: unavailable")
        except Exception as exc:
            errors.append(f"{backend}: {type(exc).__name__}: {exc}")
    raise RuntimeError(
        "no face restorer available; install gfpgan/realesrgan and place the weights in "
        f"{model_dir} (tried {', '.join(errors) or 'none'})"
    )


def embed_face(app, image_rgb: np.ndarray) -> np.ndarray:
    embedding = app.get(image_rgb)
    if not embedding:
        raise ValueError("no face detected in the prepared crop")
    vector = np.asarray(embedding[0].embedding, dtype=np.float32)
    norm = float(np.linalg.norm(vector))
    if norm == 0.0:
        raise ValueError("embedding is zero")
    return vector / norm


def prepare(
    input_path: str,
    out_dir: str,
    model_dir: str = DEFAULT_MODEL_DIR,
    upscale: int = DEFAULT_UPSCALE,
    margin: float = DEFAULT_MARGIN,
    restorer: str = "auto",
) -> FaceResult:
    image = Image.open(input_path).convert("RGB")
    image_rgb = np.asarray(image)
    app = _load_detector(model_dir)
    detected = detect_largest_face(app, image_rgb)
    if detected is None:
        raise LookupError("no face found in the input image")
    bbox, score = detected
    crop = crop_square(image_rgb, bbox, margin)
    restored, used = restore_face(crop, model_dir, upscale, restorer)
    embedding = embed_face(app, restored)

    os.makedirs(out_dir, exist_ok=True)
    crop_path = os.path.join(out_dir, "face_crop.png")
    restored_path = os.path.join(out_dir, "face_restored.png")
    Image.fromarray(crop).save(crop_path)
    Image.fromarray(restored).save(restored_path)

    result = FaceResult(
        source=os.path.abspath(input_path),
        crop=crop_path,
        restored=restored_path,
        detector="insightface-buffalo_l",
        detection_score=round(score, 4),
        restorer=used,
        upscale=upscale,
        embedding_norm=round(float(np.linalg.norm(embedding)), 6),
        face_box=[round(v, 2) for v in bbox],
        original_size=[int(image.width), int(image.height)],
        restored_size=[int(restored.shape[1]), int(restored.shape[0])],
    )
    with open(os.path.join(out_dir, "identity.json"), "w") as handle:
        handle.write(result.to_json())
    with open(os.path.join(out_dir, "identity.npy"), "wb") as handle:
        np.save(handle, embedding)
    return result


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="prepare a face photo for portrait likeness mode")
    parser.add_argument("--input", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--model-dir", default=DEFAULT_MODEL_DIR)
    parser.add_argument("--upscale", type=int, default=DEFAULT_UPSCALE)
    parser.add_argument("--margin", type=float, default=DEFAULT_MARGIN)
    parser.add_argument("--restorer", default="auto", choices=["auto", "realesrgan_spandrel", "codeformer", "gfpgan", "realesrgan"])
    args = parser.parse_args(argv)

    try:
        result = prepare(args.input, args.out, args.model_dir, args.upscale, args.margin, args.restorer)
    except LookupError as exc:
        print(f"face_prep: {exc}", file=sys.stderr)
        return EXIT_NO_FACE
    except RuntimeError as exc:
        print(f"face_prep: {exc}", file=sys.stderr)
        return EXIT_NO_RESTORER
    print(result.to_json())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())