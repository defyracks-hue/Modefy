import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import likeness_qa


def _pair(value: float) -> tuple[np.ndarray, np.ndarray]:
    left = np.zeros(512, dtype=np.float32)
    right = np.zeros(512, dtype=np.float32)
    left[0] = 1.0
    right[0] = value
    right[1] = float(np.sqrt(max(0.0, 1.0 - value * value)))
    return left, right


def test_cosine_of_identical_vectors_is_one():
    left, _ = _pair(1.0)

    assert likeness_qa.cosine(left, left) == pytest.approx(1.0)


def test_score_marks_a_pass_above_threshold():
    source, candidate = _pair(0.71)

    result = likeness_qa.score(candidate, source)

    assert result["cosine"] == pytest.approx(0.71, abs=1e-3)
    assert result["passed"] is True
    assert result["threshold"] == likeness_qa.DEFAULT_THRESHOLD


def test_evaluate_keeps_the_best_attempt():
    source, low = _pair(0.42)
    _, high = _pair(0.71)
    attempts = [{"seed": 1, "embedding": low}, {"seed": 2, "embedding": high}]

    result = likeness_qa.evaluate(attempts, source)

    assert result["best"]["seed"] == 2
    assert result["passed"] is True


def test_evaluate_reports_failure_and_budget_exhaustion():
    source, low = _pair(0.2)
    _, lower = _pair(0.3)
    attempts = [{"seed": 1, "embedding": low}, {"seed": 2, "embedding": lower}]

    result = likeness_qa.evaluate(attempts, source, budget=2)

    assert result["passed"] is False
    assert result["exhausted"] is True


def test_zero_vector_is_rejected():
    with pytest.raises(ValueError):
        likeness_qa.cosine(np.zeros(512), np.zeros(512))