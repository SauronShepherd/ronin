"""Named vendor discovery profiles backed by the canonical inventory kernel."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from studio_core.canonical_json import decode as decode_canonical_json
from studio_core.canonical_json import encode as encode_canonical_json
from studio_core.portability import MigrationReport

from .foundry import MAX_FOUNDRY_DOCUMENT_BYTES
from .inventory import inventory_json_document


def _discover(
    document: str | bytes,
    *,
    platform: str,
    source_version: str,
    importer_version: str,
) -> MigrationReport:
    return inventory_json_document(
        document,
        source_platform=platform,
        source_version=source_version,
        importer_version=importer_version,
    )


def _normalize(
    document: str | bytes,
    collections: tuple[str, ...],
    *,
    identity_fields: tuple[str, ...] = ("id", "name"),
    max_bytes: int | None = None,
) -> str:
    """Normalize common vendor export collection shapes without dropping objects."""
    if max_bytes is not None:
        try:
            size = len(document.encode("utf-8")) if isinstance(document, str) else len(document)
        except (AttributeError, TypeError, UnicodeEncodeError) as exc:
            raise ValueError("vendor export must be UTF-8 JSON text or bytes") from exc
        if size > max_bytes:
            raise ValueError(f"vendor export exceeds {max_bytes} bytes")
    try:
        payload = decode_canonical_json(document)
    except (TypeError, UnicodeDecodeError, ValueError) as exc:
        raise ValueError("vendor export is not valid canonical JSON") from exc
    if not isinstance(payload, Mapping):
        raise ValueError("vendor export root must be an object")
    nested = payload.get("resources")
    if isinstance(nested, Mapping):
        payload = {**payload, **nested}
    if isinstance(payload.get("objects"), Sequence) and not isinstance(
        payload["objects"], (str, bytes)
    ):
        return encode_canonical_json(payload).decode("utf-8")
    objects: list[dict[str, object]] = []
    for collection in collections:
        values = payload.get(collection, ())
        if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
            continue
        for ordinal, value in enumerate(values):
            if not isinstance(value, Mapping):
                raise ValueError(f"vendor collection {collection} contains a non-object")
            identity = next(
                (
                    value.get(candidate)
                    for candidate in identity_fields
                    if isinstance(value.get(candidate), str) and value.get(candidate).strip()
                ),
                None,
            )
            if not isinstance(identity, str) or not identity.strip():
                raise ValueError(
                    f"vendor collection {collection} object {ordinal} has no explicit identity"
                )
            normalized = dict(value)
            normalized["type"] = collection[:-1] if collection.endswith("s") else collection
            normalized["id"] = identity
            objects.append(normalized)
    if not objects:
        identity = payload.get("id", payload.get("job_id", payload.get("project_id")))
        if isinstance(identity, str) and identity.strip():
            objects.append({"type": "export", "id": identity})
    return encode_canonical_json({"objects": objects}).decode("utf-8")


def discover_databricks(
    document: str | bytes, *, source_version: str = "unknown"
) -> MigrationReport:
    return _discover(
        _normalize(
            document, ("jobs", "pipelines", "clusters", "notebooks", "models", "dashboards")
        ),
        platform="databricks",
        source_version=source_version,
        importer_version="ronin-databricks-0.1",
    )


def discover_fabric(document: str | bytes, *, source_version: str = "unknown") -> MigrationReport:
    return _discover(
        _normalize(
            document, ("items", "notebooks", "pipelines", "lakehouses", "warehouses", "reports")
        ),
        platform="microsoft-fabric",
        source_version=source_version,
        importer_version="ronin-fabric-0.1",
    )


def discover_dataiku(document: str | bytes, *, source_version: str = "unknown") -> MigrationReport:
    return _discover(
        _normalize(
            document, ("datasets", "recipes", "scenarios", "notebooks", "models", "connections")
        ),
        platform="dataiku-dss",
        source_version=source_version,
        importer_version="ronin-dataiku-0.1",
    )


def discover_foundry(document: str | bytes, *, source_version: str = "unknown") -> MigrationReport:
    return _discover(
        _normalize(
            document,
            ("datasets", "objectTypes", "linkTypes", "actions", "pipelines", "functions"),
            identity_fields=("id", "rid", "name"),
            max_bytes=MAX_FOUNDRY_DOCUMENT_BYTES,
        ),
        platform="palantir-foundry-aip",
        source_version=source_version,
        importer_version="ronin-foundry-0.1",
    )


__all__ = ("discover_databricks", "discover_fabric", "discover_dataiku", "discover_foundry")
