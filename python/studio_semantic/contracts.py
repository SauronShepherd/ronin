"""Canonical semantic-model, metric and dashboard contracts for Ronin Public v1."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, TypeAlias, cast

from studio_core.canonical_json import decode as decode_canonical_json
from studio_core.canonical_json import encode as encode_canonical_json

Aggregation: TypeAlias = Literal["sum", "count", "avg", "min", "max", "distinct_count"]
FilterOperator: TypeAlias = Literal["eq", "ne", "gt", "gte", "lt", "lte", "in"]
ChartKind: TypeAlias = Literal["table", "number", "bar", "line", "area"]

_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _text(value: object, name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or "\n" in value
        or "\r" in value
        or "\x00" in value
    ):
        raise ValueError(f"{name} must be non-empty, trimmed, and single-line")
    return value


def _identifier(value: str, name: str) -> str:
    _text(value, name)
    if not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"{name} must be a SQL-safe portable identifier")
    return value


@dataclass(frozen=True, order=True, slots=True)
class SemanticDimension:
    name: str
    column: str
    data_type: str = "string"

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _identifier(self.name, "dimension name"))
        object.__setattr__(self, "column", _identifier(self.column, "dimension column"))
        _text(self.data_type, "dimension data_type")

    def to_payload(self) -> dict[str, str]:
        return {"name": self.name, "column": self.column, "data_type": self.data_type}

    @classmethod
    def from_payload(cls, payload: object) -> SemanticDimension:
        if not isinstance(payload, Mapping) or set(payload) != {"name", "column", "data_type"}:
            raise ValueError("semantic dimension has invalid shape")
        if not all(isinstance(payload[key], str) for key in payload):
            raise ValueError("semantic dimension fields must be strings")
        return cls(
            cast(str, payload["name"]),
            cast(str, payload["column"]),
            cast(str, payload["data_type"]),
        )


@dataclass(frozen=True, order=True, slots=True)
class SemanticMeasure:
    name: str
    aggregation: Aggregation
    column: str | None = None
    expression: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "name", _identifier(self.name, "measure name"))
        if not isinstance(self.aggregation, str) or self.aggregation not in {
            "sum",
            "count",
            "avg",
            "min",
            "max",
            "distinct_count",
        }:
            raise ValueError("unsupported semantic aggregation")
        if self.column is not None:
            if not isinstance(self.column, str):
                raise ValueError("measure column must be a string or null")
            object.__setattr__(self, "column", _identifier(self.column, "measure column"))
        if self.aggregation != "count" and self.column is None:
            raise ValueError("non-count measure requires a column")
        if self.expression is not None:
            if not isinstance(self.expression, str):
                raise ValueError("measure expression must be a string or null")
            _text(self.expression, "measure expression")
            if not re.fullmatch(
                r"[A-Za-z_][A-Za-z0-9_]*(?:\s*[+\-*/]\s*[A-Za-z_][A-Za-z0-9_]*)*", self.expression
            ):
                raise ValueError("measure expression contains unsupported syntax")

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "name": self.name,
            "aggregation": self.aggregation,
            "column": self.column,
        }
        if self.expression is not None:
            payload["expression"] = self.expression
        return payload

    @classmethod
    def from_payload(cls, payload: object) -> SemanticMeasure:
        if not isinstance(payload, Mapping) or set(payload) not in (
            {"name", "aggregation", "column"},
            {"name", "aggregation", "column", "expression"},
        ):
            raise ValueError("semantic measure has invalid shape")
        name = payload["name"]
        aggregation = payload["aggregation"]
        column = payload["column"]
        if not isinstance(name, str) or not isinstance(aggregation, str):
            raise ValueError("semantic measure identity fields must be strings")
        if column is not None and not isinstance(column, str):
            raise ValueError("semantic measure column must be string or null")
        expression = payload.get("expression")
        if expression is not None and not isinstance(expression, str):
            raise ValueError("semantic measure expression must be string or null")
        if aggregation not in {"sum", "count", "avg", "min", "max", "distinct_count"}:
            raise ValueError("unsupported semantic aggregation")
        return cls(name, cast(Aggregation, aggregation), column, expression)


@dataclass(frozen=True, slots=True)
class SemanticModel:
    id: str
    name: str
    source: str
    dimensions: tuple[SemanticDimension, ...] = ()
    measures: tuple[SemanticMeasure, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", _identifier(self.id, "semantic model id"))
        _text(self.name, "semantic model name")
        object.__setattr__(self, "source", _identifier(self.source, "semantic source"))
        try:
            dimensions = tuple(self.dimensions)
            measures = tuple(self.measures)
        except TypeError as exc:
            raise ValueError("semantic model dimensions/measures must be iterable") from exc
        if any(not isinstance(item, SemanticDimension) for item in dimensions):
            raise ValueError("semantic model dimensions must contain SemanticDimension values")
        if any(not isinstance(item, SemanticMeasure) for item in measures):
            raise ValueError("semantic model measures must contain SemanticMeasure values")
        dimensions = tuple(sorted(dimensions, key=lambda item: item.name))
        measures = tuple(sorted(measures, key=lambda item: item.name))
        dimension_names = [item.name for item in dimensions]
        measure_names = [item.name for item in measures]
        if len(dimension_names) != len(set(dimension_names)):
            raise ValueError("semantic dimension names must be unique")
        if len(measure_names) != len(set(measure_names)):
            raise ValueError("semantic measure names must be unique")
        if set(dimension_names) & set(measure_names):
            raise ValueError("semantic dimension and measure names must not overlap")
        object.__setattr__(self, "dimensions", dimensions)
        object.__setattr__(self, "measures", measures)

    def to_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "source": self.source,
            "dimensions": [item.to_payload() for item in self.dimensions],
            "measures": [item.to_payload() for item in self.measures],
        }

    def to_json(self) -> str:
        return encode_canonical_json(self.to_payload()).decode("utf-8")

    @classmethod
    def from_json(cls, payload: str) -> SemanticModel:
        data = decode_canonical_json(payload)
        if not isinstance(data, Mapping) or set(data) != {
            "id",
            "name",
            "source",
            "dimensions",
            "measures",
        }:
            raise ValueError("semantic model has invalid shape")
        identifier = data["id"]
        name = data["name"]
        source = data["source"]
        dimensions = data["dimensions"]
        measures = data["measures"]
        if not all(isinstance(value, str) for value in (identifier, name, source)):
            raise ValueError("semantic model identity fields must be strings")
        if not isinstance(dimensions, list) or not isinstance(measures, list):
            raise ValueError("semantic model dimensions/measures must be arrays")
        return cls(
            cast(str, identifier),
            cast(str, name),
            cast(str, source),
            tuple(SemanticDimension.from_payload(item) for item in dimensions),
            tuple(SemanticMeasure.from_payload(item) for item in measures),
        )


@dataclass(frozen=True, order=True, slots=True)
class SemanticFilter:
    dimension: str
    operator: FilterOperator
    values: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "dimension", _identifier(self.dimension, "filter dimension"))
        if not isinstance(self.operator, str) or self.operator not in {
            "eq",
            "ne",
            "gt",
            "gte",
            "lt",
            "lte",
            "in",
        }:
            raise ValueError("unsupported semantic filter operator")
        if isinstance(self.values, (str, bytes)):
            raise ValueError("semantic filter values must be an iterable of strings")
        try:
            values = tuple(self.values)
        except TypeError as exc:
            raise ValueError("semantic filter values must be an iterable of strings") from exc
        if any(not isinstance(value, str) for value in values):
            raise ValueError("semantic filter values must be strings")
        if not values:
            raise ValueError("semantic filter requires at least one value")
        if self.operator != "in" and len(values) != 1:
            raise ValueError("non-in semantic filter requires exactly one value")
        object.__setattr__(self, "values", values)

    def to_payload(self) -> dict[str, object]:
        return {"dimension": self.dimension, "operator": self.operator, "values": list(self.values)}

    @classmethod
    def from_payload(cls, payload: object) -> SemanticFilter:
        if not isinstance(payload, Mapping) or set(payload) != {"dimension", "operator", "values"}:
            raise ValueError("semantic filter has invalid shape")
        dimension, operator, values = payload["dimension"], payload["operator"], payload["values"]
        if (
            not isinstance(dimension, str)
            or not isinstance(operator, str)
            or not isinstance(values, list)
            or not all(isinstance(value, str) for value in values)
        ):
            raise ValueError("semantic filter fields have invalid types")
        return cls(dimension, cast(FilterOperator, operator), tuple(values))


@dataclass(frozen=True, slots=True)
class MetricQuery:
    model_id: str
    measures: tuple[str, ...]
    dimensions: tuple[str, ...] = ()
    filters: tuple[SemanticFilter, ...] = ()
    limit: int = 10_000

    def __post_init__(self) -> None:
        object.__setattr__(self, "model_id", _identifier(self.model_id, "metric query model_id"))
        if isinstance(self.measures, (str, bytes)) or isinstance(self.dimensions, (str, bytes)):
            raise ValueError("metric query measures/dimensions must be iterables of identifiers")
        try:
            raw_measures = tuple(self.measures)
            raw_dimensions = tuple(self.dimensions)
        except TypeError as exc:
            raise ValueError(
                "metric query measures/dimensions must be iterables of identifiers"
            ) from exc
        measures = tuple(sorted(_identifier(value, "metric measure") for value in raw_measures))
        dimensions = tuple(
            sorted(_identifier(value, "metric dimension") for value in raw_dimensions)
        )
        if not measures:
            raise ValueError("metric query requires at least one measure")
        if len(measures) != len(set(measures)) or len(dimensions) != len(set(dimensions)):
            raise ValueError("metric query fields must be unique")
        if not isinstance(self.limit, int) or isinstance(self.limit, bool):
            raise ValueError("metric query limit must be an integer")
        if self.limit < 1 or self.limit > 100_000:
            raise ValueError("metric query limit must be between 1 and 100000")
        if isinstance(self.filters, (str, bytes)):
            raise ValueError("metric query filters must be an iterable of SemanticFilter values")
        try:
            filters = tuple(self.filters)
        except TypeError as exc:
            raise ValueError(
                "metric query filters must be an iterable of SemanticFilter values"
            ) from exc
        if any(not isinstance(item, SemanticFilter) for item in filters):
            raise ValueError("metric query filters must contain SemanticFilter values")
        object.__setattr__(self, "measures", measures)
        object.__setattr__(self, "dimensions", dimensions)
        object.__setattr__(self, "filters", tuple(sorted(filters)))

    def to_payload(self) -> dict[str, object]:
        return {
            "model_id": self.model_id,
            "measures": list(self.measures),
            "dimensions": list(self.dimensions),
            "filters": [item.to_payload() for item in self.filters],
            "limit": self.limit,
        }

    @classmethod
    def from_payload(cls, payload: object) -> MetricQuery:
        if not isinstance(payload, Mapping) or set(payload) != {
            "model_id",
            "measures",
            "dimensions",
            "filters",
            "limit",
        }:
            raise ValueError("metric query has invalid shape")
        model_id, measures, dimensions, filters, limit = (
            payload[key] for key in ("model_id", "measures", "dimensions", "filters", "limit")
        )
        if (
            not isinstance(model_id, str)
            or not isinstance(measures, list)
            or not all(isinstance(value, str) for value in measures)
            or not isinstance(dimensions, list)
            or not all(isinstance(value, str) for value in dimensions)
            or not isinstance(filters, list)
            or not isinstance(limit, int)
            or isinstance(limit, bool)
        ):
            raise ValueError("metric query fields have invalid types")
        return cls(
            model_id,
            tuple(measures),
            tuple(dimensions),
            tuple(SemanticFilter.from_payload(item) for item in filters),
            limit,
        )

    def to_json(self) -> str:
        return encode_canonical_json(self.to_payload()).decode("utf-8")

    @classmethod
    def from_json(cls, payload: str) -> MetricQuery:
        return cls.from_payload(decode_canonical_json(payload))


@dataclass(frozen=True, slots=True)
class DashboardTile:
    id: str
    title: str
    chart: ChartKind
    query: MetricQuery

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", _identifier(self.id, "dashboard tile id"))
        _text(self.title, "dashboard tile title")
        if not isinstance(self.chart, str) or self.chart not in {
            "table",
            "number",
            "bar",
            "line",
            "area",
        }:
            raise ValueError("unsupported dashboard chart kind")
        if not isinstance(self.query, MetricQuery):
            raise ValueError("dashboard tile query must be a MetricQuery")

    def to_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "title": self.title,
            "chart": self.chart,
            "query": self.query.to_payload(),
        }

    @classmethod
    def from_payload(cls, payload: object) -> DashboardTile:
        if not isinstance(payload, Mapping) or set(payload) != {"id", "title", "chart", "query"}:
            raise ValueError("dashboard tile has invalid shape")
        if (
            not isinstance(payload["id"], str)
            or not isinstance(payload["title"], str)
            or not isinstance(payload["chart"], str)
        ):
            raise ValueError("dashboard tile identity fields must be strings")
        return cls(
            payload["id"],
            payload["title"],
            cast(ChartKind, payload["chart"]),
            MetricQuery.from_payload(payload["query"]),
        )


@dataclass(frozen=True, slots=True)
class DashboardDefinition:
    id: str
    name: str
    tiles: tuple[DashboardTile, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "id", _identifier(self.id, "dashboard id"))
        _text(self.name, "dashboard name")
        if isinstance(self.tiles, (str, bytes)):
            raise ValueError("dashboard tiles must be an iterable of DashboardTile values")
        try:
            raw_tiles = tuple(self.tiles)
        except TypeError as exc:
            raise ValueError(
                "dashboard tiles must be an iterable of DashboardTile values"
            ) from exc
        if any(not isinstance(tile, DashboardTile) for tile in raw_tiles):
            raise ValueError("dashboard tiles must contain DashboardTile values")
        tiles = tuple(sorted(raw_tiles, key=lambda tile: tile.id))
        ids = [tile.id for tile in tiles]
        if not tiles:
            raise ValueError("dashboard requires at least one tile")
        if len(ids) != len(set(ids)):
            raise ValueError("dashboard tile ids must be unique")
        object.__setattr__(self, "tiles", tiles)

    def to_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "tiles": [tile.to_payload() for tile in self.tiles],
        }

    def to_json(self) -> str:
        return encode_canonical_json(self.to_payload()).decode("utf-8")

    @classmethod
    def from_payload(cls, payload: object) -> DashboardDefinition:
        if not isinstance(payload, Mapping) or set(payload) != {"id", "name", "tiles"}:
            raise ValueError("dashboard has invalid shape")
        identifier, name, tiles = payload["id"], payload["name"], payload["tiles"]
        if (
            not isinstance(identifier, str)
            or not isinstance(name, str)
            or not isinstance(tiles, list)
        ):
            raise ValueError("dashboard fields have invalid types")
        return cls(identifier, name, tuple(DashboardTile.from_payload(item) for item in tiles))

    @classmethod
    def from_json(cls, payload: str) -> DashboardDefinition:
        return cls.from_payload(decode_canonical_json(payload))


__all__ = (
    "Aggregation",
    "ChartKind",
    "DashboardDefinition",
    "DashboardTile",
    "FilterOperator",
    "MetricQuery",
    "SemanticDimension",
    "SemanticFilter",
    "SemanticMeasure",
    "SemanticModel",
)
