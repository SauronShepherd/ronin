"""Dependency-free Prometheus text exposition for normalized metrics."""

from __future__ import annotations

import re
from collections.abc import Iterable

from .contracts import MetricPoint

_NAME = re.compile(r"[^a-zA-Z0-9_:]")


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _prometheus_name(value: str, *, label: bool = False) -> str:
    normalized = _NAME.sub("_", value)
    if not normalized or not (normalized[0].isalpha() or normalized[0] == "_"):
        normalized = "ronin_" + normalized
    if label and ":" in normalized:
        normalized = normalized.replace(":", "_")
    return normalized


def prometheus_text(points: Iterable[MetricPoint], *, max_points: int = 10_000) -> str:
    """Render bounded metrics deterministically as Prometheus exposition text."""
    if (
        not isinstance(max_points, int)
        or isinstance(max_points, bool)
        or not 1 <= max_points <= 100_000
    ):
        raise ValueError("Prometheus max_points must be an integer between 1 and 100000")
    selected = list(points)
    if len(selected) > max_points:
        raise ValueError("Prometheus export exceeds configured point limit")
    lines: list[str] = []
    for point in sorted(selected, key=lambda item: (item.name, item.attributes, item.observed_at)):
        name = _prometheus_name(point.name)
        labels = ""
        if point.attributes:
            normalized_labels = tuple(
                (_prometheus_name(key, label=True), value) for key, value in point.attributes
            )
            if len({key for key, _ in normalized_labels}) != len(normalized_labels):
                raise ValueError("Prometheus labels collide after normalization")
            labels = (
                "{"
                + ",".join(
                    f'{key}="{_escape_label(value)}"' for key, value in normalized_labels
                )
                + "}"
            )
        lines.append(f"{name}{labels} {point.value!r}")
    return "\n".join(lines) + ("\n" if lines else "")


__all__ = ["prometheus_text"]
