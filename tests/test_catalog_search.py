import sqlite3
from pathlib import Path

import pytest
from studio_core import (
    AssetId,
    AssetRef,
    AssetRevision,
    AssetVersion,
    CatalogAsset,
    LineageEdge,
    SensitivityMetadata,
    Workspace,
    WorkspaceId,
)
from studio_orchestrator import Instant
from studio_storage.catalog import CatalogConflict, LineageLimitExceeded, SqliteCatalogStore
from studio_storage.workspaces import SqliteWorkspaceStore


def test_catalog_search_is_project_scoped_and_matches_governance_metadata(tmp_path: Path) -> None:
    now = Instant("2026-09-13T10:10:00.000000Z")
    workspace = WorkspaceId("workspace-search")
    database = tmp_path / "catalog.sqlite3"
    SqliteWorkspaceStore(database, migration_now=now).create_workspace(
        Workspace(workspace, "Search workspace"), now=now
    )
    catalog = SqliteCatalogStore(database, migration_now=now)
    catalog.create_asset(
        workspace,
        CatalogAsset(
            AssetId("asset/orders"),
            "table",
            "Orders",
            tags=("curated",),
            classifications=("pii",),
        ),
        now=now,
    )

    assert tuple(asset.id for asset in catalog.search_assets(workspace, "PII")) == (
        AssetId("asset/orders"),
    )
    assert catalog.search_assets(workspace, "missing") == ()
    with pytest.raises(ValueError, match="must not be empty"):
        catalog.search_assets(workspace, " ")
    with pytest.raises(ValueError, match="between 1 and 1000"):
        catalog.search_assets(workspace, "orders", limit=0)


def test_catalog_asset_replace_is_idempotent_and_latest_revision_is_bounded(
    tmp_path: Path,
) -> None:
    first_now = Instant("2026-09-13T10:10:00.000000Z")
    second_now = Instant("2026-09-13T10:11:00.000000Z")
    workspace = WorkspaceId("workspace-catalog-idempotency")
    database = tmp_path / "catalog-idempotency.sqlite3"
    SqliteWorkspaceStore(database, migration_now=first_now).create_workspace(
        Workspace(workspace, "Catalog idempotency"), now=first_now
    )
    catalog = SqliteCatalogStore(database, migration_now=first_now)
    asset = CatalogAsset(AssetId("asset/orders"), "table", "Orders")
    catalog.create_asset(workspace, asset, now=first_now)

    with sqlite3.connect(database) as connection:
        before = connection.execute(
            "SELECT row_version,updated_at FROM catalog_assets WHERE workspace_id=? AND asset_id=?",
            (str(workspace), str(asset.id)),
        ).fetchone()
    catalog.replace_asset(workspace, asset, now=second_now)
    with sqlite3.connect(database) as connection:
        after = connection.execute(
            "SELECT row_version,updated_at FROM catalog_assets WHERE workspace_id=? AND asset_id=?",
            (str(workspace), str(asset.id)),
        ).fetchone()
    assert after == before

    first_revision = AssetRevision(AssetRef(asset.id, AssetVersion("1")))
    latest_revision = AssetRevision(AssetRef(asset.id, AssetVersion("2")))
    catalog.put_revision(workspace, first_revision, now=first_now)
    catalog.put_revision(workspace, latest_revision, now=second_now)
    assert catalog.get_latest_revision(workspace, asset.id) == latest_revision
    with pytest.raises(ValueError, match="catalog revision inventory exceeded"):
        catalog.list_revisions(workspace, asset.id, limit=1)


def test_catalog_asset_pages_are_bounded_ordered_and_filter_bound(tmp_path: Path) -> None:
    now = Instant("2026-09-13T10:10:00.000000Z")
    workspace = WorkspaceId("workspace-catalog-pages")
    database = tmp_path / "catalog.sqlite3"
    SqliteWorkspaceStore(database, migration_now=now).create_workspace(
        Workspace(workspace, "Catalog pages"), now=now
    )
    catalog = SqliteCatalogStore(database, migration_now=now)
    for asset_id, name, tags in (
        ("a-orders", "Orders", ("sales",)),
        ("b-customers", "Customers", ("sales",)),
        ("c-events", "Events", ("telemetry",)),
        ("d-sales", "History", ("SALES",)),
    ):
        catalog.create_asset(
            workspace,
            CatalogAsset(AssetId(asset_id), "table", name, tags=tags),
            now=now,
        )

    first = catalog.list_assets_page(workspace, limit=2)
    assert tuple(asset.id.value for asset in first.items) == ("a-orders", "b-customers")
    assert first.next_cursor is not None
    second = catalog.list_assets_page(workspace, limit=2, cursor=first.next_cursor)
    assert tuple(asset.id.value for asset in second.items) == ("c-events", "d-sales")
    assert second.next_cursor is None

    search_first = catalog.search_assets_page(workspace, "sales", limit=1)
    assert tuple(asset.id.value for asset in search_first.items) == ("a-orders",)
    assert search_first.next_cursor is not None
    search_second = catalog.search_assets_page(
        workspace, " SALES ", limit=1, cursor=search_first.next_cursor
    )
    assert tuple(asset.id.value for asset in search_second.items) == ("b-customers",)
    assert search_second.next_cursor is not None
    search_last = catalog.search_assets_page(
        workspace, "sales", limit=1, cursor=search_second.next_cursor
    )
    assert tuple(asset.id.value for asset in search_last.items) == ("d-sales",)
    assert search_last.next_cursor is None

    with pytest.raises(ValueError, match="does not match filters"):
        catalog.search_assets_page(workspace, "orders", cursor=search_first.next_cursor)
    with pytest.raises(ValueError, match="does not match filters"):
        catalog.list_assets_page(WorkspaceId("different-workspace"), cursor=first.next_cursor)
    with pytest.raises(ValueError, match="invalid"):
        catalog.list_assets_page(workspace, cursor="not-a-cursor")

    with pytest.raises(ValueError, match="must not be empty"):
        catalog.search_assets_page(workspace, "  ")
    with pytest.raises(ValueError, match="between 1 and 100"):
        catalog.list_assets_page(workspace, limit=101)
    empty_page = catalog.search_assets_page(workspace, "no-match", limit=1)
    assert empty_page.items == ()
    assert empty_page.next_cursor is None
    with pytest.raises(ValueError, match="between 1 and 1000"):
        catalog.search_assets(workspace, "orders", limit=1001)


def test_catalog_sensitivity_is_versioned_idempotent_and_latest_is_effective(
    tmp_path: Path,
) -> None:
    now = Instant("2026-09-13T10:10:00.000000Z")
    workspace = WorkspaceId("workspace-sensitivity")
    database = tmp_path / "catalog.sqlite3"
    SqliteWorkspaceStore(database, migration_now=now).create_workspace(
        Workspace(workspace, "Sensitivity workspace"), now=now
    )
    catalog = SqliteCatalogStore(database, migration_now=now)
    asset_id = AssetId("asset/customers")
    catalog.create_asset(workspace, CatalogAsset(asset_id, "table", "Customers"), now=now)
    first = SensitivityMetadata(1, explicit=("pii",), inherited=("internal",))
    second = SensitivityMetadata(2, explicit=("restricted",), inherited=("pii",))
    assert catalog.put_sensitivity(workspace, asset_id, first, now=now) == first
    assert catalog.put_sensitivity(workspace, asset_id, first, now=now) == first
    assert catalog.put_sensitivity(workspace, asset_id, second, now=now) == second
    assert catalog.get_sensitivity(workspace, asset_id) == second
    assert catalog.list_sensitivity_versions(workspace, asset_id) == (first, second)
    with pytest.raises(CatalogConflict, match="already exists"):
        catalog.put_sensitivity(
            workspace,
            asset_id,
            SensitivityMetadata(1, explicit=("restricted",)),
            now=now,
        )


def test_catalog_lineage_listing_is_deterministic_and_bounded(tmp_path: Path) -> None:
    now = Instant("2026-09-13T10:10:00.000000Z")
    workspace = WorkspaceId("workspace-lineage")
    database = tmp_path / "catalog.sqlite3"
    SqliteWorkspaceStore(database, migration_now=now).create_workspace(
        Workspace(workspace, "Lineage workspace"), now=now
    )
    catalog = SqliteCatalogStore(database, migration_now=now)
    for asset_id in ("source", "target", "other"):
        catalog.create_asset(workspace, CatalogAsset(AssetId(asset_id), "table", asset_id), now=now)
    source = AssetRef(AssetId("source"), AssetVersion("1"))
    target = AssetRef(AssetId("target"), AssetVersion("1"))
    other = AssetRef(AssetId("other"), AssetVersion("1"))
    for ref in (source, target, other):
        catalog.put_revision(workspace, AssetRevision(ref), now=now)
    first = LineageEdge(source, target, "transform", "declared")
    second = LineageEdge(other, target, "read", "observed")
    catalog.put_lineage(workspace, second, now=now)
    catalog.put_lineage(workspace, first, now=now)
    listed = catalog.list_lineage(workspace)
    assert tuple(edge.digest for edge in listed) == tuple(sorted((first.digest, second.digest)))
    assert catalog.list_lineage(workspace, limit=1) == listed[:1]
    with pytest.raises(ValueError, match="between 1 and 10000"):
        catalog.list_lineage(workspace, limit=0)


def test_catalog_directional_lineage_queries_never_return_partial_results(tmp_path: Path) -> None:
    now = Instant("2026-09-13T10:10:00.000000Z")
    workspace = WorkspaceId("workspace-lineage-limit")
    database = tmp_path / "catalog-lineage-limit.sqlite3"
    SqliteWorkspaceStore(database, migration_now=now).create_workspace(
        Workspace(workspace, "Lineage limit"), now=now
    )
    catalog = SqliteCatalogStore(database, migration_now=now)
    refs = tuple(
        AssetRef(AssetId(asset_id), AssetVersion("1"))
        for asset_id in ("source-a", "source-b", "target-a", "target-b")
    )
    for ref in refs:
        catalog.create_asset(
            workspace,
            CatalogAsset(ref.asset_id, "table", str(ref.asset_id)),
            now=now,
        )
        catalog.put_revision(workspace, AssetRevision(ref), now=now)
    source_a, source_b, target_a, target_b = refs
    edges = (
        LineageEdge(source_a, target_a, "transform", "declared"),
        LineageEdge(source_b, target_a, "read", "observed"),
        LineageEdge(source_a, target_b, "transform", "observed"),
    )
    for edge in edges:
        catalog.put_lineage(workspace, edge, now=now)

    with pytest.raises(LineageLimitExceeded, match="exceeds requested limit of 1"):
        catalog.upstream(workspace, target_a, limit=1)
    with pytest.raises(LineageLimitExceeded, match="exceeds requested limit of 1"):
        catalog.downstream(workspace, source_a, limit=1)
    assert catalog.upstream(workspace, target_a, limit=2) == tuple(
        sorted(edges[:2], key=lambda item: item.digest)
    )
    assert catalog.downstream(workspace, source_a, limit=2) == tuple(
        sorted((edges[0], edges[2]), key=lambda item: item.digest)
    )
    with pytest.raises(ValueError, match="lineage limit must be between 1 and 100"):
        catalog.upstream(workspace, target_a, limit=101)
