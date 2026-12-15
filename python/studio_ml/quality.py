"""Tabular profiling and declarative quality gates for Machine Learning Studio."""

from __future__ import annotations

# ruff: noqa: E501
import math
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, cast

from .domain import Lab
from .quality_contracts import QualityExpectation, QualitySuite

__all__ = (
    "QualityExpectation",
    "QualitySuite",
    "QualityExpectationResult",
    "ColumnProfile",
    "QualityReport",
    "profile_and_validate",
    "validate_quality_suite",
)


@dataclass(frozen=True, slots=True)
class QualityExpectationResult:
    id: str
    column: str
    rule: str
    severity: str
    passed: bool
    message: str

    def to_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "column": self.column,
            "rule": self.rule,
            "severity": self.severity,
            "passed": self.passed,
            "message": self.message,
        }


@dataclass(frozen=True)
class ColumnProfile:
    name: str
    dtype: str
    row_count: int
    null_count: int
    distinct_count: int
    constant: bool

    def to_payload(self) -> dict[str, object]:
        return {
            "name": self.name,
            "dtype": self.dtype,
            "row_count": self.row_count,
            "null_count": self.null_count,
            "distinct_count": self.distinct_count,
            "constant": self.constant,
        }


@dataclass(frozen=True)
class QualityReport:
    row_count: int
    profiles: tuple[ColumnProfile, ...]
    warnings: tuple[str, ...]
    failures: tuple[str, ...]
    suite_id: str | None = None
    suite_version: int | None = None
    expectations: tuple[QualityExpectationResult, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.failures

    def to_payload(self) -> dict[str, object]:
        return {
            "row_count": self.row_count,
            "passed": self.passed,
            "profiles": [profile.to_payload() for profile in self.profiles],
            "warnings": list(self.warnings),
            "failures": list(self.failures),
            "suite": (
                {"id": self.suite_id, "version": self.suite_version}
                if self.suite_id is not None
                else None
            ),
            "expectations": [item.to_payload() for item in self.expectations],
        }


def profile_and_validate(
    lab: Lab,
    rows: list[dict[str, Any]],
    *,
    min_rows: int = 4,
    suite: QualitySuite | None = None,
) -> QualityReport:
    validate_quality_suite(lab, suite)
    names = ([lab.target] if lab.target is not None else []) + [
        feature.column for feature in lab.features
    ]
    profiles: list[ColumnProfile] = []
    warnings: list[str] = []
    failures: list[str] = []
    if len(rows) < min_rows:
        failures.append(f"dataset has {len(rows)} rows; minimum is {min_rows}")
    for name in names:
        values = [row.get(name) for row in rows]
        non_null = [value for value in values if value is not None]
        distinct = {_distinct_value_key(value) for value in non_null}
        profile = ColumnProfile(
            name=name,
            dtype=type(non_null[0]).__name__ if non_null else "unknown",
            row_count=len(rows),
            null_count=len(values) - len(non_null),
            distinct_count=len(distinct),
            constant=len(distinct) <= 1,
        )
        profiles.append(profile)
        if profile.null_count:
            warnings.append(f"column {name!r} contains {profile.null_count} null values")
        if profile.constant:
            warnings.append(f"column {name!r} is constant")
    target_name = lab.target
    target_profile = next((profile for profile in profiles if profile.name == target_name), None)
    if target_profile is not None and lab.task == "classification" and target_name is not None:
        if target_profile.distinct_count < 2:
            failures.append("classification target must contain at least two classes")
        counts: dict[object, int] = {}
        for row in rows:
            key = _distinct_value_key(row.get(target_name))
            counts[key] = counts.get(key, 0) + 1
        if counts and min(counts.values()) < 2:
            failures.append("each classification class must contain at least two rows")
    expectation_results: list[QualityExpectationResult] = []
    if suite is not None:
        for expectation in suite.expectations:
            values = [row.get(expectation.column) for row in rows]
            passed = _expectation_passes(expectation, values)
            message = (
                "expectation passed"
                if passed
                else f"expectation {expectation.id!r} failed for column {expectation.column!r}"
            )
            expectation_results.append(
                QualityExpectationResult(
                    expectation.id,
                    expectation.column,
                    expectation.rule,
                    expectation.severity,
                    passed,
                    message,
                )
            )
            if not passed:
                messages = warnings if expectation.severity == "warning" else failures
                messages.append(message)
    return QualityReport(
        len(rows),
        tuple(profiles),
        tuple(warnings),
        tuple(failures),
        suite.id if suite is not None else None,
        suite.version if suite is not None else None,
        tuple(expectation_results),
    )


def validate_quality_suite(lab: Lab, suite: QualitySuite | None) -> None:
    if suite is None:
        return
    allowed_columns = {feature.column for feature in lab.features}
    if lab.target is not None:
        allowed_columns.add(lab.target)
    for expectation in suite.expectations:
        if expectation.column not in allowed_columns:
            raise ValueError(
                f"quality expectation references a column outside this Lab: {expectation.column}"
            )


def _expectation_passes(expectation: QualityExpectation, values: list[object]) -> bool:
    if expectation.rule == "not_null":
        return bool(values) and all(value is not None for value in values)
    if expectation.rule == "numeric":
        return bool(values) and all(
            isinstance(value, (int, float)) and not isinstance(value, bool) and _finite(value)
            for value in values
        )
    if expectation.rule in {"min", "max"}:
        if not values or any(
            not isinstance(value, (int, float)) or isinstance(value, bool) or not _finite(value)
            for value in values
        ):
            return False
        threshold = cast(int | float, expectation.value)
        return all(
            value >= threshold if expectation.rule == "min" else value <= threshold
            for value in cast(list[int | float], values)
        )
    if expectation.rule == "min_distinct":
        return len({_distinct_value_key(value) for value in values if value is not None}) >= cast(
            int, expectation.value
        )
    return False


def _distinct_value_key(value: object) -> object:
    """Create a stable, type-aware key for JSON-compatible distinct values."""
    if value is None:
        return ("null",)
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, int):
        return ("number", Decimal(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            return ("non-finite-number", repr(value))
        return ("number", Decimal(str(value)))
    if isinstance(value, str):
        return ("string", value)
    if isinstance(value, Mapping):
        if any(not isinstance(key, str) for key in value):
            return ("other", type(value).__qualname__, repr(value))
        return (
            "object",
            tuple(sorted((key, _distinct_value_key(child)) for key, child in value.items())),
        )
    if isinstance(value, (list, tuple)):
        return ("array", tuple(_distinct_value_key(child) for child in value))
    return ("other", type(value).__qualname__, repr(value))


def _finite(value: int | float) -> bool:
    try:
        return math.isfinite(value)
    except OverflowError:
        return False
