"""Materialized knowledge-graph and provider-neutral Graph IR contracts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, TypeAlias, cast

from studio_core.ontology import KnowledgeObjectRef, OntologyId

GraphScalar: TypeAlias = None | bool | int | float | str
FilterOperator: TypeAlias = Literal["eq", "ne", "gt", "gte", "lt", "lte"]
TraverseDirection: TypeAlias = Literal["out", "in"]


def _text(value: object, name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be text")
    if (
        not value
        or value != value.strip()
        or "\n" in value
        or "\r" in value
        or "\x00" in value
    ):
        raise ValueError(f"{name} must be non-empty, trimmed, and single-line")
    return value


def _scalar(value: object, name: str) -> GraphScalar:
    if value is not None and not isinstance(value, (bool, int, float, str)):
        raise TypeError(f"{name} must be scalar")
    if isinstance(value, float) and (
        value != value or value in (float("inf"), float("-inf"))
    ):
        raise ValueError(f"{name} must be finite")
    return cast(GraphScalar, value)


@dataclass(frozen=True, slots=True)
class GraphObject:
    ref: KnowledgeObjectRef
    properties: tuple[tuple[str, GraphScalar], ...]

    def __post_init__(self) -> None:
        normalized: list[tuple[str, GraphScalar]] = []
        for item in self.properties:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError("graph object properties must be name/value pairs")
            name, value = item
            normalized.append(
                (_text(name, "graph property name"), _scalar(value, "graph property"))
            )
        properties = tuple(sorted(normalized, key=lambda item: item[0]))
        names = [name for name, _ in properties]
        if len(names) != len(set(names)):
            raise ValueError("graph object property names must be unique")
        object.__setattr__(self, "properties", properties)

    def property(self, name: str) -> GraphScalar:
        for key, value in self.properties:
            if key == name:
                return value
        raise KeyError(name)


@dataclass(frozen=True, order=True, slots=True)
class GraphLink:
    link_type: str
    source: KnowledgeObjectRef
    target: KnowledgeObjectRef

    def __post_init__(self) -> None:
        _text(self.link_type, "graph link type")
        if self.source == self.target:
            raise ValueError("graph link source and target must differ")


@dataclass(frozen=True, slots=True)
class GraphSnapshot:
    ontology_id: OntologyId
    ontology_version: str
    objects: tuple[GraphObject, ...]
    links: tuple[GraphLink, ...] = ()

    def __post_init__(self) -> None:
        _text(self.ontology_version, "graph ontology version")
        objects = tuple(sorted(self.objects, key=lambda item: item.ref))
        refs = [item.ref for item in objects]
        if len(refs) != len(set(refs)):
            raise ValueError("graph snapshot object refs must be unique")
        known = set(refs)
        links = tuple(sorted(self.links))
        if len(links) != len(set(links)):
            raise ValueError("graph snapshot links must be unique")
        if any(link.source not in known or link.target not in known for link in links):
            raise ValueError("graph snapshot links must reference known objects")
        object.__setattr__(self, "objects", objects)
        object.__setattr__(self, "links", links)


@dataclass(frozen=True, slots=True)
class GraphFilter:
    property_name: str
    operator: FilterOperator
    value: GraphScalar

    def __post_init__(self) -> None:
        _text(self.property_name, "graph filter property")
        if self.operator not in {"eq", "ne", "gt", "gte", "lt", "lte"}:
            raise ValueError("unsupported graph filter operator")
        object.__setattr__(self, "value", _scalar(self.value, "graph filter value"))


@dataclass(frozen=True, slots=True)
class GraphTraverse:
    link_type: str
    direction: TraverseDirection = "out"
    depth: int = 1

    def __post_init__(self) -> None:
        _text(self.link_type, "graph traverse link_type")
        if self.direction not in {"out", "in"}:
            raise ValueError("graph traverse direction must be out or in")
        if not isinstance(self.depth, int) or isinstance(self.depth, bool):
            raise ValueError("graph traverse depth must be an integer")
        if self.depth < 1 or self.depth > 8:
            raise ValueError("graph traverse depth must be between 1 and 8")


@dataclass(frozen=True, slots=True)
class GraphQueryIR:
    object_type: str
    filters: tuple[GraphFilter, ...] = ()
    traverse: GraphTraverse | None = None
    return_fields: tuple[str, ...] = ()
    limit: int = 1000
    max_examined_nodes: int = 100_000
    max_examined_edges: int = 1_000_000
    timeout_ms: int = 5_000

    def __post_init__(self) -> None:
        _text(self.object_type, "graph query object_type")
        filters = tuple(self.filters)
        if any(not isinstance(filter_, GraphFilter) for filter_ in filters):
            raise TypeError("graph query filters must be GraphFilter values")
        if self.traverse is not None and not isinstance(self.traverse, GraphTraverse):
            raise TypeError("graph query traverse must be a GraphTraverse value")
        if isinstance(self.return_fields, str):
            raise TypeError("graph query return_fields must be a sequence")
        fields = tuple(_text(field, "graph return field") for field in self.return_fields)
        if len(fields) != len(set(fields)):
            raise ValueError("graph query return fields must be unique")
        object.__setattr__(self, "filters", filters)
        object.__setattr__(self, "return_fields", fields)
        if not isinstance(self.limit, int) or isinstance(self.limit, bool):
            raise ValueError("graph query limit must be an integer")
        if self.limit < 1 or self.limit > 100_000:
            raise ValueError("graph query limit must be between 1 and 100000")
        if not isinstance(self.max_examined_nodes, int) or isinstance(
            self.max_examined_nodes, bool
        ):
            raise ValueError("graph max_examined_nodes must be an integer")
        if self.max_examined_nodes < 1 or self.max_examined_nodes > 1_000_000:
            raise ValueError("graph max_examined_nodes must be between 1 and 1000000")
        if not isinstance(self.max_examined_edges, int) or isinstance(
            self.max_examined_edges, bool
        ):
            raise ValueError("graph max_examined_edges must be an integer")
        if self.max_examined_edges < 1 or self.max_examined_edges > 1_000_000:
            raise ValueError("graph max_examined_edges must be between 1 and 1000000")
        if not isinstance(self.timeout_ms, int) or isinstance(self.timeout_ms, bool):
            raise ValueError("graph query timeout_ms must be an integer")
        if self.timeout_ms < 1 or self.timeout_ms > 60_000:
            raise ValueError("graph query timeout_ms must be between 1 and 60000")


@dataclass(frozen=True, slots=True)
class GraphQueryResult:
    rows: tuple[tuple[tuple[str, GraphScalar], ...], ...]

    def __post_init__(self) -> None:
        canonical: list[tuple[tuple[str, GraphScalar], ...]] = []
        for row in self.rows:
            normalized: list[tuple[str, GraphScalar]] = []
            for item in row:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    raise ValueError("graph result row fields must be name/value pairs")
                normalized.append(
                    (_text(item[0], "graph result field"), _scalar(item[1], "graph result value"))
                )
            pairs = tuple(sorted(normalized, key=lambda item: item[0]))
            names = [name for name, _ in pairs]
            if len(names) != len(set(names)):
                raise ValueError("graph result row fields must be unique")
            canonical.append(pairs)
        object.__setattr__(self, "rows", tuple(canonical))


__all__ = (
    "FilterOperator",
    "GraphFilter",
    "GraphLink",
    "GraphObject",
    "GraphQueryIR",
    "GraphQueryResult",
    "GraphScalar",
    "GraphSnapshot",
    "GraphTraverse",
    "TraverseDirection",
)
