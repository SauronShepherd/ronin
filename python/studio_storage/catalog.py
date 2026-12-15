"""Durable governed-asset catalog and lineage persistence for Public v1."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from studio_core import (
    AssetId,
    AssetRef,
    AssetRevision,
    CatalogAsset,
    CatalogAssetPage,
    LineageEdge,
    OwnershipMetadata,
    SensitivityMetadata,
    WorkspaceId,
)
from studio_orchestrator import Instant

from .pagination import (
    decode_catalog_asset_cursor,
    encode_catalog_asset_cursor,
    validate_limit,
)
from .sqlite import execute_migration_script, open_database
from .workspaces import WorkspaceNotFound, migrate_workspaces

_CATALOG_SCHEMA_VERSION = 4
_CATALOG_MIGRATIONS = {
    1: "catalog_001.sql",
    2: "catalog_002.sql",
    3: "catalog_003.sql",
    4: "catalog_004.sql",
}


class CatalogConflict(RuntimeError):
    """Raised when catalog state conflicts with an attempted mutation."""


class CatalogAssetNotFound(KeyError):
    """Raised when a governed asset is absent."""


class LineageLimitExceeded(ValueError):
    """Raised when a bounded lineage query would otherwise return partial data."""


def _execute_script_in_transaction(connection: sqlite3.Connection, script: str) -> None:
    execute_migration_script(connection, script)


def migrate_catalog(connection: sqlite3.Connection, *, now: Instant | str) -> None:
    now = Instant(now)
    migrate_workspaces(connection, now=now)
    connection.execute(
        "CREATE TABLE IF NOT EXISTS catalog_schema_migrations "
        "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    row = connection.execute(
        "SELECT MAX(version) AS version FROM catalog_schema_migrations"
    ).fetchone()
    current = 0 if row is None or row["version"] is None else int(row["version"])
    if current > _CATALOG_SCHEMA_VERSION:
        raise RuntimeError(
            f"catalog schema {current} is newer than supported {_CATALOG_SCHEMA_VERSION}"
        )
    migrations_dir = Path(__file__).with_name("migrations")
    for version in range(current + 1, _CATALOG_SCHEMA_VERSION + 1):
        script = migrations_dir.joinpath(_CATALOG_MIGRATIONS[version]).read_text(encoding="utf-8")
        connection.execute("BEGIN IMMEDIATE")
        try:
            _execute_script_in_transaction(connection, script)
            connection.execute(
                "INSERT INTO catalog_schema_migrations(version, applied_at) VALUES (?, ?)",
                (version, now),
            )
            connection.execute("COMMIT")
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise


def catalog_schema_version(connection: sqlite3.Connection) -> int:
    row = connection.execute(
        "SELECT MAX(version) AS version FROM catalog_schema_migrations"
    ).fetchone()
    return 0 if row is None or row["version"] is None else int(row["version"])


class SqliteCatalogStore:
    """SQLite reference store for governed assets, revisions, and committed lineage."""

    def __init__(self, path: Path, *, migration_now: Instant | str) -> None:
        self._path = path
        connection = open_database(path)
        try:
            migrate_catalog(connection, now=migration_now)
        finally:
            connection.close()

    def _connect(self) -> sqlite3.Connection:
        return open_database(self._path)

    def _require_workspace(self, connection: sqlite3.Connection, workspace_id: WorkspaceId) -> None:
        row = connection.execute(
            "SELECT archived_at FROM workspaces WHERE workspace_id=?", (str(workspace_id),)
        ).fetchone()
        if row is None:
            raise WorkspaceNotFound(str(workspace_id))
        if row["archived_at"] is not None:
            raise CatalogConflict("cannot mutate catalog state in an archived workspace")

    def create_asset(
        self, workspace_id: WorkspaceId, asset: CatalogAsset, *, now: Instant | str
    ) -> CatalogAsset:
        now = Instant(now)
        payload = asset.to_json()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._require_workspace(connection, workspace_id)
            existing = connection.execute(
                "SELECT definition_json FROM catalog_assets WHERE workspace_id=? AND asset_id=?",
                (str(workspace_id), str(asset.id)),
            ).fetchone()
            if existing is not None:
                if existing["definition_json"] == payload:
                    connection.execute("COMMIT")
                    return asset
                raise CatalogConflict(f"asset id already exists: {asset.id}")
            connection.execute(
                "INSERT INTO catalog_assets("
                "workspace_id,asset_id,definition_json,created_at,updated_at) "
                "VALUES (?,?,?,?,?)",
                (str(workspace_id), str(asset.id), payload, now, now),
            )
            connection.execute("COMMIT")
            return asset
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def replace_asset(
        self, workspace_id: WorkspaceId, asset: CatalogAsset, *, now: Instant | str
    ) -> CatalogAsset:
        now = Instant(now)
        payload = asset.to_json()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._require_workspace(connection, workspace_id)
            row = connection.execute(
                "SELECT definition_json FROM catalog_assets "
                "WHERE workspace_id=? AND asset_id=?",
                (str(workspace_id), str(asset.id)),
            ).fetchone()
            if row is None:
                raise CatalogAssetNotFound(str(asset.id))
            if row["definition_json"] == payload:
                connection.execute("COMMIT")
                return asset
            cursor = connection.execute(
                "UPDATE catalog_assets SET definition_json=?,updated_at=?, "
                "row_version=row_version+1 "
                "WHERE workspace_id=? AND asset_id=?",
                (payload, now, str(workspace_id), str(asset.id)),
            )
            if cursor.rowcount != 1:
                raise CatalogAssetNotFound(str(asset.id))
            connection.execute("COMMIT")
            return asset
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def get_asset(self, workspace_id: WorkspaceId, asset_id: AssetId) -> CatalogAsset | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT definition_json FROM catalog_assets WHERE workspace_id=? AND asset_id=?",
                (str(workspace_id), str(asset_id)),
            ).fetchone()
            return None if row is None else CatalogAsset.from_json(row["definition_json"])
        finally:
            connection.close()

    def put_sensitivity(
        self,
        workspace_id: WorkspaceId,
        asset_id: AssetId,
        metadata: SensitivityMetadata,
        *,
        now: Instant | str,
    ) -> SensitivityMetadata:
        """Persist an immutable sensitivity revision idempotently."""
        now = Instant(now)
        payload = metadata.to_json()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._require_workspace(connection, workspace_id)
            asset = connection.execute(
                "SELECT 1 FROM catalog_assets WHERE workspace_id=? AND asset_id=?",
                (str(workspace_id), str(asset_id)),
            ).fetchone()
            if asset is None:
                raise CatalogAssetNotFound(str(asset_id))
            existing = connection.execute(
                "SELECT metadata_json FROM catalog_asset_sensitivity "
                "WHERE workspace_id=? AND asset_id=? AND version=?",
                (str(workspace_id), str(asset_id), metadata.version),
            ).fetchone()
            if existing is not None:
                if existing["metadata_json"] == payload:
                    connection.execute("COMMIT")
                    return metadata
                raise CatalogConflict("sensitivity version already exists with different metadata")
            connection.execute(
                "INSERT INTO catalog_asset_sensitivity "
                "(workspace_id,asset_id,version,metadata_json,created_at) VALUES (?,?,?,?,?)",
                (str(workspace_id), str(asset_id), metadata.version, payload, now),
            )
            connection.execute("COMMIT")
            return metadata
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def get_sensitivity(
        self, workspace_id: WorkspaceId, asset_id: AssetId, *, version: int | None = None
    ) -> SensitivityMetadata | None:
        connection = self._connect()
        try:
            if version is None:
                row = connection.execute(
                    "SELECT metadata_json FROM catalog_asset_sensitivity "
                    "WHERE workspace_id=? AND asset_id=? ORDER BY version DESC LIMIT 1",
                    (str(workspace_id), str(asset_id)),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT metadata_json FROM catalog_asset_sensitivity "
                    "WHERE workspace_id=? AND asset_id=? AND version=?",
                    (str(workspace_id), str(asset_id), version),
                ).fetchone()
            return None if row is None else SensitivityMetadata.from_json(row["metadata_json"])
        finally:
            connection.close()

    def list_sensitivity_versions(
        self, workspace_id: WorkspaceId, asset_id: AssetId
    ) -> tuple[SensitivityMetadata, ...]:
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT metadata_json FROM catalog_asset_sensitivity "
                "WHERE workspace_id=? AND asset_id=? ORDER BY version",
                (str(workspace_id), str(asset_id)),
            ).fetchall()
            return tuple(SensitivityMetadata.from_json(row["metadata_json"]) for row in rows)
        finally:
            connection.close()

    def put_ownership(
        self,
        workspace_id: WorkspaceId,
        asset_id: AssetId,
        metadata: OwnershipMetadata,
        *,
        now: Instant | str,
    ) -> OwnershipMetadata:
        now = Instant(now)
        payload = metadata.to_json()
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._require_workspace(connection, workspace_id)
            if (
                connection.execute(
                    "SELECT 1 FROM catalog_assets WHERE workspace_id=? AND asset_id=?",
                    (str(workspace_id), str(asset_id)),
                ).fetchone()
                is None
            ):
                raise CatalogAssetNotFound(str(asset_id))
            existing = connection.execute(
                "SELECT metadata_json FROM catalog_asset_ownership "
                "WHERE workspace_id=? AND asset_id=? AND version=?",
                (str(workspace_id), str(asset_id), metadata.version),
            ).fetchone()
            if existing is not None:
                if existing["metadata_json"] == payload:
                    connection.execute("COMMIT")
                    return metadata
                raise CatalogConflict("ownership version already exists with different metadata")
            connection.execute(
                "INSERT INTO catalog_asset_ownership "
                "(workspace_id,asset_id,version,metadata_json,created_at) VALUES (?,?,?,?,?)",
                (str(workspace_id), str(asset_id), metadata.version, payload, now),
            )
            connection.execute("COMMIT")
            return metadata
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def get_ownership(
        self, workspace_id: WorkspaceId, asset_id: AssetId, *, version: int | None = None
    ) -> OwnershipMetadata | None:
        connection = self._connect()
        try:
            query = (
                "SELECT metadata_json FROM catalog_asset_ownership "
                "WHERE workspace_id=? AND asset_id=? ORDER BY version DESC LIMIT 1"
                if version is None
                else "SELECT metadata_json FROM catalog_asset_ownership "
                "WHERE workspace_id=? AND asset_id=? AND version=?"
            )
            args = (
                (str(workspace_id), str(asset_id))
                if version is None
                else (str(workspace_id), str(asset_id), version)
            )
            row = connection.execute(query, args).fetchone()
            return None if row is None else OwnershipMetadata.from_json(row["metadata_json"])
        finally:
            connection.close()

    def list_ownership_versions(
        self, workspace_id: WorkspaceId, asset_id: AssetId
    ) -> tuple[OwnershipMetadata, ...]:
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT metadata_json FROM catalog_asset_ownership "
                "WHERE workspace_id=? AND asset_id=? ORDER BY version",
                (str(workspace_id), str(asset_id)),
            ).fetchall()
            return tuple(OwnershipMetadata.from_json(row["metadata_json"]) for row in rows)
        finally:
            connection.close()

    def list_assets(
        self, workspace_id: WorkspaceId, *, limit: int | None = None
    ) -> tuple[CatalogAsset, ...]:
        if limit is not None and limit < 1:
            raise ValueError("catalog list limit must be positive")
        connection = self._connect()
        try:
            sql = (
                "SELECT definition_json FROM catalog_assets WHERE workspace_id=? ORDER BY asset_id"
            )
            if limit is not None:
                sql += " LIMIT ?"
                rows = connection.execute(sql, (str(workspace_id), limit + 1)).fetchall()
                if len(rows) > limit:
                    raise ValueError("catalog asset inventory exceeded its bound")
            else:
                rows = connection.execute(sql, (str(workspace_id),)).fetchall()
            return tuple(CatalogAsset.from_json(row["definition_json"]) for row in rows)
        finally:
            connection.close()

    def list_assets_page(
        self,
        workspace_id: WorkspaceId,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CatalogAssetPage:
        return self._assets_page(workspace_id, query="", limit=limit, cursor=cursor)

    def search_assets_page(
        self,
        workspace_id: WorkspaceId,
        query: str,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CatalogAssetPage:
        term = query.strip().casefold()
        if not term:
            raise ValueError("catalog search query must not be empty")
        return self._assets_page(workspace_id, query=term, limit=limit, cursor=cursor)

    def _assets_page(
        self,
        workspace_id: WorkspaceId,
        *,
        query: str,
        limit: int,
        cursor: str | None,
    ) -> CatalogAssetPage:
        validate_limit(limit)
        after_asset_id = (
            ""
            if cursor is None
            else decode_catalog_asset_cursor(cursor, workspace_id=str(workspace_id), query=query)
        )
        matches: list[CatalogAsset] = []
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT asset_id,definition_json FROM catalog_assets "
                "WHERE workspace_id=? AND asset_id>? ORDER BY asset_id",
                (str(workspace_id), after_asset_id),
            )
            for row in rows:
                asset = CatalogAsset.from_json(row["definition_json"])
                if query:
                    haystack = " ".join(
                        (str(asset.id), asset.kind, asset.name, *asset.tags, *asset.classifications)
                    ).casefold()
                    if query not in haystack:
                        continue
                matches.append(asset)
                if len(matches) > limit:
                    break
            has_more = len(matches) > limit
            page_items = tuple(matches[:limit])
            next_cursor = (
                encode_catalog_asset_cursor(
                    workspace_id=str(workspace_id),
                    query=query,
                    after_asset_id=str(page_items[-1].id),
                )
                if has_more
                else None
            )
            return CatalogAssetPage(page_items, next_cursor)
        finally:
            connection.close()

    def search_assets(
        self, workspace_id: WorkspaceId, query: str, *, limit: int = 100
    ) -> tuple[CatalogAsset, ...]:
        term = query.strip().casefold()
        if not term:
            raise ValueError("catalog search query must not be empty")
        if limit < 1 or limit > 1_000:
            raise ValueError("catalog search limit must be between 1 and 1000")
        matches: list[CatalogAsset] = []
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT definition_json FROM catalog_assets WHERE workspace_id=? ORDER BY asset_id",
                (str(workspace_id),),
            )
            for row in rows:
                asset = CatalogAsset.from_json(row["definition_json"])
                haystack = " ".join(
                    (str(asset.id), asset.kind, asset.name, *asset.tags, *asset.classifications)
                ).casefold()
                if term in haystack:
                    matches.append(asset)
                    if len(matches) == limit:
                        break
            return tuple(matches)
        finally:
            connection.close()

    def put_revision(
        self, workspace_id: WorkspaceId, revision: AssetRevision, *, now: Instant | str
    ) -> AssetRevision:
        now = Instant(now)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._require_workspace(connection, workspace_id)
            asset_row = connection.execute(
                "SELECT 1 FROM catalog_assets WHERE workspace_id=? AND asset_id=?",
                (str(workspace_id), str(revision.ref.asset_id)),
            ).fetchone()
            if asset_row is None:
                raise CatalogAssetNotFound(str(revision.ref.asset_id))
            existing = connection.execute(
                "SELECT revision_json FROM catalog_asset_revisions "
                "WHERE workspace_id=? AND asset_id=? AND version=?",
                (
                    str(workspace_id),
                    str(revision.ref.asset_id),
                    str(revision.ref.version),
                ),
            ).fetchone()
            payload = revision.to_json()
            if existing is not None:
                if existing["revision_json"] == payload:
                    connection.execute("COMMIT")
                    return revision
                raise CatalogConflict(
                    "asset version already exists with different revision metadata"
                )
            connection.execute(
                "INSERT INTO catalog_asset_revisions("
                "workspace_id,asset_id,version,revision_json,created_at) "
                "VALUES (?,?,?,?,?)",
                (
                    str(workspace_id),
                    str(revision.ref.asset_id),
                    str(revision.ref.version),
                    payload,
                    now,
                ),
            )
            connection.execute("COMMIT")
            return revision
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def get_revision(self, workspace_id: WorkspaceId, ref: AssetRef) -> AssetRevision | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT revision_json FROM catalog_asset_revisions "
                "WHERE workspace_id=? AND asset_id=? AND version=?",
                (str(workspace_id), str(ref.asset_id), str(ref.version)),
            ).fetchone()
            return None if row is None else AssetRevision.from_json(row["revision_json"])
        finally:
            connection.close()

    def get_latest_revision(
        self, workspace_id: WorkspaceId, asset_id: AssetId
    ) -> AssetRevision | None:
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT revision_json FROM catalog_asset_revisions "
                "WHERE workspace_id=? AND asset_id=? ORDER BY version DESC LIMIT 1",
                (str(workspace_id), str(asset_id)),
            ).fetchone()
            return None if row is None else AssetRevision.from_json(row["revision_json"])
        finally:
            connection.close()

    def register_namespace(
        self,
        workspace_id: WorkspaceId,
        *,
        provider_id: str,
        identifier: str,
        namespace: dict[str, str],
        now: Instant | str,
    ) -> dict[str, object]:
        if not provider_id.strip() or not identifier.strip() or not namespace:
            raise ValueError("provider_id, identifier and namespace are required")
        now = Instant(now)
        payload = json.dumps(namespace, sort_keys=True, separators=(",", ":"))
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._require_workspace(connection, workspace_id)
            connection.execute(
                "INSERT INTO catalog_namespace_bindings(workspace_id,provider_id,identifier,namespace_json,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(workspace_id,provider_id,identifier) DO UPDATE SET namespace_json=excluded.namespace_json,updated_at=excluded.updated_at",
                (str(workspace_id), provider_id, identifier, payload, now, now),
            )
            connection.execute("COMMIT")
            return {
                "provider_id": provider_id,
                "identifier": identifier,
                "namespace": dict(namespace),
            }
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def list_namespaces(
        self, workspace_id: WorkspaceId, *, provider_id: str | None = None
    ) -> tuple[dict[str, object], ...]:
        connection = self._connect()
        try:
            if provider_id:
                rows = connection.execute(
                    "SELECT provider_id,identifier,namespace_json FROM catalog_namespace_bindings WHERE workspace_id=? AND provider_id=? ORDER BY identifier",
                    (str(workspace_id), provider_id),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT provider_id,identifier,namespace_json FROM catalog_namespace_bindings WHERE workspace_id=? ORDER BY provider_id,identifier",
                    (str(workspace_id),),
                ).fetchall()
            return tuple(
                {
                    "provider_id": row["provider_id"],
                    "identifier": row["identifier"],
                    "namespace": json.loads(row["namespace_json"]),
                }
                for row in rows
            )
        finally:
            connection.close()

    def list_revisions(
        self, workspace_id: WorkspaceId, asset_id: AssetId, *, limit: int | None = None
    ) -> tuple[AssetRevision, ...]:
        if limit is not None and limit < 1:
            raise ValueError("catalog revision list limit must be positive")
        connection = self._connect()
        try:
            sql = (
                "SELECT revision_json FROM catalog_asset_revisions "
                "WHERE workspace_id=? AND asset_id=? ORDER BY version"
            )
            if limit is not None:
                sql += " LIMIT ?"
                rows = connection.execute(
                    sql, (str(workspace_id), str(asset_id), limit + 1)
                ).fetchall()
                if len(rows) > limit:
                    raise ValueError("catalog revision inventory exceeded its bound")
            else:
                rows = connection.execute(sql, (str(workspace_id), str(asset_id))).fetchall()
            return tuple(AssetRevision.from_json(row["revision_json"]) for row in rows)
        finally:
            connection.close()

    def put_lineage(
        self, workspace_id: WorkspaceId, edge: LineageEdge, *, now: Instant | str
    ) -> LineageEdge:
        now = Instant(now)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._require_workspace(connection, workspace_id)
            for ref in (edge.source, edge.target):
                revision = connection.execute(
                    "SELECT 1 FROM catalog_asset_revisions "
                    "WHERE workspace_id=? AND asset_id=? AND version=?",
                    (str(workspace_id), str(ref.asset_id), str(ref.version)),
                ).fetchone()
                if revision is None:
                    raise CatalogAssetNotFound(
                        f"missing lineage revision: {ref.asset_id}@{ref.version}"
                    )
            existing = connection.execute(
                "SELECT edge_json FROM lineage_edges WHERE workspace_id=? AND edge_digest=?",
                (str(workspace_id), edge.digest),
            ).fetchone()
            payload = edge.to_json()
            if existing is not None:
                if existing["edge_json"] == payload:
                    connection.execute("COMMIT")
                    return edge
                raise CatalogConflict("lineage digest collision with different payload")
            connection.execute(
                "INSERT INTO lineage_edges(workspace_id,edge_digest,source_asset_id,source_version,"
                "target_asset_id,target_version,edge_json,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (
                    str(workspace_id),
                    edge.digest,
                    str(edge.source.asset_id),
                    str(edge.source.version),
                    str(edge.target.asset_id),
                    str(edge.target.version),
                    payload,
                    now,
                ),
            )
            connection.execute("COMMIT")
            return edge
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def upstream(
        self, workspace_id: WorkspaceId, ref: AssetRef, *, limit: int = 100
    ) -> tuple[LineageEdge, ...]:
        return self._lineage_for_ref(
            workspace_id,
            ref,
            asset_column="target_asset_id",
            limit=limit,
        )

    def downstream(
        self, workspace_id: WorkspaceId, ref: AssetRef, *, limit: int = 100
    ) -> tuple[LineageEdge, ...]:
        return self._lineage_for_ref(
            workspace_id,
            ref,
            asset_column="source_asset_id",
            limit=limit,
        )

    def _lineage_for_ref(
        self,
        workspace_id: WorkspaceId,
        ref: AssetRef,
        *,
        asset_column: str,
        limit: int,
    ) -> tuple[LineageEdge, ...]:
        if not 1 <= limit <= 100:
            raise ValueError("lineage limit must be between 1 and 100")
        if asset_column not in {"source_asset_id", "target_asset_id"}:
            raise ValueError("invalid lineage endpoint")
        if asset_column == "target_asset_id":
            query = (
                "SELECT edge_json FROM lineage_edges WHERE workspace_id=? "
                "AND target_asset_id=? AND target_version=? ORDER BY edge_digest LIMIT ?"
            )
        else:
            query = (
                "SELECT edge_json FROM lineage_edges WHERE workspace_id=? "
                "AND source_asset_id=? AND source_version=? ORDER BY edge_digest LIMIT ?"
            )
        connection = self._connect()
        try:
            rows = connection.execute(
                query,
                (str(workspace_id), str(ref.asset_id), str(ref.version), limit + 1),
            ).fetchall()
            if len(rows) > limit:
                raise LineageLimitExceeded(f"lineage result exceeds requested limit of {limit}")
            return tuple(LineageEdge.from_json(row["edge_json"]) for row in rows)
        finally:
            connection.close()

    def downstream_for_execution(
        self,
        workspace_id: WorkspaceId,
        ref: AssetRef,
        execution_ref: str,
        *,
        limit: int = 100,
    ) -> tuple[LineageEdge, ...]:
        if not execution_ref or execution_ref != execution_ref.strip():
            raise ValueError("lineage execution ref must be non-empty and trimmed")
        if not 1 <= limit <= 1000:
            raise ValueError("lineage execution limit must be between 1 and 1000")
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT edge_json FROM lineage_edges WHERE workspace_id=? "
                "AND source_asset_id=? AND source_version=? "
                "AND json_extract(edge_json, '$.execution_ref')=? "
                "ORDER BY edge_digest LIMIT ?",
                (
                    str(workspace_id),
                    str(ref.asset_id),
                    str(ref.version),
                    execution_ref,
                    limit,
                ),
            ).fetchall()
            return tuple(LineageEdge.from_json(row["edge_json"]) for row in rows)
        finally:
            connection.close()

    def list_lineage(
        self, workspace_id: WorkspaceId, *, limit: int = 1000
    ) -> tuple[LineageEdge, ...]:
        """Return committed lineage edges in deterministic digest order."""
        if limit < 1 or limit > 10_000:
            raise ValueError("lineage limit must be between 1 and 10000")
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT edge_json FROM lineage_edges WHERE workspace_id=? "
                "ORDER BY edge_digest LIMIT ?",
                (str(workspace_id), limit),
            ).fetchall()
            return tuple(LineageEdge.from_json(row["edge_json"]) for row in rows)
        finally:
            connection.close()
