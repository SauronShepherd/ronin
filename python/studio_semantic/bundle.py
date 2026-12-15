"""Deterministic, definition-only Bundle portability for semantic assets."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from studio_core.bundle_inventory import (
    BUNDLE_INVENTORY_PATH,
    BundleInventory,
    BundleInventoryObject,
)
from studio_core.canonical_json import encode as encode_canonical_json
from studio_core.portability import RoninBundleManifest
from studio_storage.bundle import BundleFile, write_bundle
from studio_storage.bundle_payload import BundlePayloadReader

from .contracts import DashboardDefinition, SemanticModel

INVENTORY_MEDIA_TYPE = "application/vnd.ronin.bundle-inventory+json"
MODEL_MEDIA_TYPE = "application/vnd.ronin.semantic-model+json"
DASHBOARD_MEDIA_TYPE = "application/vnd.ronin.semantic-dashboard+json"
MAX_SEMANTIC_BUNDLE_BYTES = 700 * 1024


class SemanticBundleTooLarge(ValueError):
    """Raised when a semantic archive exceeds the public import/export limit."""


class SemanticBundleStore(Protocol):
    def list_models(self, project_id: str) -> tuple[SemanticModel, ...]: ...
    def list_dashboards(self, project_id: str) -> tuple[DashboardDefinition, ...]: ...
    def put_model(self, project_id: str, model: SemanticModel) -> SemanticModel: ...
    def put_dashboard(
        self, project_id: str, dashboard: DashboardDefinition
    ) -> DashboardDefinition: ...


class SemanticBundleImportStore(SemanticBundleStore, Protocol):
    def commit_bundle_import(
        self,
        project_id: str,
        models: tuple[SemanticModel, ...],
        dashboards: tuple[DashboardDefinition, ...],
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class SemanticBundleImportPlan:
    inventory: BundleInventory
    models: tuple[SemanticModel, ...]
    dashboards: tuple[DashboardDefinition, ...]


def _path(kind: str, identifier: str) -> str:
    digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()
    return f"objects/semantic/{kind}/{digest}.json"


def _validate_semantic_objects(
    models: tuple[SemanticModel, ...], dashboards: tuple[DashboardDefinition, ...]
) -> None:
    model_ids = [model.id for model in models]
    dashboard_ids = [dashboard.id for dashboard in dashboards]
    if len(model_ids) != len(set(model_ids)):
        raise ValueError("semantic Bundle models must have unique ids")
    if len(dashboard_ids) != len(set(dashboard_ids)):
        raise ValueError("semantic Bundle dashboards must have unique ids")
    model_id_set = set(model_ids)
    for dashboard in dashboards:
        referenced = {tile.query.model_id for tile in dashboard.tiles}
        missing = sorted(referenced - model_id_set)
        if missing:
            raise ValueError(
                f"semantic Bundle dashboard {dashboard.id} references models not included: "
                f"{missing}"
            )


def _validate_inventory_identity(
    item: BundleInventoryObject, kind: str, identifier: str
) -> None:
    prefix = f"semantic-{kind}:"
    if (
        item.kind != kind
        or not item.logical_ref.startswith(prefix)
        or item.logical_ref.rsplit("/", 1)[-1] != identifier
        or item.path != _path(kind, item.logical_ref)
    ):
        raise ValueError("semantic Bundle object identity does not match its inventory")


def build_semantic_bundle(
    project_id: str, store: SemanticBundleStore
) -> tuple[BundleInventory, tuple[BundleFile, ...]]:
    models = tuple(sorted(store.list_models(project_id), key=lambda item: item.id))
    dashboards = tuple(sorted(store.list_dashboards(project_id), key=lambda item: item.id))
    _validate_semantic_objects(models, dashboards)
    objects: list[BundleInventoryObject] = []
    files: list[BundleFile] = []
    for kind, values, media_type in (
        ("model", models, MODEL_MEDIA_TYPE),
        ("dashboard", dashboards, DASHBOARD_MEDIA_TYPE),
    ):
        for value in values:
            logical_ref = f"semantic-{kind}:{project_id}/{value.id}"
            path = _path(kind, logical_ref)
            objects.append(BundleInventoryObject(kind, logical_ref, path))
            files.append(BundleFile(path, media_type, value.to_json().encode("utf-8")))
    inventory = BundleInventory(tuple(objects))
    inventory_file = BundleFile(
        BUNDLE_INVENTORY_PATH, INVENTORY_MEDIA_TYPE, encode_canonical_json(inventory.to_payload())
    )
    return inventory, tuple(sorted((inventory_file, *files), key=lambda item: item.path))


def export_semantic_bundle(
    project_id: str, store: SemanticBundleStore, path: Path
) -> RoninBundleManifest:
    manifest = write_bundle(path, build_semantic_bundle(project_id, store)[1])
    if path.stat().st_size > MAX_SEMANTIC_BUNDLE_BYTES:
        path.unlink(missing_ok=True)
        raise SemanticBundleTooLarge("semantic Bundle exceeds the 700 KiB archive limit")
    return manifest


def plan_semantic_bundle_import(path: Path) -> SemanticBundleImportPlan:
    if path.stat().st_size > MAX_SEMANTIC_BUNDLE_BYTES:
        raise ValueError("semantic Bundle exceeds the 700 KiB archive limit")
    with BundlePayloadReader(path) as reader:
        inventory_payload = reader.read_payload(BUNDLE_INVENTORY_PATH)
        if inventory_payload.file.media_type != INVENTORY_MEDIA_TYPE:
            raise ValueError("semantic Bundle inventory has unsupported media type")
        inventory = BundleInventory.from_payload(json.loads(inventory_payload.file.data))
        models: list[SemanticModel] = []
        dashboards: list[DashboardDefinition] = []
        for item in inventory.objects:
            payload = reader.read_payload(item.path)
            if payload.manifest != inventory_payload.manifest:
                raise ValueError("semantic Bundle changed while import plan was constructed")
            if item.kind == "model" and payload.file.media_type == MODEL_MEDIA_TYPE:
                model = SemanticModel.from_json(payload.file.data.decode("utf-8"))
                _validate_inventory_identity(item, "model", model.id)
                models.append(model)
            elif item.kind == "dashboard" and payload.file.media_type == DASHBOARD_MEDIA_TYPE:
                dashboard = DashboardDefinition.from_payload(json.loads(payload.file.data))
                _validate_inventory_identity(item, "dashboard", dashboard.id)
                dashboards.append(dashboard)
            else:
                raise ValueError("unsupported semantic Bundle object")
        model_values = tuple(models)
        dashboard_values = tuple(dashboards)
        _validate_semantic_objects(model_values, dashboard_values)
        return SemanticBundleImportPlan(inventory, model_values, dashboard_values)


def commit_semantic_bundle_import(
    path: Path, project_id: str, store: SemanticBundleImportStore
) -> SemanticBundleImportPlan:
    plan = plan_semantic_bundle_import(path)
    store.commit_bundle_import(project_id, plan.models, plan.dashboards)
    return plan


__all__ = (
    "MAX_SEMANTIC_BUNDLE_BYTES",
    "SemanticBundleTooLarge",
    "SemanticBundleImportPlan",
    "SemanticBundleImportStore",
    "build_semantic_bundle",
    "commit_semantic_bundle_import",
    "export_semantic_bundle",
    "plan_semantic_bundle_import",
)
