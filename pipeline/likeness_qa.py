"""Identity scoring for portrait likeness mode: ArcFace cosine, best attempt, retry budget."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Optional

import numpy as np

DEFAULT_THRESHOLD = float(os.environ.get("MODEFY_LIKENESS_THRESHOLD", "0.60"))
DEFAULT_BUDGET = int(os.environ.get("MODEFY_LIKENESS_BUDGET", "3"))


def cosine(a, b) -> float:
    left = np.asarray(a, dtype=np.float64)
    right = np.asarray(b, dtype=np.float64)
    denom = float(np.linalg.norm(left) * np.linalg.norm(right))
    if denom == 0.0:
        raise ValueError("cosine is undefined for a zero vector")
    return float(np.dot(left, right) / denom)


def score(embedding, source, threshold: float = DEFAULT_THRESHOLD) -> dict:
    value = cosine(embedding, source)
    return {"cosine": round(value, 4), "passed": value >= threshold, "threshold": threshold}


def rank(attempts: list[dict]) -> list[dict]:
    return sorted(attempts, key=lambda item: item["cosine"], reverse=True)


def evaluate(attempts: list[dict], source, threshold: float = DEFAULT_THRESHOLD, budget: int = DEFAULT_BUDGET) -> dict:
    if not attempts:
        raise ValueError("no attempts to evaluate")
    scored = []
    for attempt in attempts:
        scored.append({**attempt, **score(attempt["embedding"], source, threshold)})
    ordered = rank(scored)
    winner = ordered[0]
    return {
        "best": winner,
        "passed": winner["passed"],
        "attempts": len(scored),
        "budget": budget,
        "exhausted": len(scored) >= budget,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="score portrait likeness attempts")
    parser.add_argument("--attempts", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD)
    parser.add_argument("--budget", type=int, default=DEFAULT_BUDGET)
    args = parser.parse_args(argv)

    with open(args.attempts) as handle:
        attempts = json.load(handle)
    with open(args.source, "rb") as handle:
        source = np.load(handle)
    result = evaluate(attempts, source, args.threshold, args.budget)
    with open(args.out, "w") as handle:
        json.dump(result, handle, indent=2)
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())