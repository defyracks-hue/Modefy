import json
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import face_prep

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
FACE = os.path.join(FIXTURES, "face.jpg")
BLANK = os.path.join(FIXTURES, "blank.png")
MODEL_DIR = os.environ.get("MODEFY_FACE_MODEL_DIR", "weights-hunyuan")


def test_prepare_writes_crop_restored_and_embedding(tmp_path):
    result = face_prep.prepare(FACE, str(tmp_path), MODEL_DIR, upscale=1024)

    assert os.path.exists(result.crop)
    assert os.path.exists(result.restored)
    assert result.embedding_dim == 512
    assert result.embedding_norm == pytest.approx(1.0, abs=1e-3)
    assert result.restorer
    assert result.detection_score > 0.5

    identity = json.loads((tmp_path / "identity.json").read_text())
    assert identity["restorer"] == result.restorer
    assert identity["original_size"] == list(result.original_size)

    embedding = np.load(tmp_path / "identity.npy")
    assert embedding.shape == (512,)
    assert np.linalg.norm(embedding) == pytest.approx(1.0, abs=1e-3)

    restored = face_prep.Image.open(result.restored)
    assert restored.size == (result.restored_size[0], result.restored_size[1])
    assert min(result.restored_size) >= 1024


def test_prepare_rejects_a_photo_without_a_face(tmp_path):
    with pytest.raises(LookupError):
        face_prep.prepare(BLANK, str(tmp_path), MODEL_DIR, upscale=1024)


def test_main_exit_codes(tmp_path):
    assert face_prep.main(["--input", BLANK, "--out", str(tmp_path), "--model-dir", MODEL_DIR]) == face_prep.EXIT_NO_FACE
    assert face_prep.main(["--input", FACE, "--out", str(tmp_path), "--model-dir", MODEL_DIR]) == 0


def test_crop_square_keeps_the_face_inside_the_frame():
    image = np.zeros((400, 600, 3), dtype=np.uint8)
    crop = face_prep.crop_square(image, [250.0, 150.0, 350.0, 300.0], 0.25)

    assert crop.shape[0] == crop.shape[1]
    assert crop.shape[0] >= 200