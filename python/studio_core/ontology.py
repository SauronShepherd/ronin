"""Provider-neutral ontology and virtual knowledge-graph contracts for Public v1."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal, TypeAlias, cast

from .canonical_json import decode as decode_canonical_json
from .canonical_json import encode as encode_canonical_json
from .catalog import AssetRef
from .grants import Requirement

LinkCardinality: TypeAlias = Literal["one-to-one", "one-to-many", "many-to-one", "many-to-many"]
OntologyDataType: TypeAlias = Literal["boolean", "integer", "number", "string"]
OntologyScalar: TypeAlias = None | bool | int | float | str

_ONTOLOGY_DATA_TYPES = frozenset({"boolean", "integer", "number", "string"})
_MAX_EXACT_INTEGER = (2**53) - 1


def _require_text(value: object, name: str) -> str:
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


@dataclass(frozen=True, order=True, slots=True)
class OntologyId:
    value: str

    def __post_init__(self) -> None:
        _require_text(self.value, "ontology id")

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True, order=True, slots=True)
class PropertyDefinition:
    name: str
    data_type: OntologyDataType
    source_field: str
    required: bool = False

    def __post_init__(self) -> None:
        _require_text(self.name, "ontology property name")
        if not isinstance(self.data_type, str):
            raise ValueError("ontology property data_type must be a string")
        _require_text(self.data_type, "ontology property data_type")
        if self.data_type not in _ONTOLOGY_DATA_TYPES:
            raise ValueError("unsupported ontology property data_type")
        _require_text(self.source_field, "ontology property source_field")
        if not isinstance(self.required, bool):
            raise ValueError("ontology property required must be boolean")

    def to_payload(self) -> dict[str, object]:
        return {
            "name": self.name,
            "data_type": self.data_type,
            "source_field": self.source_field,
            "required": self.required,
        }

    @classmethod
    def from_payload(cls, payload: object) -> PropertyDefinition:
        if not isinstance(payload, Mapping) or set(payload) != {
            "name",
            "data_type",
            "source_field",
            "required",
        }:
            raise ValueError("ontology property has invalid shape")
        name = payload["name"]
        data_type = payload["data_type"]
        source_field = payload["source_field"]
        required = payload["required"]
        if not all(isinstance(value, str) for value in (name, data_type, source_field)):
            raise ValueError("ontology property string fields are invalid")
        if not isinstance(required, bool):
            raise ValueError("ontology property required must be boolean")
        return cls(
            cast(str, name),
            cast(OntologyDataType, data_type),
            cast(str, source_field),
            required,
        )


@dataclass(frozen=True, slots=True)
class ObjectType:
    name: str
    backing_asset: AssetRef
    key_fields: tuple[str, ...]
    properties: tuple[PropertyDefinition, ...]

    def __post_init__(self) -> None:
        _require_text(self.name, "object type name")
        keys = tuple(_require_text(value, "object key field") for value in self.key_fields)
        if not keys or len(keys) != len(set(keys)):
            raise ValueError("object type requires unique key_fields")
        properties = tuple(sorted(self.properties, key=lambda item: item.name))
        names = [item.name for item in properties]
        source_fields = [item.source_field for item in properties]
        if len(names) != len(set(names)):
            raise ValueError("object property names must be unique")
        source_types: dict[str, OntologyDataType] = {}
        for item in properties:
            existing_type = source_types.setdefault(item.source_field, item.data_type)
            if existing_type != item.data_type:
                raise ValueError("object properties sharing a source field must use one data_type")
        missing = set(keys) - set(source_fields)
        if missing:
            raise ValueError("object key_fields must be represented by properties")
        object.__setattr__(self, "key_fields", keys)
        object.__setattr__(self, "properties", properties)

    def to_payload(self) -> dict[str, object]:
        return {
            "name": self.name,
            "backing_asset": self.backing_asset.to_payload(),
            "key_fields": list(self.key_fields),
            "properties": [item.to_payload() for item in self.properties],
        }

    @classmethod
    def from_payload(cls, payload: object) -> ObjectType:
        if not isinstance(payload, Mapping) or set(payload) != {
            "name",
            "backing_asset",
            "key_fields",
            "properties",
        }:
            raise ValueError("object type has invalid shape")
        name = payload["name"]
        keys = payload["key_fields"]
        properties = payload["properties"]
        if not isinstance(name, str):
            raise ValueError("object type name must be string")
        if not isinstance(keys, list) or not all(isinstance(value, str) for value in keys):
            raise ValueError("object key_fields must be string array")
        if not isinstance(properties, list):
            raise ValueError("object properties must be array")
        return cls(
            name,
            AssetRef.from_payload(payload["backing_asset"]),
            tuple(keys),
            tuple(PropertyDefinition.from_payload(item) for item in properties),
        )


@dataclass(frozen=True, slots=True)
class LinkType:
    """Directed link over ontology property names, source objects to target objects."""

    name: str
    source_type: str
    target_type: str
    cardinality: LinkCardinality
    source_fields: tuple[str, ...]
    target_fields: tuple[str, ...]
    backing_asset: AssetRef | None = None

    def __post_init__(self) -> None:
        _require_text(self.name, "link type name")
        _require_text(self.source_type, "link source type")
        _require_text(self.target_type, "link target type")
        if self.cardinality not in {"one-to-one", "one-to-many", "many-to-one", "many-to-many"}:
            raise ValueError("unsupported link cardinality")
        source = tuple(_require_text(value, "link source field") for value in self.source_fields)
        target = tuple(_require_text(value, "link target field") for value in self.target_fields)
        if not source or len(source) != len(target):
            raise ValueError("link source_fields and target_fields must be non-empty and aligned")
        object.__setattr__(self, "source_fields", source)
        object.__setattr__(self, "target_fields", target)

    def to_payload(self) -> dict[str, object]:
        return {
            "name": self.name,
            "source_type": self.source_type,
            "target_type": self.target_type,
            "cardinality": self.cardinality,
            "source_fields": list(self.source_fields),
            "target_fields": list(self.target_fields),
            "backing_asset": None
            if self.backing_asset is None
            else self.backing_asset.to_payload(),
        }

    @classmethod
    def from_payload(cls, payload: object) -> LinkType:
        if not isinstance(payload, Mapping) or set(payload) != {
            "name",
            "source_type",
            "target_type",
            "cardinality",
            "source_fields",
            "target_fields",
            "backing_asset",
        }:
            raise ValueError("link type has invalid shape")
        name = payload["name"]
        source_type = payload["source_type"]
        target_type = payload["target_type"]
        cardinality = payload["cardinality"]
        source_fields = payload["source_fields"]
        target_fields = payload["target_fields"]
        backing_asset = payload["backing_asset"]
        if not all(
            isinstance(value, str) for value in (name, source_type, target_type, cardinality)
        ):
            raise ValueError("link type identity fields must be strings")
        if cardinality not in {"one-to-one", "one-to-many", "many-to-one", "many-to-many"}:
            raise ValueError("unsupported link cardinality")
        if not isinstance(source_fields, list) or not all(
            isinstance(value, str) for value in source_fields
        ):
            raise ValueError("link source_fields must be string array")
        if not isinstance(target_fields, list) or not all(
            isinstance(value, str) for value in target_fields
        ):
            raise ValueError("link target_fields must be string array")
        return cls(
            cast(str, name),
            cast(str, source_type),
            cast(str, target_type),
            cast(LinkCardinality, cardinality),
            tuple(source_fields),
            tuple(target_fields),
            None if backing_asset is None else AssetRef.from_payload(backing_asset),
        )


@dataclass(frozen=True, slots=True)
class ActionType:
    name: str
    target_type: str
    input_fields: tuple[str, ...] = ()
    requirements: tuple[Requirement, ...] = ()
    write_asset: AssetRef | None = None
    idempotent: bool = False

    def __post_init__(self) -> None:
        _require_text(self.name, "ontology action name")
        _require_text(self.target_type, "ontology action target type")
        if not isinstance(self.idempotent, bool):
            raise ValueError("ontology action idempotent must be boolean")
        fields = tuple(
            sorted(
                _require_text(value, "ontology action input field") for value in self.input_fields
            )
        )
        if len(fields) != len(set(fields)):
            raise ValueError("ontology action input fields must be unique")
        requirements = tuple(sorted(self.requirements, key=lambda item: item.canonical_key))
        if len(requirements) != len({item.canonical_key for item in requirements}):
            raise ValueError("ontology action requirements must be unique")
        object.__setattr__(self, "input_fields", fields)
        object.__setattr__(self, "requirements", requirements)

    def to_payload(self) -> dict[str, object]:
        return {
            "name": self.name,
            "target_type": self.target_type,
            "input_fields": list(self.input_fields),
            "requirements": [item.to_payload() for item in self.requirements],
            "write_asset": None if self.write_asset is None else self.write_asset.to_payload(),
            "idempotent": self.idempotent,
        }

    @classmethod
    def from_payload(cls, payload: object) -> ActionType:
        if not isinstance(payload, Mapping) or set(payload) != {
            "name",
            "target_type",
            "input_fields",
            "requirements",
            "write_asset",
            "idempotent",
        }:
            raise ValueError("ontology action has invalid shape")
        name = payload["name"]
        target_type = payload["target_type"]
        input_fields = payload["input_fields"]
        requirements = payload["requirements"]
        write_asset = payload["write_asset"]
        idempotent = payload["idempotent"]
        if not isinstance(name, str) or not isinstance(target_type, str):
            raise ValueError("ontology action name/target_type must be strings")
        if not isinstance(input_fields, list) or not all(
            isinstance(value, str) for value in input_fields
        ):
            raise ValueError("ontology action input_fields must be string array")
        if not isinstance(requirements, list):
            raise ValueError("ontology action requirements must be array")
        if not isinstance(idempotent, bool):
            raise ValueError("ontology action idempotent must be boolean")
        return cls(
            name,
            target_type,
            tuple(input_fields),
            tuple(Requirement.from_payload(item) for item in requirements),
            None if write_asset is None else AssetRef.from_payload(write_asset),
            idempotent,
        )


@dataclass(frozen=True, slots=True)
class OntologyDefinition:
    id: OntologyId
    version: str
    name: str
    object_types: tuple[ObjectType, ...]
    link_types: tuple[LinkType, ...] = ()
    actions: tuple[ActionType, ...] = ()

    def __post_init__(self) -> None:
        _require_text(self.version, "ontology version")
        _require_text(self.name, "ontology name")
        objects = tuple(sorted(self.object_types, key=lambda item: item.name))
        if not objects:
            raise ValueError("ontology requires at least one object type")
        object_names = [item.name for item in objects]
        if len(object_names) != len(set(object_names)):
            raise ValueError("ontology object type names must be unique")
        known = set(object_names)
        links = tuple(sorted(self.link_types, key=lambda item: item.name))
        if len(links) != len({item.name for item in links}):
            raise ValueError("ontology link type names must be unique")
        if any(link.source_type not in known or link.target_type not in known for link in links):
            raise ValueError("ontology link references unknown object type")
        object_by_name = {item.name: item for item in objects}
        for link in links:
            source_properties = {
                item.name: item for item in object_by_name[link.source_type].properties
            }
            target_properties = {
                item.name: item for item in object_by_name[link.target_type].properties
            }
            for source_field, target_field in zip(
                link.source_fields, link.target_fields, strict=True
            ):
                if source_field not in source_properties or target_field not in target_properties:
                    raise ValueError(f"ontology link {link.name} references unknown property")
                if (
                    source_properties[source_field].data_type
                    != target_properties[target_field].data_type
                ):
                    raise ValueError(f"ontology link {link.name} joins incompatible property types")
        actions = tuple(sorted(self.actions, key=lambda item: item.name))
        if len(actions) != len({item.name for item in actions}):
            raise ValueError("ontology action names must be unique")
        if any(action.target_type not in known for action in actions):
            raise ValueError("ontology action references unknown object type")
        object.__setattr__(self, "object_types", objects)
        object.__setattr__(self, "link_types", links)
        object.__setattr__(self, "actions", actions)

    def asset_refs(self) -> tuple[AssetRef, ...]:
        refs = {item.backing_asset for item in self.object_types}
        refs.update(
            link.backing_asset for link in self.link_types if link.backing_asset is not None
        )
        refs.update(action.write_asset for action in self.actions if action.write_asset is not None)
        return tuple(sorted(refs))

    def to_payload(self) -> dict[str, object]:
        return {
            "id": self.id.value,
            "version": self.version,
            "name": self.name,
            "object_types": [item.to_payload() for item in self.object_types],
            "link_types": [item.to_payload() for item in self.link_types],
            "actions": [item.to_payload() for item in self.actions],
        }

    def to_json(self) -> str:
        return encode_canonical_json(self.to_payload()).decode("utf-8")

    @classmethod
    def from_payload(cls, payload: object) -> OntologyDefinition:
        if not isinstance(payload, Mapping) or set(payload) != {
            "id",
            "version",
            "name",
            "object_types",
            "link_types",
            "actions",
        }:
            raise ValueError("ontology definition has invalid shape")
        identifier = payload["id"]
        version = payload["version"]
        name = payload["name"]
        objects = payload["object_types"]
        links = payload["link_types"]
        actions = payload["actions"]
        if not all(isinstance(value, str) for value in (identifier, version, name)):
            raise ValueError("ontology identity fields must be strings")
        if (
            not isinstance(objects, list)
            or not isinstance(links, list)
            or not isinstance(actions, list)
        ):
            raise ValueError("ontology collections must be arrays")
        return cls(
            OntologyId(cast(str, identifier)),
            cast(str, version),
            cast(str, name),
            tuple(ObjectType.from_payload(item) for item in objects),
            tuple(LinkType.from_payload(item) for item in links),
            tuple(ActionType.from_payload(item) for item in actions),
        )

    @classmethod
    def from_json(cls, payload: str) -> OntologyDefinition:
        return cls.from_payload(decode_canonical_json(payload))


@dataclass(frozen=True, order=True, slots=True)
class KnowledgeObjectRef:
    object_type: str
    key: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        _require_text(self.object_type, "knowledge object type")
        if not isinstance(self.key, (tuple, list)):
            raise ValueError("knowledge object key must contain name/value pairs")
        pairs: list[tuple[str, str]] = []
        for item in self.key:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise ValueError("knowledge object key must contain name/value pairs")
            key_name, key_value = item
            pairs.append(
                (
                    _require_text(key_name, "object key name"),
                    _require_text(key_value, "object key value"),
                )
            )
        key = tuple(sorted(pairs))
        if not key or len(key) != len({k for k, _ in key}):
            raise ValueError("knowledge object key must be non-empty and unique")
        object.__setattr__(self, "key", key)


def _canonicalize_property_value(
    property_definition: PropertyDefinition, value: object, *, field: str | None = None
) -> OntologyScalar:
    """Validate and normalize a source value against its declared ontology type."""

    if value is None:
        return None
    field_name = property_definition.source_field if field is None else field
    data_type = property_definition.data_type
    if data_type == "string":
        if not isinstance(value, str):
            raise ValueError(f"field {field_name!r} must be a string")
        return value
    if data_type == "boolean":
        if not isinstance(value, bool):
            raise ValueError(f"field {field_name!r} must be a boolean")
        return value
    if data_type == "integer":
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"field {field_name!r} must be an integer")
        if abs(value) > _MAX_EXACT_INTEGER:
            raise ValueError(f"field {field_name!r} integer exceeds the exact JSON range")
        return value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"field {field_name!r} must be a number")
    if isinstance(value, int) and abs(value) > _MAX_EXACT_INTEGER:
        raise ValueError(f"field {field_name!r} integer exceeds the exact JSON range")
    normalized = float(value)
    if normalized != normalized or normalized in (float("inf"), float("-inf")):
        raise ValueError(f"field {field_name!r} must be a finite number")
    return 0.0 if normalized == 0.0 else normalized


def _typed_value_key(value: object) -> tuple[str, OntologyScalar]:
    """Return an equality key that does not conflate booleans with integers."""

    if value is None:
        return ("null", None)
    if isinstance(value, bool):
        return ("boolean", value)
    if isinstance(value, int):
        if abs(value) > _MAX_EXACT_INTEGER:
            raise ValueError("ontology integer values must fit the exact JSON range")
        return ("integer", value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("ontology number values must be finite")
        return ("number", value)
    if isinstance(value, str):
        return ("string", value)
    raise TypeError("ontology values must be supported scalars")


@dataclass(frozen=True, slots=True)
class KnowledgeObject:
    """Materialized ontology object with a stable key and governed properties."""

    ref: KnowledgeObjectRef
    properties: tuple[tuple[str, object], ...]

    def __post_init__(self) -> None:
        if not isinstance(self.properties, (tuple, list)):
            raise ValueError("knowledge object properties must contain name/value pairs")
        properties: list[tuple[str, OntologyScalar]] = []
        for item in self.properties:
            if not isinstance(item, (tuple, list)) or len(item) != 2:
                raise ValueError("knowledge object properties must contain name/value pairs")
            name, value = item
            _require_text(name, "knowledge object property name")
            try:
                _typed_value_key(value)
            except (TypeError, ValueError) as error:
                raise ValueError(
                    "knowledge object property values must be finite scalars"
                ) from error
            if isinstance(value, float) and value == 0.0:
                value = 0.0
            properties.append((name, cast(OntologyScalar, value)))
        names = [name for name, _ in properties]
        if len(names) != len(set(names)):
            raise ValueError("knowledge object property names must be unique")
        object.__setattr__(self, "properties", tuple(sorted(properties, key=lambda item: item[0])))


@dataclass(frozen=True, slots=True)
class KnowledgeGraph:
    """Bounded query view over materialized objects and resolved link pairs."""

    objects: tuple[KnowledgeObject, ...]
    links: tuple[tuple[KnowledgeObjectRef, KnowledgeObjectRef], ...] = ()

    def objects_of_type(
        self, object_type: str, *, limit: int = 100_000
    ) -> tuple[KnowledgeObject, ...]:
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or limit < 1
            or limit > 1_000_000
        ):
            raise ValueError("knowledge graph query limit must be between 1 and 1000000")
        return tuple(item for item in self.objects if item.ref.object_type == object_type)[:limit]

    def neighbors(
        self, ref: KnowledgeObjectRef, *, limit: int = 100_000
    ) -> tuple[KnowledgeObjectRef, ...]:
        if (
            not isinstance(limit, int)
            or isinstance(limit, bool)
            or limit < 1
            or limit > 1_000_000
        ):
            raise ValueError("knowledge graph query limit must be between 1 and 1000000")
        neighbors = [
            target if source == ref else source
            for source, target in self.links
            if source == ref or target == ref
        ]
        return tuple(sorted(neighbors))[:limit]


@dataclass(frozen=True, slots=True)
class ActionExecution:
    """Result of one authorized ontology action dispatch."""

    action: str
    target: KnowledgeObjectRef
    idempotency_key: str | None
    output: Mapping[str, object]


def execute_ontology_action(
    action: ActionType,
    target: KnowledgeObjectRef,
    inputs: Mapping[str, object],
    *,
    authorize: Callable[[Requirement], bool],
    write: Callable[[ActionType, KnowledgeObjectRef, Mapping[str, object]], Mapping[str, object]],
    idempotency_key: str | None = None,
    load_idempotent: Callable[[str], ActionExecution | None] | None = None,
    record_idempotent: Callable[[ActionExecution], None] | None = None,
) -> ActionExecution:
    """Authorize and dispatch one action without granting implicit write access."""

    if target.object_type != action.target_type:
        raise ValueError("ontology action target type does not match action definition")
    if not isinstance(inputs, Mapping) or not all(isinstance(key, str) for key in inputs):
        raise ValueError("ontology action inputs must be an object with string keys")
    if set(inputs) != set(action.input_fields):
        raise ValueError("ontology action inputs must exactly match declared input_fields")
    if idempotency_key is not None and not isinstance(idempotency_key, str):
        raise ValueError("idempotency_key must be a string or null")
    if action.idempotent and (idempotency_key is None or not idempotency_key.strip()):
        raise ValueError("idempotent ontology actions require an idempotency_key")
    if idempotency_key is not None and load_idempotent is not None:
        replay = load_idempotent(idempotency_key)
        if replay is not None:
            if replay.action != action.name or replay.target != target:
                raise ValueError("idempotency key is bound to a different ontology action")
            return replay
    for requirement in action.requirements:
        if not authorize(requirement):
            raise PermissionError("ontology action authorization requirement was denied")
    output = write(action, target, inputs)
    if not isinstance(output, Mapping):
        raise ValueError("ontology action write executor must return an object mapping")
    execution = ActionExecution(action.name, target, idempotency_key, dict(output))
    if idempotency_key is not None and record_idempotent is not None:
        record_idempotent(execution)
    return execution


def materialize_object_type(
    object_type: ObjectType,
    rows: Sequence[Mapping[str, object]],
    *,
    max_objects: int = 100_000,
) -> tuple[KnowledgeObject, ...]:
    """Materialize bounded object instances from rows of an object's backing asset."""

    if (
        not isinstance(max_objects, int)
        or isinstance(max_objects, bool)
        or max_objects < 1
        or max_objects > 1_000_000
    ):
        raise ValueError("ontology max_objects must be between 1 and 1000000")
    result: list[KnowledgeObject] = []
    seen: set[KnowledgeObjectRef] = set()
    fields = tuple(object_type.properties)
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping) or not all(isinstance(key, str) for key in row):
            raise ValueError(f"ontology row {index} must be an object with string keys")
        if index >= max_objects:
            raise ValueError("ontology object materialization exceeds configured limit")
        missing = [
            item.source_field for item in fields if item.required and item.source_field not in row
        ]
        if missing:
            raise ValueError(f"ontology row {index} is missing required fields: {missing}")
        key_fields = set(object_type.key_fields)
        null_required = [
            item.source_field
            for item in fields
            if item.required
            and item.source_field not in key_fields
            and row.get(item.source_field) is None
        ]
        if null_required:
            raise ValueError(f"ontology row {index} has null required fields: {null_required}")
        normalized_values: dict[str, OntologyScalar] = {}
        for item in fields:
            if item.source_field in row:
                try:
                    normalized_values[item.name] = _canonicalize_property_value(
                        item, row[item.source_field]
                    )
                except ValueError as error:
                    raise ValueError(f"ontology row {index}: {error}") from error
            else:
                normalized_values[item.name] = None
        key_values = []
        for key in object_type.key_fields:
            if key not in row or row[key] is None:
                raise ValueError(f"ontology row {index} has missing/null key field: {key}")
            key_property = next(item for item in fields if item.source_field == key)
            key_values.append((key, str(_canonicalize_property_value(key_property, row[key]))))
        ref = KnowledgeObjectRef(object_type.name, tuple(key_values))
        if ref in seen:
            raise ValueError(f"ontology object key is duplicated: {ref}")
        seen.add(ref)
        result.append(
            KnowledgeObject(
                ref,
                tuple((item.name, normalized_values[item.name]) for item in fields),
            )
        )
    return tuple(result)


def resolve_link_type(
    link: LinkType,
    source_objects: Sequence[KnowledgeObject],
    target_objects: Sequence[KnowledgeObject],
    *,
    max_links: int = 1_000_000,
) -> tuple[tuple[KnowledgeObjectRef, KnowledgeObjectRef], ...]:
    """Resolve a declared link over materialized objects with bounded cardinality checks."""

    if (
        not isinstance(max_links, int)
        or isinstance(max_links, bool)
        or max_links < 1
        or max_links > 10_000_000
    ):
        raise ValueError("ontology max_links must be between 1 and 10000000")
    if any(item.ref.object_type != link.source_type for item in source_objects):
        raise ValueError("link source objects do not match link source_type")
    if any(item.ref.object_type != link.target_type for item in target_objects):
        raise ValueError("link target objects do not match link target_type")
    source_maps = [dict(item.properties) for item in source_objects]
    target_maps = [dict(item.properties) for item in target_objects]
    links: list[tuple[KnowledgeObjectRef, KnowledgeObjectRef]] = []
    for source, source_values in zip(source_objects, source_maps, strict=True):
        for target, target_values in zip(target_objects, target_maps, strict=True):
            join_values = tuple(
                (source_values.get(left), target_values.get(right))
                for left, right in zip(link.source_fields, link.target_fields, strict=True)
            )
            if (
                all(
                    left is not None
                    and right is not None
                    and _typed_value_key(left) == _typed_value_key(right)
                    for left, right in join_values
                )
                and source.ref != target.ref
            ):
                if len(links) >= max_links:
                    raise ValueError("ontology link resolution exceeds configured limit")
                links.append((source.ref, target.ref))
    source_counts = {ref: sum(pair[0] == ref for pair in links) for ref, _ in links}
    target_counts = {ref: sum(pair[1] == ref for pair in links) for _, ref in links}
    if link.cardinality in {"one-to-one", "many-to-one"} and any(
        count > 1 for count in source_counts.values()
    ):
        raise ValueError("resolved links violate source-side cardinality")
    if link.cardinality in {"one-to-one", "one-to-many"} and any(
        count > 1 for count in target_counts.values()
    ):
        raise ValueError("resolved links violate target-side cardinality")
    return tuple(sorted(links, key=lambda pair: (pair[0], pair[1])))


__all__ = (
    "ActionType",
    "KnowledgeObject",
    "KnowledgeGraph",
    "KnowledgeObjectRef",
    "LinkCardinality",
    "OntologyDataType",
    "LinkType",
    "ObjectType",
    "OntologyDefinition",
    "OntologyId",
    "PropertyDefinition",
    "materialize_object_type",
    "ActionExecution",
    "execute_ontology_action",
    "resolve_link_type",
)
