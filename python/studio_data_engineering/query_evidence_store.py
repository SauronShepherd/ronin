"""Durable references for Data Engineering QueryFlux evidence artifacts."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from studio_storage import ArtifactRef
from studio_storage.postgres_core import _psycopg
from studio_storage.sqlite import open_database

_LEGACY_WORKSPACE = "__legacy_unscoped__"


class SqliteQueryEvidenceReferenceStore:
    """Persist query evidence references in the local composed profile."""

    def __init__(self, path: Path) -> None:
        self._path = path
        connection = open_database(path)
        try:
            self._migrate(connection)
        finally:
            connection.close()

    def _connect(self) -> sqlite3.Connection:
        return open_database(self._path)

    @staticmethod
    def _migrate(connection: sqlite3.Connection) -> None:
        connection.execute(
            "CREATE TABLE IF NOT EXISTS de_query_evidence_refs_v2 ("
            "workspace_id TEXT NOT NULL, project_id TEXT NOT NULL,"
            "run_id TEXT NOT NULL, attempt_id TEXT NOT NULL,"
            "storage_ref TEXT NOT NULL, digest TEXT NOT NULL,"
            "PRIMARY KEY(workspace_id,project_id,run_id,attempt_id))"
        )
        legacy = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            ("de_query_evidence_refs",),
        ).fetchone()
        if legacy is None:
            return
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(de_query_evidence_refs)").fetchall()
        }
        if "workspace_id" in columns:
            connection.execute(
                "INSERT OR IGNORE INTO de_query_evidence_refs_v2 "
                "(workspace_id,project_id,run_id,attempt_id,storage_ref,digest) "
                "SELECT workspace_id,project_id,run_id,attempt_id,storage_ref,digest "
                "FROM de_query_evidence_refs"
            )
        else:
            # Existing references cannot be safely assigned to a workspace.
            # Keep them discoverable for retention, but make them unavailable to
            # workspace-scoped result reads until a new scoped reference exists.
            connection.execute(
                "INSERT OR IGNORE INTO de_query_evidence_refs_v2 "
                "(workspace_id,project_id,run_id,attempt_id,storage_ref,digest) "
                "SELECT ?,project_id,run_id,attempt_id,storage_ref,digest "
                "FROM de_query_evidence_refs",
                (_LEGACY_WORKSPACE,),
            )

    def record(
        self,
        *,
        workspace_id: str,
        project_id: str,
        run_id: str,
        attempt_id: str,
        artifact: ArtifactRef,
    ) -> None:
        _validate_identity(workspace_id, project_id, run_id, attempt_id)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT OR IGNORE INTO de_query_evidence_refs_v2 "
                "(workspace_id,project_id,run_id,attempt_id,storage_ref,digest) "
                "VALUES (?,?,?,?,?,?)",
                (
                    workspace_id,
                    project_id,
                    run_id,
                    attempt_id,
                    artifact.storage_ref,
                    artifact.digest,
                ),
            )
            row = connection.execute(
                "SELECT storage_ref,digest FROM de_query_evidence_refs_v2 "
                "WHERE workspace_id=? AND project_id=? AND run_id=? AND attempt_id=?",
                (workspace_id, project_id, run_id, attempt_id),
            ).fetchone()
            if (
                row is None
                or row["storage_ref"] != artifact.storage_ref
                or row["digest"] != artifact.digest
            ):
                raise ValueError("QueryFlux attempt already has a different evidence artifact")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_evidence_reference(
        self, *, workspace_id: str, project_id: str, run_id: str, attempt_id: str
    ) -> dict[str, str] | None:
        _validate_identity(workspace_id, project_id, run_id, attempt_id)
        connection = self._connect()
        try:
            row = connection.execute(
                "SELECT storage_ref,digest FROM de_query_evidence_refs_v2 "
                "WHERE workspace_id=? AND project_id=? AND run_id=? AND attempt_id=?",
                (workspace_id, project_id, run_id, attempt_id),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            return None
        return {
            "workspace_id": workspace_id,
            "project_id": project_id,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "storage_ref": str(row["storage_ref"]),
            "digest": str(row["digest"]),
        }

    def list_evidence_references(
        self, *, max_references: int = 10_000
    ) -> tuple[dict[str, object], ...]:
        if (
            isinstance(max_references, bool)
            or not isinstance(max_references, int)
            or max_references < 1
            or max_references > 100_000
        ):
            raise ValueError("QueryFlux evidence reference bound must be between 1 and 100000")
        connection = self._connect()
        try:
            rows = connection.execute(
                "SELECT workspace_id,project_id,run_id,attempt_id,storage_ref,digest "
                "FROM de_query_evidence_refs_v2 "
                "ORDER BY workspace_id,project_id,run_id,attempt_id LIMIT ?",
                (max_references + 1,),
            ).fetchall()
        finally:
            connection.close()
        if len(rows) > max_references:
            raise ValueError("QueryFlux evidence reference inventory exceeded its bound")
        return tuple(dict(row) for row in rows)


class PostgresQueryEvidenceReferenceStore:
    """Persist query evidence references in the shared PostgreSQL profile."""

    def __init__(self, dsn: str, *, application_name: str = "ronin-de-query-evidence") -> None:
        if not dsn or dsn != dsn.strip():
            raise ValueError("PostgreSQL DSN must be non-empty and trimmed")
        self._dsn = dsn
        self._application_name = application_name
        self.migrate()

    def _connect(self) -> Any:
        psycopg, _dict_row = _psycopg()
        return psycopg.connect(self._dsn, autocommit=False, application_name=self._application_name)

    def migrate(self) -> None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "CREATE TABLE IF NOT EXISTS ronin_de_query_evidence_refs_v2 ("
                    "workspace_id TEXT NOT NULL, project_id TEXT NOT NULL,"
                    "run_id TEXT NOT NULL, attempt_id TEXT NOT NULL,"
                    "storage_ref TEXT NOT NULL, digest TEXT NOT NULL,"
                    "PRIMARY KEY(workspace_id,project_id,run_id,attempt_id))"
                )
                cursor.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema=current_schema() AND table_name=%s",
                    ("ronin_de_query_evidence_refs",),
                )
                legacy_columns = {str(row[0]) for row in cursor.fetchall()}
                if legacy_columns:
                    if "workspace_id" in legacy_columns:
                        cursor.execute(
                            "INSERT INTO ronin_de_query_evidence_refs_v2 "
                            "(workspace_id,project_id,run_id,attempt_id,storage_ref,digest) "
                            "SELECT workspace_id,project_id,run_id,attempt_id,storage_ref,digest "
                            "FROM ronin_de_query_evidence_refs "
                            "ON CONFLICT DO NOTHING"
                        )
                    else:
                        cursor.execute(
                            "INSERT INTO ronin_de_query_evidence_refs_v2 "
                            "(workspace_id,project_id,run_id,attempt_id,storage_ref,digest) "
                            "SELECT %s,project_id,run_id,attempt_id,storage_ref,digest "
                            "FROM ronin_de_query_evidence_refs "
                            "ON CONFLICT DO NOTHING",
                            (_LEGACY_WORKSPACE,),
                        )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def record(
        self,
        *,
        workspace_id: str,
        project_id: str,
        run_id: str,
        attempt_id: str,
        artifact: ArtifactRef,
    ) -> None:
        _validate_identity(workspace_id, project_id, run_id, attempt_id)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO ronin_de_query_evidence_refs_v2 "
                    "(workspace_id,project_id,run_id,attempt_id,storage_ref,digest) "
                    "VALUES (%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT (workspace_id,project_id,run_id,attempt_id) DO NOTHING",
                    (
                        workspace_id,
                        project_id,
                        run_id,
                        attempt_id,
                        artifact.storage_ref,
                        artifact.digest,
                    ),
                )
                cursor.execute(
                    "SELECT storage_ref,digest FROM ronin_de_query_evidence_refs_v2 "
                    "WHERE workspace_id=%s AND project_id=%s AND run_id=%s AND attempt_id=%s",
                    (workspace_id, project_id, run_id, attempt_id),
                )
                row = cursor.fetchone()
                if row is None or row[0] != artifact.storage_ref or row[1] != artifact.digest:
                    raise ValueError("QueryFlux attempt already has a different evidence artifact")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_evidence_reference(
        self, *, workspace_id: str, project_id: str, run_id: str, attempt_id: str
    ) -> dict[str, str] | None:
        _validate_identity(workspace_id, project_id, run_id, attempt_id)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT storage_ref,digest FROM ronin_de_query_evidence_refs_v2 "
                    "WHERE workspace_id=%s AND project_id=%s AND run_id=%s AND attempt_id=%s",
                    (workspace_id, project_id, run_id, attempt_id),
                )
                row = cursor.fetchone()
            connection.commit()
        finally:
            connection.close()
        if row is None:
            return None
        return {
            "workspace_id": workspace_id,
            "project_id": project_id,
            "run_id": run_id,
            "attempt_id": attempt_id,
            "storage_ref": str(row[0]),
            "digest": str(row[1]),
        }

    def list_evidence_references(
        self, *, max_references: int = 10_000
    ) -> tuple[dict[str, object], ...]:
        if (
            isinstance(max_references, bool)
            or not isinstance(max_references, int)
            or max_references < 1
            or max_references > 100_000
        ):
            raise ValueError("QueryFlux evidence reference bound must be between 1 and 100000")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT workspace_id,project_id,run_id,attempt_id,storage_ref,digest "
                    "FROM ronin_de_query_evidence_refs_v2 "
                    "ORDER BY workspace_id,project_id,run_id,attempt_id LIMIT %s",
                    (max_references + 1,),
                )
                rows = cursor.fetchall()
            connection.commit()
        finally:
            connection.close()
        if len(rows) > max_references:
            raise ValueError("QueryFlux evidence reference inventory exceeded its bound")
        return tuple(
            {
                "workspace_id": str(row[0]),
                "project_id": str(row[1]),
                "run_id": str(row[2]),
                "attempt_id": str(row[3]),
                "storage_ref": str(row[4]),
                "digest": str(row[5]),
            }
            for row in rows
        )


def _validate_identity(*values: str) -> None:
    if any(
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or any(char in value for char in "\r\n\x00")
        or value == _LEGACY_WORKSPACE
        or len(value) > 512
        for value in values
    ):
        raise ValueError(
            "workspace_id, project_id, run_id, and attempt_id must be bounded single-line text"
        )


__all__ = (
    "PostgresQueryEvidenceReferenceStore",
    "SqliteQueryEvidenceReferenceStore",
)
