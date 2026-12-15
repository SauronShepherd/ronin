"""Versioned quality-suite contracts shared by ML validation layers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from typing import cast

from studio_core.canonical_json import decode as decode_canonical_json
from studio_core.canonical_json import encode as encode_canonical_json

from .catalog import validate_catalog_version


def _finite(value: int | float) -> bool:
    import math

    try:
        return math.isfinite(value)
    except OverflowError:
        return False


@dataclass(frozen=True, slots=True)
class QualityExpectation:
    id: str
    column: str
    rule: str
    severity: str = "failure"
    value: int | float | None = None

    def __post_init__(self) -> None:
        for item, name in ((self.id, "expectation id"), (self.column, "expectation column")):
            if not isinstance(item, str) or not item or item != item.strip() or len(item) > 256:
                raise ValueError(f"{name} must be trimmed text of at most 256 characters")
        if not isinstance(self.rule, str) or self.rule not in {
            "not_null",
            "numeric",
            "min",
            "max",
            "min_distinct",
        }:
            raise ValueError("unsupported quality expectation rule")
        if not isinstance(self.severity, str) or self.severity not in {"warning", "failure"}:
            raise ValueError("quality expectation severity must be warning or failure")
        if self.rule in {"min", "max"}:
            if (
                not isinstance(self.value, (int, float))
                or isinstance(self.value, bool)
                or not _finite(self.value)
            ):
                raise ValueError(f"quality expectation {self.rule} requires a finite number")
        elif self.rule == "min_distinct":
            if not isinstance(self.value, int) or isinstance(self.value, bool) or self.value < 1:
                raise ValueError("min_distinct requires a positive integer value")
        elif self.value is not None:
            raise ValueError(f"quality expectation {self.rule} does not accept a value")

    def to_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "column": self.column,
            "rule": self.rule,
            "severity": self.severity,
            "value": self.value,
        }

    def to_json(self) -> str:
        return encode_canonical_json(self.to_payload()).decode("utf-8")

    @property
    def digest(self) -> str:
        return sha256(encode_canonical_json(self.to_payload())).hexdigest()


@dataclass(frozen=True, slots=True)
class QualitySuite:
    id: str
    version: int
    expectations: tuple[QualityExpectation, ...]
    schema: str = "ronin.ml-quality-suite/v1"

    def __post_init__(self) -> None:
        if (
            not isinstance(self.id, str)
            or not self.id
            or self.id != self.id.strip()
            or len(self.id) > 256
        ):
            raise ValueError("quality suite id must be trimmed text of at most 256 characters")
        if self.schema != "ronin.ml-quality-suite/v1":
            raise ValueError("unsupported quality suite schema")
        validate_catalog_version(self.version, "quality suite")
        if (
            not isinstance(self.expectations, tuple)
            or not self.expectations
            or len(self.expectations) > 64
            or any(not isinstance(item, QualityExpectation) for item in self.expectations)
            or len({item.id for item in self.expectations}) != len(self.expectations)
        ):
            raise ValueError("quality suite requires 1 to 64 uniquely identified expectations")
        object.__setattr__(
            self, "expectations", tuple(sorted(self.expectations, key=lambda item: item.id))
        )

    def to_payload(self) -> dict[str, object]:
        return {
            "schema": self.schema,
            "id": self.id,
            "version": self.version,
            "expectations": [item.to_payload() for item in self.expectations],
        }

    def to_json(self) -> str:
        return encode_canonical_json(self.to_payload()).decode("utf-8")

    @property
    def digest(self) -> str:
        return sha256(encode_canonical_json(self.to_payload())).hexdigest()

    @classmethod
    def from_payload(cls, payload: object) -> QualitySuite:
        if (
            not isinstance(payload, Mapping)
            or set(payload) != {"schema", "id", "version", "expectations"}
            or not isinstance(payload.get("schema"), str)
            or not isinstance(payload.get("id"), str)
            or not isinstance(payload.get("version"), int)
            or isinstance(payload.get("version"), bool)
            or not isinstance(payload.get("expectations"), list)
        ):
            raise ValueError("quality suite has invalid shape")
        expectations: list[QualityExpectation] = []
        for item in cast(list[object], payload["expectations"]):
            if not isinstance(item, Mapping) or set(item) != {
                "id",
                "column",
                "rule",
                "severity",
                "value",
            }:
                raise ValueError("quality expectation has invalid shape")
            expectations.append(
                QualityExpectation(
                    cast(str, item["id"]),
                    cast(str, item["column"]),
                    cast(str, item["rule"]),
                    cast(str, item["severity"]),
                    cast(int | float | None, item["value"]),
                )
            )
        return cls(
            cast(str, payload["id"]),
            cast(int, payload["version"]),
            tuple(expectations),
            cast(str, payload["schema"]),
        )

    @classmethod
    def from_json(cls, payload: str) -> QualitySuite:
        return cls.from_payload(decode_canonical_json(payload))


__all__ = ("QualityExpectation", "QualitySuite")
