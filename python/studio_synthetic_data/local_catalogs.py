"""Offline catalog profiles for Synthetic Data Studio."""

from __future__ import annotations

import re
from dataclasses import dataclass


_IDENTIFIER_SEGMENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*\Z")


@dataclass(frozen=True, slots=True)
class LocalCatalogProfile:
    provider_id: str
    display_name: str
    namespace_levels: tuple[str, ...]
    capabilities: tuple[str, ...]
    mode: str = "local"

    def to_payload(self) -> dict[str, object]:
        return {
            "provider_id": self.provider_id,
            "display_name": self.display_name,
            "mode": self.mode,
            "namespace_levels": list(self.namespace_levels),
            "capabilities": list(self.capabilities),
        }


LOCAL_CATALOG_PROFILES = (
    LocalCatalogProfile(
        "ronin-sqlite",
        "Ronin Local Catalog",
        ("workspace", "namespace", "asset"),
        ("assets", "revisions", "lineage", "search"),
    ),
    LocalCatalogProfile(
        "unity-catalog-local",
        "Unity Catalog (local profile)",
        ("catalog", "schema", "table"),
        ("assets", "revisions", "lineage", "search", "three-level-namespace"),
    ),
    LocalCatalogProfile(
        "polaris-local",
        "Apache Polaris (local profile)",
        ("catalog", "namespace", "table"),
        ("assets", "revisions", "lineage", "search", "namespace-branching"),
    ),
)


def list_local_catalog_profiles() -> tuple[LocalCatalogProfile, ...]:
    return LOCAL_CATALOG_PROFILES


def resolve_local_identifier(provider_id: str, identifier: str) -> dict[str, str]:
    """Resolve a local catalog identifier into its provider namespace."""
    profile = next(
        (item for item in LOCAL_CATALOG_PROFILES if item.provider_id == provider_id), None
    )
    if profile is None:
        raise ValueError(f"unknown local catalog provider: {provider_id}")
    if not isinstance(identifier, str) or not identifier or identifier != identifier.strip():
        raise ValueError("catalog identifier must be non-empty and trimmed")
    parts = tuple(identifier.split("."))
    if len(parts) != len(profile.namespace_levels):
        expected = ".".join(profile.namespace_levels)
        raise ValueError(f"{provider_id} identifiers must follow {expected}")
    if any(not _IDENTIFIER_SEGMENT.fullmatch(part) for part in parts):
        raise ValueError("catalog identifier contains an invalid namespace segment")
    return dict(zip(profile.namespace_levels, parts, strict=True))


def validate_local_namespace(
    provider_id: str, identifier: str, namespace: dict[str, str]
) -> dict[str, str]:
    """Validate a local namespace binding without creating a remote connector."""

    profile = next(
        (item for item in LOCAL_CATALOG_PROFILES if item.provider_id == provider_id), None
    )
    if profile is None:
        raise ValueError(f"unknown local catalog provider: {provider_id}")
    levels = profile.namespace_levels[:-1]
    if not isinstance(namespace, dict) or set(namespace) != set(levels):
        raise ValueError(f"namespace must contain exactly: {', '.join(levels)}")
    if not isinstance(identifier, str) or identifier != identifier.strip():
        raise ValueError("catalog namespace identifier must be trimmed")
    parts = tuple(identifier.split("."))
    if len(parts) != len(levels) or any(
        not _IDENTIFIER_SEGMENT.fullmatch(part) for part in parts
    ):
        raise ValueError("catalog namespace identifier has an invalid shape")
    if tuple(namespace[level] for level in levels) != parts:
        raise ValueError("catalog namespace does not match its identifier")
    return dict(namespace)


__all__ = [
    "LocalCatalogProfile",
    "list_local_catalog_profiles",
    "resolve_local_identifier",
    "validate_local_namespace",
]
