"""Fail-closed audit for the ten-pass F01-F30 qualification matrix."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ITERATIONS = tuple(range(1, 11))
FEATURES = tuple(range(1, 31))
VALID_STATES = {"COMPLETE", "FAILED_WITH_REMEDIATION"}


def expected_pairs() -> set[tuple[int, int]]:
    return {(iteration, feature) for iteration in ITERATIONS for feature in FEATURES}


def audit(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or not isinstance(payload.get("reviews"), list):
        raise ValueError("matrix must be an object with a reviews list")
    seen: set[tuple[int, int]] = set()
    invalid: list[str] = []
    for index, review in enumerate(payload["reviews"]):
        if not isinstance(review, dict):
            invalid.append(f"reviews[{index}] is not an object")
            continue
        iteration = review.get("iteration")
        feature = review.get("feature")
        pair: tuple[int, int] | None = None
        if not isinstance(iteration, int) or iteration not in ITERATIONS:
            invalid.append(f"reviews[{index}] has invalid iteration")
        if not isinstance(feature, int) or feature not in FEATURES:
            invalid.append(f"reviews[{index}] has invalid feature")
        if isinstance(iteration, int) and isinstance(feature, int):
            pair = (iteration, feature)
            if pair in seen:
                invalid.append(f"duplicate pair I{iteration:02d}-F{feature:02d}")
            seen.add(pair)
        if review.get("state") not in VALID_STATES:
            invalid.append(f"I{iteration:02d}-F{feature:02d} has incomplete state")
        for field in ("commit", "command", "result", "evidence"):
            if not isinstance(review.get(field), str) or not review[field].strip():
                invalid.append(f"I{iteration:02d}-F{feature:02d} missing {field}")
    expected = expected_pairs()
    missing = sorted(expected - seen)
    extra = sorted(seen - expected)
    return {
        "expected": len(expected),
        "observed": len(payload["reviews"]),
        "unique": len(seen),
        "complete": len(expected - set(missing)) == len(expected),
        "missing": [f"I{i:02d}-F{f:02d}" for i, f in missing],
        "extra": [f"I{i:02d}-F{f:02d}" for i, f in extra],
        "invalid": invalid,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("matrix", type=Path)
    args = parser.parse_args()
    try:
        result = audit(json.loads(args.matrix.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(json.dumps({"complete": False, "error": str(exc)}, indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["complete"] and not result["invalid"] else 1


if __name__ == "__main__":
    sys.exit(main())
