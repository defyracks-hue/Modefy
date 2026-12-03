"""Portrait post-stage: ComfyUI mesh finish, front render, ArcFace likeness score."""

from __future__ import annotations

import json
import os
from typing import Optional

import numpy as np

import comfy_post
import likeness_qa
from face_prep import _load_detector, embed_face

WORKFLOW_DIR = os.environ.get("MODEFY_COMFY_WORKFLOWS", "comfyui/workflows")


def _workflow(name: str) -> dict:
    with open(os.path.join(WORKFLOW_DIR, name)) as handle:
        return json.load(handle)


def _embed_first_image(path: str, model_dir: str) -> np.ndarray:
    from PIL import Image

    image = np.asarray(Image.open(path).convert("RGB"))
    app = _load_detector(model_dir)
    return embed_face(app, image)


def run(
    glb_path: str,
    face_restored: str,
    identity_path: str,
    out_dir: str,
    model_dir: str = "weights-hunyuan",
    timeout: float = 1800.0,
    client: Optional[comfy_post.ComfyClient] = None,
) -> dict:
    client = client or comfy_post.ComfyClient()
    client.upload_image(face_restored)
    finished = client.run(_workflow("portrait-post.json"), out_dir, timeout)
    renders = client.run(_workflow("portrait-render.json"), out_dir, timeout)
    with open(identity_path, "rb") as handle:
        source = np.load(handle)
    embedding = _embed_first_image(renders[0], model_dir)
    scored = likeness_qa.evaluate([{"seed": 0, "embedding": embedding}], source)
    return {"files": finished, "renders": renders, "likeness": scored}