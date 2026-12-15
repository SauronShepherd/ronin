"""Versioned, serializable thresholds for Performance Studio findings."""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class PerformancePolicy:
    schema: str = "ronin.performance-policy/v1"
    skew_ratio: float = 1.75
    min_skew_task_ms: float = 1000.0
    shuffle_bytes_per_second: float = 10_000_000.0
    small_file_count: int = 100
    small_file_average_bytes: int = 128 * 1024 * 1024
    gc_ratio: float = 0.20
    min_tasks_per_stage: int = 2

    def __post_init__(self) -> None:
        if self.schema != "ronin.performance-policy/v1":
            raise ValueError("unsupported performance policy schema")
        if any(
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            for value in (
                self.skew_ratio,
                self.min_skew_task_ms,
                self.shuffle_bytes_per_second,
                self.small_file_count,
                self.small_file_average_bytes,
                self.gc_ratio,
                self.min_tasks_per_stage,
            )
        ):
            raise ValueError("performance policy thresholds are invalid")
        if any(
            not isinstance(value, int)
            for value in (self.small_file_count, self.min_tasks_per_stage)
        ):
            raise ValueError("performance policy counts must be integers")
        if (
            self.skew_ratio <= 1
            or self.min_skew_task_ms < 0
            or self.shuffle_bytes_per_second <= 0
            or self.small_file_count < 1
            or self.small_file_average_bytes < 1
            or not 0 < self.gc_ratio < 1
            or self.min_tasks_per_stage < 1
        ):
            raise ValueError("performance policy thresholds are invalid")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any] | None) -> PerformancePolicy:
        if value is None:
            return cls()
        if not isinstance(value, Mapping):
            raise ValueError("performance policy must be an object")
        allowed = set(cls.__dataclass_fields__)
        unknown = set(value) - allowed
        if unknown:
            raise ValueError(f"unknown performance policy fields: {', '.join(sorted(unknown))}")
        return cls(**dict(value))

    def to_mapping(self) -> dict[str, Any]:
        return asdict(self)
