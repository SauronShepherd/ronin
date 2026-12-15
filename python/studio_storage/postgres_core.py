"""PostgreSQL metadata adapter for core Public v1 control-plane domains.

This adapter implements the existing provider-neutral Workspace, Environment,
Connection and Catalog store contracts without exposing SQL/ORM primitives to
application services. JSON payloads remain the canonical domain serialization;
PostgreSQL supplies shared multi-process durability and transactional semantics.
"""

from __future__ import annotations

import threading
import time
from collections import defaultdict
from typing import Any

from studio_core import (
    AssetId,
    AssetRef,
    AssetRevision,
    CatalogAsset,
    CatalogAssetPage,
    ConnectionDefinition,
    ConnectionId,
    LineageEdge,
    OwnershipMetadata,
    ProjectId,
    ProjectManifest,
    SensitivityMetadata,
    Workspace,
    WorkspaceId,
)
from studio_core.environments import (
    EnvironmentDefinition,
    EnvironmentId,
    ProjectEnvironmentBindings,
)
from studio_orchestrator import Instant

from .bundle_catalog_import_port import CatalogBundleImportCommit, CatalogBundleImportConflict
from .bundle_multi_import_port import MultiObjectBundleImportCommit, MultiObjectBundleImportConflict
from .catalog import CatalogAssetNotFound, CatalogConflict, LineageLimitExceeded
from .connections import ConnectionConflict, ConnectionNotFound
from .environments import EnvironmentConflict, EnvironmentNotFound
from .pagination import (
    decode_catalog_asset_cursor,
    encode_catalog_asset_cursor,
    validate_limit,
)
from .workspaces import (
    ProjectRegistrationConflict,
    WorkspaceConflict,
    WorkspaceNotFound,
)

_POSTGRES_CONNECTION_LIMIT = 16
_POSTGRES_CONNECTION_ACQUIRE_TIMEOUT_SECONDS = 5.0
# Provider connections are part of the bounded runtime contract.  A TCP or
# server-side connection attempt must not turn one HTTP operation into an
# unbounded wait when PostgreSQL is unavailable.
POSTGRES_CONNECT_TIMEOUT_SECONDS = 15


class _PostgresConnectionPool:
    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._available: list[Any] = []
        self._created = 0

    def acquire(self, connect: Any) -> Any:
        end = time.monotonic() + _POSTGRES_CONNECTION_ACQUIRE_TIMEOUT_SECONDS
        with self._condition:
            while True:
                if self._available:
                    return self._available.pop()
                if self._created < _POSTGRES_CONNECTION_LIMIT:
                    self._created += 1
                    break
                remaining = end - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("PostgreSQL connection capacity is temporarily exhausted")
                self._condition.wait(remaining)
        try:
            return connect()
        except Exception:
            with self._condition:
                self._created -= 1
                self._condition.notify()
            raise

    def release(self, connection: Any) -> None:
        try:
            connection.rollback()
        except Exception:
            try:
                connection.close()
            finally:
                with self._condition:
                    self._created -= 1
                    self._condition.notify()
            return
        with self._condition:
            self._available.append(connection)
            self._condition.notify()


_postgres_connection_pools: defaultdict[str, _PostgresConnectionPool] = defaultdict(
    _PostgresConnectionPool
)


class _BoundedPostgresConnection:
    """Return a PostgreSQL connection slot exactly once when closed."""

    def __init__(self, connection: Any, pool: _PostgresConnectionPool | None) -> None:
        self._connection = connection
        self._pool = pool
        self._closed = False
        self._lock = threading.Lock()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection, name)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if self._pool is None:
            self._connection.close()
        else:
            self._pool.release(self._connection)

    def __enter__(self) -> _BoundedPostgresConnection:
        self._connection.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc_value: Any, traceback: Any) -> Any:
        try:
            return self._connection.__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()


def _connect_bounded(
    dsn: str,
    *,
    application_name: str,
    row_factory: Any,
    psycopg_module: Any | None = None,
) -> Any:
    psycopg = psycopg_module if psycopg_module is not None else _psycopg()[0]
    connection_type = getattr(psycopg, "Connection", None)
    if connection_type is None:
        return _BoundedPostgresConnection(
            psycopg.connect(
                dsn,
                autocommit=False,
                row_factory=row_factory,
                application_name=application_name,
                connect_timeout=POSTGRES_CONNECT_TIMEOUT_SECONDS,
            ),
            None,
        )
    pool = _postgres_connection_pools[dsn]
    connection = pool.acquire(
        lambda: psycopg.connect(
            dsn,
            autocommit=False,
            row_factory=row_factory,
            application_name=application_name,
            connect_timeout=POSTGRES_CONNECT_TIMEOUT_SECONDS,
        )
    )
    return _BoundedPostgresConnection(connection, pool)


class PostgresDependencyError(RuntimeError):
    """Raised when psycopg is not installed for the server metadata profile."""


_VERSIONED_CATALOG_METADATA_SQL = {
    "sensitivity": {
        "existing": "SELECT metadata_json FROM ronin_catalog_asset_sensitivity "
        "WHERE workspace_id=%s AND asset_id=%s AND version=%s FOR UPDATE",
        "insert": "INSERT INTO ronin_catalog_asset_sensitivity "
        "(workspace_id,asset_id,version,metadata_json,created_at) "
        "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        "version": "SELECT metadata_json FROM ronin_catalog_asset_sensitivity "
        "WHERE workspace_id=%s AND asset_id=%s AND version=%s",
        "latest": "SELECT metadata_json FROM ronin_catalog_asset_sensitivity "
        "WHERE workspace_id=%s AND asset_id=%s ORDER BY version DESC LIMIT 1",
        "list": "SELECT metadata_json FROM ronin_catalog_asset_sensitivity "
        "WHERE workspace_id=%s AND asset_id=%s ORDER BY version",
    },
    "ownership": {
        "existing": "SELECT metadata_json FROM ronin_catalog_asset_ownership "
        "WHERE workspace_id=%s AND asset_id=%s AND version=%s FOR UPDATE",
        "insert": "INSERT INTO ronin_catalog_asset_ownership "
        "(workspace_id,asset_id,version,metadata_json,created_at) "
        "VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
        "version": "SELECT metadata_json FROM ronin_catalog_asset_ownership "
        "WHERE workspace_id=%s AND asset_id=%s AND version=%s",
        "latest": "SELECT metadata_json FROM ronin_catalog_asset_ownership "
        "WHERE workspace_id=%s AND asset_id=%s ORDER BY version DESC LIMIT 1",
        "list": "SELECT metadata_json FROM ronin_catalog_asset_ownership "
        "WHERE workspace_id=%s AND asset_id=%s ORDER BY version",
    },
}


def _psycopg() -> tuple[Any, Any]:
    try:
        import psycopg
        from psycopg.rows import dict_row
    except ImportError as exc:  # pragma: no cover - optional dependency
        raise PostgresDependencyError(
            "PostgreSQL metadata support requires psycopg from Ronin data-plane/server dependencies"
        ) from exc
    return psycopg, dict_row


_SCHEMA = """
CREATE TABLE IF NOT EXISTS ronin_workspaces (
    workspace_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    archived_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_version BIGINT NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS ronin_projects (
    workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    archived_at TEXT,
    row_version BIGINT NOT NULL DEFAULT 1,
    PRIMARY KEY(workspace_id, project_id)
);
CREATE TABLE IF NOT EXISTS ronin_project_archive_idempotency (
    workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL,
    project_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(workspace_id, idempotency_key),
    FOREIGN KEY(workspace_id, project_id)
        REFERENCES ronin_projects(workspace_id, project_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS ronin_environments (
    workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) ON DELETE CASCADE,
    environment_id TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_version BIGINT NOT NULL DEFAULT 1,
    PRIMARY KEY(workspace_id, environment_id)
);
CREATE TABLE IF NOT EXISTS ronin_project_environment_bindings (
    workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) ON DELETE CASCADE,
    project_id TEXT NOT NULL,
    environment_id TEXT NOT NULL,
    bindings_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_version BIGINT NOT NULL DEFAULT 1,
    PRIMARY KEY(workspace_id, project_id, environment_id),
    FOREIGN KEY(workspace_id, project_id)
        REFERENCES ronin_projects(workspace_id, project_id) ON DELETE CASCADE,
    FOREIGN KEY(workspace_id, environment_id)
        REFERENCES ronin_environments(workspace_id, environment_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS ronin_connections (
    workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) ON DELETE CASCADE,
    connection_id TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_version BIGINT NOT NULL DEFAULT 1,
    PRIMARY KEY(workspace_id, connection_id)
);
CREATE TABLE IF NOT EXISTS ronin_catalog_assets (
    workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) ON DELETE CASCADE,
    asset_id TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_version BIGINT NOT NULL DEFAULT 1,
    PRIMARY KEY(workspace_id, asset_id)
);
CREATE TABLE IF NOT EXISTS ronin_catalog_revisions (
    workspace_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    version TEXT NOT NULL,
    revision_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(workspace_id, asset_id, version),
    FOREIGN KEY(workspace_id, asset_id)
        REFERENCES ronin_catalog_assets(workspace_id, asset_id) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS ronin_catalog_asset_sensitivity (
    workspace_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version > 0),
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(workspace_id, asset_id, version),
    FOREIGN KEY (workspace_id, asset_id)
        REFERENCES ronin_catalog_assets(workspace_id, asset_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ronin_catalog_sensitivity_latest_idx
    ON ronin_catalog_asset_sensitivity(workspace_id, asset_id, version DESC);
CREATE TABLE IF NOT EXISTS ronin_catalog_asset_ownership (
    workspace_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version > 0),
    metadata_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(workspace_id, asset_id, version),
    FOREIGN KEY (workspace_id, asset_id)
        REFERENCES ronin_catalog_assets(workspace_id, asset_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS ronin_catalog_ownership_latest_idx
    ON ronin_catalog_asset_ownership(workspace_id, asset_id, version DESC);
CREATE TABLE IF NOT EXISTS ronin_lineage_edges (
    workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) ON DELETE CASCADE,
    edge_digest TEXT NOT NULL,
    source_asset_id TEXT NOT NULL,
    source_version TEXT NOT NULL,
    target_asset_id TEXT NOT NULL,
    target_version TEXT NOT NULL,
    edge_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(workspace_id, edge_digest)
);
CREATE INDEX IF NOT EXISTS ronin_lineage_source_idx
    ON ronin_lineage_edges(workspace_id, source_asset_id, source_version);
CREATE INDEX IF NOT EXISTS ronin_lineage_target_idx
    ON ronin_lineage_edges(workspace_id, target_asset_id, target_version);
CREATE TABLE IF NOT EXISTS ronin_jobs (
    job_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_digest TEXT NOT NULL,
    state TEXT NOT NULL,
    failure_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_version BIGINT NOT NULL DEFAULT 0,
    target TEXT NOT NULL DEFAULT '',
    parameters_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(project_id, idempotency_key)
);
CREATE TABLE IF NOT EXISTS ronin_runs (
    run_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES ronin_jobs(job_id) ON DELETE CASCADE,
    ordinal BIGINT NOT NULL,
    state TEXT NOT NULL,
    not_before TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_version BIGINT NOT NULL DEFAULT 0,
    UNIQUE(job_id, ordinal)
);
CREATE TABLE IF NOT EXISTS ronin_attempts (
    attempt_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES ronin_runs(run_id) ON DELETE CASCADE,
    ordinal BIGINT NOT NULL,
    state TEXT NOT NULL,
    lease_owner TEXT,
    lease_token TEXT,
    lease_expires_at TEXT,
    heartbeat_at TEXT,
    failure_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_version BIGINT NOT NULL DEFAULT 0,
    UNIQUE(run_id, ordinal)
);
CREATE TABLE IF NOT EXISTS ronin_attempt_events (
    attempt_id TEXT NOT NULL REFERENCES ronin_attempts(attempt_id) ON DELETE CASCADE,
    sequence BIGINT NOT NULL,
    event_type TEXT NOT NULL,
    message TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    PRIMARY KEY (attempt_id, sequence)
);
CREATE TABLE IF NOT EXISTS ronin_cell_results (
    run_id TEXT NOT NULL REFERENCES ronin_runs(run_id) ON DELETE CASCADE,
    cell_id TEXT NOT NULL,
    source_digest TEXT NOT NULL,
    execution_identity_digest TEXT NOT NULL,
    state TEXT NOT NULL,
    result_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (run_id, cell_id)
);
CREATE TABLE IF NOT EXISTS ronin_evidence_refs (
    evidence_id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES ronin_runs(run_id) ON DELETE CASCADE,
    cell_id TEXT,
    role TEXT NOT NULL,
    digest_algorithm TEXT,
    digest TEXT,
    media_type TEXT,
    size_bytes BIGINT,
    storage_ref TEXT,
    availability TEXT NOT NULL DEFAULT 'available',
    unavailable_reason TEXT,
    CHECK (availability IN ('available', 'missing', 'tombstoned', 'unavailable')),
    CHECK (
        (availability = 'unavailable'
            AND digest_algorithm IS NULL AND digest IS NULL
            AND size_bytes IS NULL AND storage_ref IS NULL
            AND unavailable_reason IS NOT NULL)
        OR
        (availability <> 'unavailable'
            AND digest_algorithm IS NOT NULL AND digest IS NOT NULL
            AND size_bytes IS NOT NULL AND unavailable_reason IS NULL)
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS ronin_evidence_refs_identity_idx
    ON ronin_evidence_refs(run_id, COALESCE(cell_id, ''), role, digest_algorithm, digest)
    WHERE digest IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ronin_evidence_refs_unavailable_idx
    ON ronin_evidence_refs(run_id, COALESCE(cell_id, ''), role, unavailable_reason)
    WHERE availability = 'unavailable';
CREATE INDEX IF NOT EXISTS ronin_runs_claimable_idx
    ON ronin_runs(state, not_before, run_id);
CREATE INDEX IF NOT EXISTS ronin_attempts_expiry_idx
    ON ronin_attempts(state, lease_expires_at);
CREATE INDEX IF NOT EXISTS ronin_runs_job_idx
    ON ronin_runs(job_id, ordinal);
CREATE INDEX IF NOT EXISTS ronin_attempts_run_idx
    ON ronin_attempts(run_id, ordinal);
CREATE TABLE IF NOT EXISTS ronin_workflows (
    workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) ON DELETE CASCADE,
    workflow_id TEXT NOT NULL,
    definition_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(workspace_id, workflow_id)
);
CREATE TABLE IF NOT EXISTS ronin_schedules (
    workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) ON DELETE CASCADE,
    schedule_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    schedule_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(workspace_id, schedule_id),
    FOREIGN KEY(workspace_id, workflow_id)
        REFERENCES ronin_workflows(workspace_id, workflow_id) ON DELETE CASCADE
);
"""


class PostgresMetadataStore:
    """Shared PostgreSQL adapter for workspace/environment/connection/catalog metadata."""

    def __init__(self, dsn: str, *, application_name: str = "ronin") -> None:
        if not dsn or dsn != dsn.strip():
            raise ValueError("PostgreSQL DSN must be non-empty and trimmed")
        if not application_name or application_name != application_name.strip():
            raise ValueError("application_name must be non-empty and trimmed")
        self._dsn = dsn
        self._application_name = application_name
        self.migrate()

    def _connect(self) -> Any:
        psycopg, dict_row = _psycopg()
        return _connect_bounded(
            self._dsn,
            application_name=self._application_name,
            row_factory=dict_row,
            psycopg_module=psycopg,
        )

    def shares_database_with(self, other: object) -> bool:
        """Return whether another PostgreSQL metadata adapter uses this DSN."""

        return isinstance(other, PostgresMetadataStore) and self._dsn == other._dsn

    def migrate(self) -> None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(_SCHEMA)
                cursor.execute(
                    "ALTER TABLE ronin_projects ADD COLUMN IF NOT EXISTS archived_at TEXT"
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def ready(self) -> bool:
        """Probe PostgreSQL without exposing connection details to callers."""
        try:
            connection = self._connect()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    return cursor.fetchone() is not None
            finally:
                connection.close()
        except Exception:
            return False

    @staticmethod
    def _workspace_from_row(row: dict[str, object]) -> Workspace:
        return Workspace(
            WorkspaceId(str(row["workspace_id"])),
            str(row["name"]),
            None if row["description"] is None else str(row["description"]),
            "archived" if row["archived_at"] is not None else "active",
        )

    @staticmethod
    def _require_active_workspace(cursor: Any, workspace_id: WorkspaceId) -> None:
        cursor.execute(
            "SELECT archived_at FROM ronin_workspaces WHERE workspace_id=%s",
            (str(workspace_id),),
        )
        row = cursor.fetchone()
        if row is None:
            raise WorkspaceNotFound(str(workspace_id))
        if row["archived_at"] is not None:
            raise WorkspaceConflict("cannot mutate metadata in an archived workspace")

    # WorkspaceStore
    def create_workspace(self, workspace: Workspace, *, now: Instant | str) -> Workspace:
        if workspace.archived:
            raise ValueError("new workspace must be active")
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM ronin_workspaces WHERE workspace_id=%s FOR UPDATE",
                    (str(workspace.id),),
                )
                row = cursor.fetchone()
                if row is not None:
                    existing = self._workspace_from_row(row)
                    if existing == workspace:
                        connection.commit()
                        return existing
                    raise WorkspaceConflict(f"workspace id already exists: {workspace.id}")
                cursor.execute(
                    "INSERT INTO ronin_workspaces("
                    "workspace_id,name,description,archived_at,created_at,updated_at) "
                    "VALUES (%s,%s,%s,NULL,%s,%s)",
                    (
                        str(workspace.id),
                        workspace.name,
                        workspace.description,
                        str(current),
                        str(current),
                    ),
                )
            connection.commit()
            return workspace
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_workspace(self, workspace_id: WorkspaceId) -> Workspace | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM ronin_workspaces WHERE workspace_id=%s",
                    (str(workspace_id),),
                )
                row = cursor.fetchone()
                return None if row is None else self._workspace_from_row(row)
        finally:
            connection.close()

    def list_workspaces(self, *, limit: int | None = None) -> tuple[Workspace, ...]:
        if limit is not None and limit < 1:
            raise ValueError("workspace list limit must be positive")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                sql = "SELECT * FROM ronin_workspaces ORDER BY workspace_id"
                if limit is not None:
                    sql += " LIMIT %s"
                    cursor.execute(sql, (limit + 1,))
                else:
                    cursor.execute(sql)
                rows = cursor.fetchall()
                if limit is not None and len(rows) > limit:
                    raise ValueError("workspace inventory exceeded its bound")
                return tuple(self._workspace_from_row(row) for row in rows)
        finally:
            connection.close()

    def update_workspace(self, workspace: Workspace, *, now: Instant | str) -> Workspace:
        current = Instant(now)
        archived_at = str(current) if workspace.archived else None
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE ronin_workspaces SET name=%s,description=%s,archived_at=%s,"
                    "updated_at=%s,"
                    "row_version=row_version+1 WHERE workspace_id=%s",
                    (
                        workspace.name,
                        workspace.description,
                        archived_at,
                        str(current),
                        str(workspace.id),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkspaceNotFound(str(workspace.id))
            connection.commit()
            return workspace
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def register_project(
        self, workspace_id: WorkspaceId, manifest: ProjectManifest, *, now: Instant | str
    ) -> ProjectManifest:
        current = Instant(now)
        payload = manifest.to_json()
        project_id = manifest.project.id
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "SELECT manifest_json FROM ronin_projects "
                    "WHERE workspace_id=%s AND project_id=%s FOR UPDATE",
                    (str(workspace_id), str(project_id)),
                )
                row = cursor.fetchone()
                if row is not None:
                    if row["manifest_json"] == payload:
                        connection.commit()
                        return manifest
                    raise ProjectRegistrationConflict(
                        f"project registration already exists with different intent: {project_id}"
                    )
                cursor.execute(
                    "INSERT INTO ronin_projects("
                    "workspace_id,project_id,manifest_json,created_at,updated_at) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (str(workspace_id), str(project_id), payload, str(current), str(current)),
                )
            connection.commit()
            return manifest
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def replace_project(
        self, workspace_id: WorkspaceId, manifest: ProjectManifest, *, now: Instant | str
    ) -> ProjectManifest:
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "UPDATE ronin_projects SET manifest_json=%s,updated_at=%s, "
                    "row_version=row_version+1 "
                    "WHERE workspace_id=%s AND project_id=%s AND archived_at IS NULL",
                    (manifest.to_json(), str(current), str(workspace_id), str(manifest.project.id)),
                )
                if cursor.rowcount != 1:
                    raise KeyError(f"{workspace_id}/{manifest.project.id}")
            connection.commit()
            return manifest
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_project(
        self, workspace_id: WorkspaceId, project_id: ProjectId
    ) -> ProjectManifest | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT manifest_json FROM ronin_projects "
                    "WHERE workspace_id=%s AND project_id=%s",
                    (str(workspace_id), str(project_id)),
                )
                row = cursor.fetchone()
                return None if row is None else ProjectManifest.from_json(row["manifest_json"])
        finally:
            connection.close()

    def is_project_active(self, workspace_id: WorkspaceId, project_id: ProjectId) -> bool:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM ronin_projects "
                    "WHERE workspace_id=%s AND project_id=%s AND archived_at IS NULL",
                    (str(workspace_id), str(project_id)),
                )
                return cursor.fetchone() is not None
        finally:
            connection.close()

    def list_projects(self, workspace_id: WorkspaceId) -> tuple[ProjectManifest, ...]:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT manifest_json FROM ronin_projects "
                    "WHERE workspace_id=%s AND archived_at IS NULL ORDER BY project_id",
                    (str(workspace_id),),
                )
                return tuple(
                    ProjectManifest.from_json(row["manifest_json"]) for row in cursor.fetchall()
                )
        finally:
            connection.close()

    def archive_project(
        self,
        workspace_id: WorkspaceId,
        project_id: ProjectId,
        *,
        now: Instant | str,
        idempotency_key: str | None = None,
    ) -> bool:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                if idempotency_key is not None:
                    if not idempotency_key.strip():
                        raise ValueError("idempotency_key is required")
                    cursor.execute(
                        "SELECT project_id FROM ronin_project_archive_idempotency "
                        "WHERE workspace_id=%s AND idempotency_key=%s FOR UPDATE",
                        (str(workspace_id), idempotency_key),
                    )
                    receipt = cursor.fetchone()
                    if receipt is not None:
                        if receipt["project_id"] != str(project_id):
                            raise ValueError("idempotency key belongs to another project")
                        connection.commit()
                        return False
                current = str(Instant(now))
                cursor.execute(
                    "UPDATE ronin_projects SET archived_at=%s,updated_at=%s,"
                    "row_version=row_version+1 "
                    "WHERE workspace_id=%s AND project_id=%s AND archived_at IS NULL",
                    (current, current, str(workspace_id), str(project_id)),
                )
                archived = bool(cursor.rowcount == 1)
                if idempotency_key is not None:
                    cursor.execute(
                        "INSERT INTO ronin_project_archive_idempotency "
                        "(workspace_id,idempotency_key,project_id,created_at) VALUES (%s,%s,%s,%s)",
                        (str(workspace_id), idempotency_key, str(project_id), current),
                    )
            connection.commit()
            return archived
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def unregister_project(self, workspace_id: WorkspaceId, project_id: ProjectId) -> bool:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "DELETE FROM ronin_projects "
                    "WHERE workspace_id=%s AND project_id=%s AND archived_at IS NULL",
                    (str(workspace_id), str(project_id)),
                )
                deleted = bool(cursor.rowcount == 1)
            connection.commit()
            return deleted
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    # EnvironmentStore
    def put_environment(
        self,
        workspace_id: WorkspaceId,
        environment: EnvironmentDefinition,
        *,
        now: Instant | str,
    ) -> EnvironmentDefinition:
        current = Instant(now)
        payload = environment.to_json()
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "INSERT INTO ronin_environments("
                    "workspace_id,environment_id,definition_json,created_at,updated_at) "
                    "VALUES (%s,%s,%s,%s,%s) "
                    "ON CONFLICT(workspace_id,environment_id) DO UPDATE SET "
                    "definition_json=EXCLUDED.definition_json,updated_at=EXCLUDED.updated_at,"
                    "row_version=ronin_environments.row_version+1",
                    (str(workspace_id), str(environment.id), payload, str(current), str(current)),
                )
            connection.commit()
            return environment
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_environment(
        self, workspace_id: WorkspaceId, environment_id: EnvironmentId
    ) -> EnvironmentDefinition | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT definition_json FROM ronin_environments "
                    "WHERE workspace_id=%s AND environment_id=%s",
                    (str(workspace_id), str(environment_id)),
                )
                row = cursor.fetchone()
                return (
                    None if row is None else EnvironmentDefinition.from_json(row["definition_json"])
                )
        finally:
            connection.close()

    def list_environments(self, workspace_id: WorkspaceId) -> tuple[EnvironmentDefinition, ...]:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT definition_json FROM ronin_environments "
                    "WHERE workspace_id=%s ORDER BY environment_id",
                    (str(workspace_id),),
                )
                return tuple(
                    EnvironmentDefinition.from_json(row["definition_json"])
                    for row in cursor.fetchall()
                )
        finally:
            connection.close()

    def put_project_bindings(
        self,
        workspace_id: WorkspaceId,
        bindings: ProjectEnvironmentBindings,
        *,
        now: Instant | str,
    ) -> ProjectEnvironmentBindings:
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "SELECT archived_at FROM ronin_projects "
                    "WHERE workspace_id=%s AND project_id=%s",
                    (str(workspace_id), str(bindings.project_id)),
                )
                project = cursor.fetchone()
                if project is None:
                    raise KeyError(f"project not registered: {bindings.project_id}")
                if project["archived_at"] is not None:
                    raise EnvironmentConflict("cannot bind an archived project")
                cursor.execute(
                    "SELECT definition_json FROM ronin_environments "
                    "WHERE workspace_id=%s AND environment_id=%s",
                    (str(workspace_id), str(bindings.environment_id)),
                )
                row = cursor.fetchone()
                if row is None:
                    raise EnvironmentNotFound(str(bindings.environment_id))
                if EnvironmentDefinition.from_json(row["definition_json"]).disabled:
                    raise EnvironmentConflict("cannot bind a project to a disabled environment")
                cursor.execute(
                    "INSERT INTO ronin_project_environment_bindings("
                    "workspace_id,project_id,environment_id,bindings_json,created_at,updated_at) "
                    "VALUES (%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT(workspace_id,project_id,environment_id) DO UPDATE SET "
                    "bindings_json=EXCLUDED.bindings_json,updated_at=EXCLUDED.updated_at,"
                    "row_version=ronin_project_environment_bindings.row_version+1",
                    (
                        str(workspace_id),
                        str(bindings.project_id),
                        str(bindings.environment_id),
                        bindings.to_json(),
                        str(current),
                        str(current),
                    ),
                )
            connection.commit()
            return bindings
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_project_bindings(
        self,
        workspace_id: WorkspaceId,
        project_id: ProjectId,
        environment_id: EnvironmentId,
    ) -> ProjectEnvironmentBindings | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT bindings_json FROM ronin_project_environment_bindings "
                    "WHERE workspace_id=%s AND project_id=%s AND environment_id=%s",
                    (str(workspace_id), str(project_id), str(environment_id)),
                )
                row = cursor.fetchone()
                return (
                    None
                    if row is None
                    else ProjectEnvironmentBindings.from_json(row["bindings_json"])
                )
        finally:
            connection.close()

    # ConnectionStore
    def create_connection(
        self, workspace_id: WorkspaceId, definition: ConnectionDefinition, *, now: Instant | str
    ) -> ConnectionDefinition:
        current = Instant(now)
        payload = definition.to_json()
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "SELECT definition_json FROM ronin_connections "
                    "WHERE workspace_id=%s AND connection_id=%s FOR UPDATE",
                    (str(workspace_id), str(definition.id)),
                )
                row = cursor.fetchone()
                if row is not None:
                    if row["definition_json"] == payload:
                        connection.commit()
                        return definition
                    raise ConnectionConflict(f"connection id already exists: {definition.id}")
                cursor.execute(
                    "INSERT INTO ronin_connections("
                    "workspace_id,connection_id,definition_json,created_at,updated_at) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (str(workspace_id), str(definition.id), payload, str(current), str(current)),
                )
            connection.commit()
            return definition
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def replace_connection(
        self, workspace_id: WorkspaceId, definition: ConnectionDefinition, *, now: Instant | str
    ) -> ConnectionDefinition:
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "UPDATE ronin_connections SET definition_json=%s,updated_at=%s, "
                    "row_version=row_version+1 "
                    "WHERE workspace_id=%s AND connection_id=%s",
                    (definition.to_json(), str(current), str(workspace_id), str(definition.id)),
                )
                if cursor.rowcount != 1:
                    raise ConnectionNotFound(str(definition.id))
            connection.commit()
            return definition
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_connection(
        self, workspace_id: WorkspaceId, connection_id: ConnectionId
    ) -> ConnectionDefinition | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT definition_json FROM ronin_connections "
                    "WHERE workspace_id=%s AND connection_id=%s",
                    (str(workspace_id), str(connection_id)),
                )
                row = cursor.fetchone()
                return (
                    None if row is None else ConnectionDefinition.from_json(row["definition_json"])
                )
        finally:
            connection.close()

    def list_connections(self, workspace_id: WorkspaceId) -> tuple[ConnectionDefinition, ...]:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT definition_json FROM ronin_connections "
                    "WHERE workspace_id=%s ORDER BY connection_id",
                    (str(workspace_id),),
                )
                return tuple(
                    ConnectionDefinition.from_json(row["definition_json"])
                    for row in cursor.fetchall()
                )
        finally:
            connection.close()

    def delete_connection(self, workspace_id: WorkspaceId, connection_id: ConnectionId) -> bool:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "DELETE FROM ronin_connections WHERE workspace_id=%s AND connection_id=%s",
                    (str(workspace_id), str(connection_id)),
                )
                deleted = bool(cursor.rowcount == 1)
            connection.commit()
            return deleted
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    # CatalogStore
    def create_asset(
        self, workspace_id: WorkspaceId, asset: CatalogAsset, *, now: Instant | str
    ) -> CatalogAsset:
        current = Instant(now)
        payload = asset.to_json()
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "SELECT definition_json FROM ronin_catalog_assets "
                    "WHERE workspace_id=%s AND asset_id=%s FOR UPDATE",
                    (str(workspace_id), str(asset.id)),
                )
                row = cursor.fetchone()
                if row is not None:
                    if row["definition_json"] == payload:
                        connection.commit()
                        return asset
                    raise CatalogConflict(f"catalog asset id already exists: {asset.id}")
                cursor.execute(
                    "INSERT INTO ronin_catalog_assets("
                    "workspace_id,asset_id,definition_json,created_at,updated_at) "
                    "VALUES (%s,%s,%s,%s,%s)",
                    (str(workspace_id), str(asset.id), payload, str(current), str(current)),
                )
            connection.commit()
            return asset
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def replace_asset(
        self, workspace_id: WorkspaceId, asset: CatalogAsset, *, now: Instant | str
    ) -> CatalogAsset:
        current = Instant(now)
        payload = asset.to_json()
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "SELECT definition_json FROM ronin_catalog_assets "
                    "WHERE workspace_id=%s AND asset_id=%s FOR UPDATE",
                    (str(workspace_id), str(asset.id)),
                )
                row = cursor.fetchone()
                if row is None:
                    raise CatalogAssetNotFound(str(asset.id))
                if row["definition_json"] == payload:
                    connection.commit()
                    return asset
                cursor.execute(
                    "UPDATE ronin_catalog_assets SET definition_json=%s,updated_at=%s, "
                    "row_version=row_version+1 "
                    "WHERE workspace_id=%s AND asset_id=%s",
                    (payload, str(current), str(workspace_id), str(asset.id)),
                )
                if cursor.rowcount != 1:
                    raise CatalogAssetNotFound(str(asset.id))
            connection.commit()
            return asset
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_asset(self, workspace_id: WorkspaceId, asset_id: AssetId) -> CatalogAsset | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT definition_json FROM ronin_catalog_assets "
                    "WHERE workspace_id=%s AND asset_id=%s",
                    (str(workspace_id), str(asset_id)),
                )
                row = cursor.fetchone()
                return None if row is None else CatalogAsset.from_json(row["definition_json"])
        finally:
            connection.close()

    def _put_versioned_catalog_metadata(
        self,
        workspace_id: WorkspaceId,
        asset_id: AssetId,
        metadata: SensitivityMetadata | OwnershipMetadata,
        *,
        kind: str,
        now: Instant | str,
    ) -> None:
        statements = _VERSIONED_CATALOG_METADATA_SQL.get(kind)
        if statements is None:
            raise ValueError("unsupported catalog metadata table")
        current = Instant(now)
        payload = metadata.to_json()
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "SELECT 1 FROM ronin_catalog_assets "
                    "WHERE workspace_id=%s AND asset_id=%s FOR UPDATE",
                    (str(workspace_id), str(asset_id)),
                )
                if cursor.fetchone() is None:
                    raise CatalogAssetNotFound(str(asset_id))
                cursor.execute(
                    statements["existing"],
                    (str(workspace_id), str(asset_id), metadata.version),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    if existing["metadata_json"] != payload:
                        raise CatalogConflict(
                            f"{kind} version already exists with different metadata"
                        )
                    connection.commit()
                    return
                cursor.execute(
                    statements["insert"],
                    (str(workspace_id), str(asset_id), metadata.version, payload, str(current)),
                )
                if cursor.rowcount == 0:
                    cursor.execute(
                        statements["version"],
                        (str(workspace_id), str(asset_id), metadata.version),
                    )
                    raced = cursor.fetchone()
                    if raced is None or raced["metadata_json"] != payload:
                        raise CatalogConflict(
                            f"{kind} version already exists with different metadata"
                        )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _get_versioned_catalog_metadata_json(
        self,
        workspace_id: WorkspaceId,
        asset_id: AssetId,
        *,
        kind: str,
        version: int | None,
    ) -> str | None:
        statements = _VERSIONED_CATALOG_METADATA_SQL.get(kind)
        if statements is None:
            raise ValueError("unsupported catalog metadata table")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                if version is None:
                    cursor.execute(statements["latest"], (str(workspace_id), str(asset_id)))
                else:
                    cursor.execute(
                        statements["version"],
                        (str(workspace_id), str(asset_id), version),
                    )
                row = cursor.fetchone()
                return None if row is None else str(row["metadata_json"])
        finally:
            connection.close()

    def _list_versioned_catalog_metadata_json(
        self, workspace_id: WorkspaceId, asset_id: AssetId, *, kind: str
    ) -> tuple[str, ...]:
        statements = _VERSIONED_CATALOG_METADATA_SQL.get(kind)
        if statements is None:
            raise ValueError("unsupported catalog metadata table")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(statements["list"], (str(workspace_id), str(asset_id)))
                return tuple(str(row["metadata_json"]) for row in cursor.fetchall())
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
        self._put_versioned_catalog_metadata(
            workspace_id,
            asset_id,
            metadata,
            kind="sensitivity",
            now=now,
        )
        return metadata

    def get_sensitivity(
        self, workspace_id: WorkspaceId, asset_id: AssetId, *, version: int | None = None
    ) -> SensitivityMetadata | None:
        payload = self._get_versioned_catalog_metadata_json(
            workspace_id,
            asset_id,
            kind="sensitivity",
            version=version,
        )
        return None if payload is None else SensitivityMetadata.from_json(payload)

    def list_sensitivity_versions(
        self, workspace_id: WorkspaceId, asset_id: AssetId
    ) -> tuple[SensitivityMetadata, ...]:
        return tuple(
            SensitivityMetadata.from_json(payload)
            for payload in self._list_versioned_catalog_metadata_json(
                workspace_id, asset_id, kind="sensitivity"
            )
        )

    def put_ownership(
        self,
        workspace_id: WorkspaceId,
        asset_id: AssetId,
        metadata: OwnershipMetadata,
        *,
        now: Instant | str,
    ) -> OwnershipMetadata:
        self._put_versioned_catalog_metadata(
            workspace_id,
            asset_id,
            metadata,
            kind="ownership",
            now=now,
        )
        return metadata

    def get_ownership(
        self, workspace_id: WorkspaceId, asset_id: AssetId, *, version: int | None = None
    ) -> OwnershipMetadata | None:
        payload = self._get_versioned_catalog_metadata_json(
            workspace_id,
            asset_id,
            kind="ownership",
            version=version,
        )
        return None if payload is None else OwnershipMetadata.from_json(payload)

    def list_ownership_versions(
        self, workspace_id: WorkspaceId, asset_id: AssetId
    ) -> tuple[OwnershipMetadata, ...]:
        return tuple(
            OwnershipMetadata.from_json(payload)
            for payload in self._list_versioned_catalog_metadata_json(
                workspace_id, asset_id, kind="ownership"
            )
        )

    def list_assets(
        self, workspace_id: WorkspaceId, *, limit: int | None = None
    ) -> tuple[CatalogAsset, ...]:
        if limit is not None and limit < 1:
            raise ValueError("catalog list limit must be positive")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                sql = (
                    "SELECT definition_json FROM ronin_catalog_assets "
                    "WHERE workspace_id=%s ORDER BY asset_id"
                )
                if limit is not None:
                    sql += " LIMIT %s"
                    cursor.execute(sql, (str(workspace_id), limit + 1))
                else:
                    cursor.execute(sql, (str(workspace_id),))
                rows = cursor.fetchall()
                if limit is not None and len(rows) > limit:
                    raise ValueError("catalog asset inventory exceeded its bound")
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
        db_cursor = connection.cursor(name="ronin_catalog_assets_page")
        try:
            db_cursor.execute(
                "SELECT asset_id,definition_json FROM ronin_catalog_assets "
                "WHERE workspace_id=%s AND asset_id>%s ORDER BY asset_id",
                (str(workspace_id), after_asset_id),
            )
            while len(matches) <= limit:
                rows = db_cursor.fetchmany(128)
                if not rows:
                    break
                for row in rows:
                    asset = CatalogAsset.from_json(row["definition_json"])
                    if query:
                        haystack = " ".join(
                            (
                                str(asset.id),
                                asset.kind,
                                asset.name,
                                *asset.tags,
                                *asset.classifications,
                            )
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
            db_cursor.close()
            connection.rollback()
            connection.close()

    def healthcheck(self) -> bool:
        """Verify connectivity and transaction usability without mutating data."""
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                row = cursor.fetchone()
            connection.rollback()
            return bool(row is not None and str(row[0]) == "1")
        except Exception:
            connection.rollback()
            raise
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
        cursor = connection.cursor(name="ronin_catalog_asset_search")
        try:
            cursor.execute(
                "SELECT definition_json FROM ronin_catalog_assets "
                "WHERE workspace_id=%s ORDER BY asset_id",
                (str(workspace_id),),
            )
            while len(matches) < limit:
                rows = cursor.fetchmany(128)
                if not rows:
                    break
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
            cursor.close()
            connection.rollback()
            connection.close()

    def put_revision(
        self, workspace_id: WorkspaceId, revision: AssetRevision, *, now: Instant | str
    ) -> AssetRevision:
        current = Instant(now)
        payload = revision.to_json()
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "SELECT 1 FROM ronin_catalog_assets WHERE workspace_id=%s AND asset_id=%s",
                    (str(workspace_id), str(revision.ref.asset_id)),
                )
                if cursor.fetchone() is None:
                    raise CatalogAssetNotFound(str(revision.ref.asset_id))
                cursor.execute(
                    "SELECT revision_json FROM ronin_catalog_revisions "
                    "WHERE workspace_id=%s AND asset_id=%s AND version=%s FOR UPDATE",
                    (str(workspace_id), str(revision.ref.asset_id), str(revision.ref.version)),
                )
                row = cursor.fetchone()
                if row is not None and row["revision_json"] != payload:
                    raise CatalogConflict(
                        "asset revision identity already exists with different metadata"
                    )
                if row is None:
                    cursor.execute(
                        "INSERT INTO ronin_catalog_revisions("
                        "workspace_id,asset_id,version,revision_json,created_at) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (
                            str(workspace_id),
                            str(revision.ref.asset_id),
                            str(revision.ref.version),
                            payload,
                            str(current),
                        ),
                    )
            connection.commit()
            return revision
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_revision(self, workspace_id: WorkspaceId, ref: AssetRef) -> AssetRevision | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT revision_json FROM ronin_catalog_revisions "
                    "WHERE workspace_id=%s AND asset_id=%s AND version=%s",
                    (str(workspace_id), str(ref.asset_id), str(ref.version)),
                )
                row = cursor.fetchone()
                return None if row is None else AssetRevision.from_json(row["revision_json"])
        finally:
            connection.close()

    def get_latest_revision(
        self, workspace_id: WorkspaceId, asset_id: AssetId
    ) -> AssetRevision | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT revision_json FROM ronin_catalog_revisions "
                    "WHERE workspace_id=%s AND asset_id=%s ORDER BY version DESC LIMIT 1",
                    (str(workspace_id), str(asset_id)),
                )
                row = cursor.fetchone()
                return None if row is None else AssetRevision.from_json(row["revision_json"])
        finally:
            connection.close()

    def list_revisions(
        self, workspace_id: WorkspaceId, asset_id: AssetId, *, limit: int | None = None
    ) -> tuple[AssetRevision, ...]:
        if limit is not None and limit < 1:
            raise ValueError("catalog revision list limit must be positive")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                sql = (
                    "SELECT revision_json FROM ronin_catalog_revisions "
                    "WHERE workspace_id=%s AND asset_id=%s ORDER BY version"
                )
                if limit is not None:
                    sql += " LIMIT %s"
                    cursor.execute(sql, (str(workspace_id), str(asset_id), limit + 1))
                else:
                    cursor.execute(sql, (str(workspace_id), str(asset_id)))
                rows = cursor.fetchall()
                if limit is not None and len(rows) > limit:
                    raise ValueError("catalog revision inventory exceeded its bound")
                return tuple(AssetRevision.from_json(row["revision_json"]) for row in rows)
        finally:
            connection.close()

    def put_lineage(
        self, workspace_id: WorkspaceId, edge: LineageEdge, *, now: Instant | str
    ) -> LineageEdge:
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                for ref in (edge.source, edge.target):
                    cursor.execute(
                        "SELECT 1 FROM ronin_catalog_revisions "
                        "WHERE workspace_id=%s AND asset_id=%s AND version=%s",
                        (str(workspace_id), str(ref.asset_id), str(ref.version)),
                    )
                    if cursor.fetchone() is None:
                        raise CatalogAssetNotFound(f"{ref.asset_id}@{ref.version}")
                cursor.execute(
                    "SELECT edge_json FROM ronin_lineage_edges "
                    "WHERE workspace_id=%s AND edge_digest=%s FOR UPDATE",
                    (str(workspace_id), edge.digest),
                )
                row = cursor.fetchone()
                if row is not None and row["edge_json"] != edge.to_json():
                    raise CatalogConflict("lineage digest exists with different edge content")
                if row is None:
                    cursor.execute(
                        "INSERT INTO ronin_lineage_edges("
                        "workspace_id,edge_digest,source_asset_id,source_version,"
                        "target_asset_id,target_version,edge_json,created_at) "
                        "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                        (
                            str(workspace_id),
                            edge.digest,
                            str(edge.source.asset_id),
                            str(edge.source.version),
                            str(edge.target.asset_id),
                            str(edge.target.version),
                            edge.to_json(),
                            str(current),
                        ),
                    )
            connection.commit()
            return edge
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def commit_multi_object_import(
        self,
        workspace_id: WorkspaceId,
        connections: tuple[ConnectionDefinition, ...],
        projects: tuple[ProjectManifest, ...],
        bindings: tuple[ProjectEnvironmentBindings, ...],
        *,
        now: Instant | str,
    ) -> MultiObjectBundleImportCommit:
        """Atomically apply project, connection and environment binding metadata."""

        connection_ids = [item.id for item in connections]
        project_ids = [item.project.id for item in projects]
        binding_keys = [(item.project_id, item.environment_id) for item in bindings]
        if len(connection_ids) != len(set(connection_ids)):
            raise ValueError("multi-object import connections must have unique ids")
        if len(project_ids) != len(set(project_ids)):
            raise ValueError("multi-object import projects must have unique ids")
        if len(binding_keys) != len(set(binding_keys)):
            raise ValueError("multi-object import bindings must be unique by project/environment")
        if any(item.project_id not in set(project_ids) for item in bindings):
            raise ValueError("multi-object import bindings must target staged projects")

        current = Instant(now)
        connection = self._connect()
        connections_created = projects_created = bindings_created = 0
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                for definition in sorted(connections, key=lambda item: str(item.id)):
                    payload = definition.to_json()
                    cursor.execute(
                        "SELECT definition_json FROM ronin_connections "
                        "WHERE workspace_id=%s AND connection_id=%s FOR UPDATE",
                        (str(workspace_id), str(definition.id)),
                    )
                    row = cursor.fetchone()
                    if row is not None and row["definition_json"] != payload:
                        raise MultiObjectBundleImportConflict(
                            f"connection id already exists with different content: {definition.id}"
                        )
                    if row is None:
                        cursor.execute(
                            "INSERT INTO ronin_connections("
                            "workspace_id,connection_id,definition_json,created_at,updated_at) "
                            "VALUES (%s,%s,%s,%s,%s)",
                            (
                                str(workspace_id),
                                str(definition.id),
                                payload,
                                str(current),
                                str(current),
                            ),
                        )
                        connections_created += 1
                for manifest in sorted(projects, key=lambda item: str(item.project.id)):
                    project_id = manifest.project.id
                    payload = manifest.to_json()
                    cursor.execute(
                        "SELECT manifest_json FROM ronin_projects "
                        "WHERE workspace_id=%s AND project_id=%s FOR UPDATE",
                        (str(workspace_id), str(project_id)),
                    )
                    row = cursor.fetchone()
                    if row is not None and row["manifest_json"] != payload:
                        raise MultiObjectBundleImportConflict(
                            f"project id already exists with different content: {project_id}"
                        )
                    if row is None:
                        cursor.execute(
                            "INSERT INTO ronin_projects("
                            "workspace_id,project_id,manifest_json,created_at,updated_at) "
                            "VALUES (%s,%s,%s,%s,%s)",
                            (
                                str(workspace_id),
                                str(project_id),
                                payload,
                                str(current),
                                str(current),
                            ),
                        )
                        projects_created += 1
                for item in sorted(
                    bindings, key=lambda value: (str(value.project_id), str(value.environment_id))
                ):
                    cursor.execute(
                        "SELECT definition_json FROM ronin_environments "
                        "WHERE workspace_id=%s AND environment_id=%s",
                        (str(workspace_id), str(item.environment_id)),
                    )
                    row = cursor.fetchone()
                    if row is None:
                        raise MultiObjectBundleImportConflict(
                            f"target environment does not exist: {item.environment_id}"
                        )
                    if EnvironmentDefinition.from_json(row["definition_json"]).disabled:
                        raise MultiObjectBundleImportConflict(
                            f"target environment is disabled: {item.environment_id}"
                        )
                    payload = item.to_json()
                    cursor.execute(
                        "SELECT bindings_json FROM ronin_project_environment_bindings "
                        "WHERE workspace_id=%s AND project_id=%s AND environment_id=%s FOR UPDATE",
                        (str(workspace_id), str(item.project_id), str(item.environment_id)),
                    )
                    row = cursor.fetchone()
                    if row is not None and row["bindings_json"] != payload:
                        raise MultiObjectBundleImportConflict(
                            "target environment already has different project bindings"
                        )
                    if row is None:
                        cursor.execute(
                            "INSERT INTO ronin_project_environment_bindings("
                            "workspace_id,project_id,environment_id,bindings_json,"
                            "created_at,updated_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s)",
                            (
                                str(workspace_id),
                                str(item.project_id),
                                str(item.environment_id),
                                payload,
                                str(current),
                                str(current),
                            ),
                        )
                        bindings_created += 1
            connection.commit()
            return MultiObjectBundleImportCommit(
                connections_created, projects_created, bindings_created
            )
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def commit_catalog_import(
        self,
        workspace_id: WorkspaceId,
        assets: tuple[CatalogAsset, ...],
        revisions: tuple[AssetRevision, ...],
        lineage: tuple[LineageEdge, ...],
        *,
        now: Instant | str,
    ) -> CatalogBundleImportCommit:
        """Atomically apply a verified catalog Bundle subgraph."""

        current = Instant(now)
        connection = self._connect()
        assets_created = revisions_created = lineage_created = 0
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                for asset in assets:
                    payload = asset.to_json()
                    cursor.execute(
                        "SELECT definition_json FROM ronin_catalog_assets "
                        "WHERE workspace_id=%s AND asset_id=%s FOR UPDATE",
                        (str(workspace_id), str(asset.id)),
                    )
                    row = cursor.fetchone()
                    if row is not None and row["definition_json"] != payload:
                        raise CatalogBundleImportConflict(
                            f"catalog asset conflicts with existing id: {asset.id}"
                        )
                    if row is None:
                        cursor.execute(
                            "INSERT INTO ronin_catalog_assets("
                            "workspace_id,asset_id,definition_json,created_at,updated_at) "
                            "VALUES (%s,%s,%s,%s,%s)",
                            (str(workspace_id), str(asset.id), payload, str(current), str(current)),
                        )
                        assets_created += 1
                for revision in revisions:
                    cursor.execute(
                        "SELECT 1 FROM ronin_catalog_assets WHERE workspace_id=%s AND asset_id=%s",
                        (str(workspace_id), str(revision.ref.asset_id)),
                    )
                    if cursor.fetchone() is None:
                        raise CatalogBundleImportConflict(
                            f"catalog revision references missing asset: {revision.ref.asset_id}"
                        )
                    payload = revision.to_json()
                    cursor.execute(
                        "SELECT revision_json FROM ronin_catalog_revisions "
                        "WHERE workspace_id=%s AND asset_id=%s AND version=%s FOR UPDATE",
                        (str(workspace_id), str(revision.ref.asset_id), str(revision.ref.version)),
                    )
                    row = cursor.fetchone()
                    if row is not None and row["revision_json"] != payload:
                        raise CatalogBundleImportConflict(
                            "catalog revision conflicts with existing identity"
                        )
                    if row is None:
                        cursor.execute(
                            "INSERT INTO ronin_catalog_revisions("
                            "workspace_id,asset_id,version,revision_json,created_at) "
                            "VALUES (%s,%s,%s,%s,%s)",
                            (
                                str(workspace_id),
                                str(revision.ref.asset_id),
                                str(revision.ref.version),
                                payload,
                                str(current),
                            ),
                        )
                        revisions_created += 1
                for edge in lineage:
                    for ref in (edge.source, edge.target):
                        cursor.execute(
                            "SELECT 1 FROM ronin_catalog_revisions "
                            "WHERE workspace_id=%s AND asset_id=%s AND version=%s",
                            (str(workspace_id), str(ref.asset_id), str(ref.version)),
                        )
                        if cursor.fetchone() is None:
                            raise CatalogBundleImportConflict(
                                f"lineage references missing revision: {ref.asset_id}@{ref.version}"
                            )
                    payload = edge.to_json()
                    cursor.execute(
                        "SELECT edge_json FROM ronin_lineage_edges "
                        "WHERE workspace_id=%s AND edge_digest=%s FOR UPDATE",
                        (str(workspace_id), edge.digest),
                    )
                    row = cursor.fetchone()
                    if row is not None and row["edge_json"] != payload:
                        raise CatalogBundleImportConflict(
                            "lineage digest conflicts with existing content"
                        )
                    if row is None:
                        cursor.execute(
                            "INSERT INTO ronin_lineage_edges("
                            "workspace_id,edge_digest,source_asset_id,source_version,"
                            "target_asset_id,target_version,edge_json,created_at) "
                            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                            (
                                str(workspace_id),
                                edge.digest,
                                str(edge.source.asset_id),
                                str(edge.source.version),
                                str(edge.target.asset_id),
                                str(edge.target.version),
                                payload,
                                str(current),
                            ),
                        )
                        lineage_created += 1
            connection.commit()
            return CatalogBundleImportCommit(assets_created, revisions_created, lineage_created)
        except Exception:
            connection.rollback()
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
                "SELECT edge_json FROM ronin_lineage_edges WHERE workspace_id=%s "
                "AND target_asset_id=%s AND target_version=%s ORDER BY edge_digest LIMIT %s"
            )
        else:
            query = (
                "SELECT edge_json FROM ronin_lineage_edges WHERE workspace_id=%s "
                "AND source_asset_id=%s AND source_version=%s ORDER BY edge_digest LIMIT %s"
            )
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    query,
                    (str(workspace_id), str(ref.asset_id), str(ref.version), limit + 1),
                )
                rows = cursor.fetchall()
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
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT edge_json FROM ronin_lineage_edges WHERE workspace_id=%s "
                    "AND source_asset_id=%s AND source_version=%s "
                    "AND (edge_json::jsonb ->> 'execution_ref')=%s "
                    "ORDER BY edge_digest LIMIT %s",
                    (
                        str(workspace_id),
                        str(ref.asset_id),
                        str(ref.version),
                        execution_ref,
                        limit,
                    ),
                )
                return tuple(LineageEdge.from_json(row["edge_json"]) for row in cursor.fetchall())
        finally:
            connection.close()

    def list_lineage(
        self, workspace_id: WorkspaceId, *, limit: int = 1000
    ) -> tuple[LineageEdge, ...]:
        if limit < 1 or limit > 10_000:
            raise ValueError("lineage limit must be between 1 and 10000")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT edge_json FROM ronin_lineage_edges WHERE workspace_id=%s "
                    "ORDER BY edge_digest LIMIT %s",
                    (str(workspace_id), limit),
                )
                return tuple(LineageEdge.from_json(row["edge_json"]) for row in cursor.fetchall())
        finally:
            connection.close()


__all__ = ("PostgresDependencyError", "PostgresMetadataStore")
