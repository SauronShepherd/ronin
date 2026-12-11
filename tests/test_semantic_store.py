from __future__ import annotations

import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

import pytest
from studio_semantic import (
    DashboardDefinition,
    DashboardTile,
    MetricQuery,
    SemanticMeasure,
    SemanticModel,
    SemanticModelConflict,
    SqliteSemanticStore,
    commit_semantic_bundle_import,
    export_semantic_bundle,
    plan_semantic_bundle_import,
    semantic_project_scope,
)
from studio_semantic.bundle import (
    DASHBOARD_MEDIA_TYPE,
    INVENTORY_MEDIA_TYPE,
    MODEL_MEDIA_TYPE,
)
from studio_core.bundle_inventory import (
    BUNDLE_INVENTORY_PATH,
    BundleInventory,
    BundleInventoryObject,
)
from studio_core.canonical_json import encode as encode_canonical_json
from studio_storage.bundle import BundleFile, write_bundle


def _model(name: str = "Sales") -> SemanticModel:
    return SemanticModel("sales", name, "orders", measures=(SemanticMeasure("orders", "count"),))


def _dashboard(title: str = "Sales") -> DashboardDefinition:
    return DashboardDefinition(
        "sales_dashboard",
        title,
        (DashboardTile("orders", "Orders", "number", MetricQuery("sales", ("orders",))),),
    )


def test_semantic_models_are_durable_and_project_scoped(tmp_path: Path) -> None:
    store = SqliteSemanticStore(tmp_path / "semantic.sqlite")
    model = _model()
    assert store.put_model("project-a", model) == model
    assert store.get_model("project-a", "sales") == model
    assert store.list_models("project-b") == ()
    assert store.list_models("project-a") == (model,)
    with pytest.raises(SemanticModelConflict):
        store.put_model("project-a", _model("Changed"))
    dashboard = _dashboard()
    assert store.put_dashboard("project-a", dashboard) == dashboard
    assert store.get_dashboard("project-a", "sales_dashboard") == dashboard
    assert store.list_dashboards("project-a") == (dashboard,)


def test_semantic_store_rejects_invalid_project_id(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="project_id"):
        SqliteSemanticStore(tmp_path / "semantic.sqlite").list_models(" ")


def test_semantic_workspace_project_key_is_unambiguous_and_validated() -> None:
    assert semantic_project_scope("a", "bc") != semantic_project_scope("ab", "c")
    with pytest.raises(ValueError, match="workspace_id"):
        semantic_project_scope(" ", "project")
    with pytest.raises(ValueError, match="project_id"):
        semantic_project_scope("workspace", "project\x00suffix")


def test_legacy_semantic_scope_migration_is_atomic_conflict_safe_and_replayable(
    tmp_path: Path,
) -> None:
    store = SqliteSemanticStore(tmp_path / "semantic.sqlite")
    store.put_model("project-a", _model())
    store.put_dashboard("project-a", _dashboard())

    assert store.migrate_legacy_project_scope("project-a", "11:workspace-aproject-a") == {
        "models": 1,
        "dashboards": 1,
    }
    assert store.migrate_legacy_project_scope("project-a", "11:workspace-aproject-a") == {
        "models": 0,
        "dashboards": 0,
    }
    assert store.list_models("project-a") == ()
    assert store.list_dashboards("project-a") == ()
    assert store.list_models("11:workspace-aproject-a") == (_model(),)
    assert store.list_dashboards("11:workspace-aproject-a") == (_dashboard(),)

    store.put_model("project-b", _model())
    store.put_dashboard("project-b", _dashboard())
    store.put_model("11:workspace-bproject-b", _model("Existing target"))
    with pytest.raises(SemanticModelConflict, match="scope migration conflicts"):
        store.migrate_legacy_project_scope("project-b", "11:workspace-bproject-b")
    assert store.list_models("project-b") == (_model(),)
    assert store.list_dashboards("project-b") == (_dashboard(),)
    assert store.list_models("11:workspace-bproject-b") == (_model("Existing target"),)
    assert store.list_dashboards("11:workspace-bproject-b") == ()


def test_semantic_bundle_round_trip_is_deterministic(tmp_path: Path) -> None:
    source = SqliteSemanticStore(tmp_path / "source.sqlite")
    model = _model()
    source.put_model("project-a", model)
    dashboard = DashboardDefinition(
        "sales_dashboard",
        "Sales",
        (DashboardTile("orders", "Orders", "number", MetricQuery("sales", ("orders",))),),
    )
    source.put_dashboard("project-a", dashboard)
    first = tmp_path / "first.roninbundle"
    second = tmp_path / "second.roninbundle"
    export_semantic_bundle("project-a", source, first)
    export_semantic_bundle("project-a", source, second)
    assert first.read_bytes() == second.read_bytes()
    target = SqliteSemanticStore(tmp_path / "target.sqlite")
    plan = plan_semantic_bundle_import(first)
    assert plan.models == (model,)
    commit_semantic_bundle_import(first, "project-a", target)
    commit_semantic_bundle_import(first, "project-a", target)
    assert target.get_model("project-a", "sales") == model
    assert target.get_dashboard("project-a", "sales_dashboard") == dashboard


def test_semantic_bundle_import_rolls_back_models_when_dashboard_write_fails(
    tmp_path: Path,
) -> None:
    source = SqliteSemanticStore(tmp_path / "source.sqlite")
    source.put_model("project-a", _model())
    source.put_dashboard("project-a", _dashboard())
    bundle = tmp_path / "semantic.roninbundle"
    export_semantic_bundle("project-a", source, bundle)

    target_path = tmp_path / "target.sqlite"
    target = SqliteSemanticStore(target_path)
    with closing(sqlite3.connect(target_path)) as connection, connection:
        connection.execute(
            "CREATE TRIGGER reject_semantic_dashboard BEFORE INSERT ON semantic_dashboards "
            "BEGIN SELECT RAISE(ABORT, 'injected dashboard write failure'); END"
        )

    with pytest.raises(sqlite3.IntegrityError, match="injected dashboard write failure"):
        commit_semantic_bundle_import(bundle, "project-a", target)

    assert target.list_models("project-a") == ()
    assert target.list_dashboards("project-a") == ()


def test_semantic_bundle_conflict_does_not_commit_earlier_model(
    tmp_path: Path,
) -> None:
    source = SqliteSemanticStore(tmp_path / "source.sqlite")
    source.put_model("project-a", _model())
    source.put_dashboard("project-a", _dashboard())
    bundle = tmp_path / "semantic.roninbundle"
    export_semantic_bundle("project-a", source, bundle)

    target = SqliteSemanticStore(tmp_path / "target.sqlite")
    target.put_dashboard("project-a", _dashboard("Different title"))
    with pytest.raises(SemanticModelConflict, match="dashboard already exists"):
        commit_semantic_bundle_import(bundle, "project-a", target)

    assert target.list_models("project-a") == ()
    assert target.list_dashboards("project-a") == (_dashboard("Different title"),)


def test_concurrent_conflicting_semantic_bundle_imports_have_one_winner(
    tmp_path: Path,
) -> None:
    target = SqliteSemanticStore(tmp_path / "target.sqlite")
    bundles: list[Path] = []
    for index, title in enumerate(("First definition", "Second definition")):
        source = SqliteSemanticStore(tmp_path / f"source-{index}.sqlite")
        source.put_model("project-a", _model(title))
        bundle = tmp_path / f"semantic-{index}.roninbundle"
        export_semantic_bundle("project-a", source, bundle)
        bundles.append(bundle)

    barrier = Barrier(2)

    def import_bundle(bundle: Path) -> str:
        barrier.wait(timeout=10)
        try:
            commit_semantic_bundle_import(bundle, "project-a", target)
        except SemanticModelConflict:
            return "conflict"
        return "committed"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = tuple(executor.map(import_bundle, bundles))

    assert sorted(outcomes) == ["committed", "conflict"]
    assert len(target.list_models("project-a")) == 1
    assert target.get_model("project-a", "sales") in {
        _model("First definition"),
        _model("Second definition"),
    }


def test_concurrent_conflicting_semantic_model_writes_have_one_winner(
    tmp_path: Path,
) -> None:
    target = SqliteSemanticStore(tmp_path / "target.sqlite")
    models = (_model("First definition"), _model("Second definition"))
    barrier = Barrier(2)

    def put_model(model: SemanticModel) -> str:
        barrier.wait(timeout=10)
        try:
            target.put_model("project-a", model)
        except SemanticModelConflict:
            return "conflict"
        return "committed"

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = tuple(executor.map(put_model, models))

    assert sorted(outcomes) == ["committed", "conflict"]
    assert len(target.list_models("project-a")) == 1


def test_semantic_bundle_binds_inventory_identity_and_model_dependencies(
    tmp_path: Path,
) -> None:
    model = _model()
    logical_ref = "semantic-model:source/not-sales"
    object_path = (
        "objects/semantic/model/"
        + hashlib.sha256(logical_ref.encode("utf-8")).hexdigest()
        + ".json"
    )
    inventory = BundleInventory((BundleInventoryObject("model", logical_ref, object_path),))
    bundle = tmp_path / "identity-mismatch.roninbundle"
    write_bundle(
        bundle,
        (
            BundleFile(
                BUNDLE_INVENTORY_PATH,
                INVENTORY_MEDIA_TYPE,
                encode_canonical_json(inventory.to_payload()),
            ),
            BundleFile(object_path, MODEL_MEDIA_TYPE, model.to_json().encode("utf-8")),
        ),
    )

    with pytest.raises(ValueError, match="identity"):
        plan_semantic_bundle_import(bundle)

    source = SqliteSemanticStore(tmp_path / "source.sqlite")
    broken_dashboard = DashboardDefinition(
        "broken_dashboard",
        "Broken",
        (
            DashboardTile(
                "orders",
                "Orders",
                "number",
                MetricQuery("missing_model", ("orders",)),
            ),
        ),
    )
    source.put_dashboard("project-a", broken_dashboard)
    with pytest.raises(ValueError, match="not included"):
        export_semantic_bundle("project-a", source, tmp_path / "broken.roninbundle")
