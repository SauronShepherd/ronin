"""Application service for the local Govern Studio workflow.

This is intentionally storage-port shaped: the current reference adapter keeps
records in memory, while the next persistence adapter can replace the store
without changing the commands or plugin routes.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from threading import RLock
from typing import Any, Protocol, cast

from .engine import (
    CsvExporter,
    ExporterRegistry,
    GenerationPlan,
    GenerationResult,
    GovernanceState,
    SyntheticTable,
    ValidationReport,
    canonical_plan_payload,
    generate,
    plan_fingerprint,
    validate,
)


class RunStatus(StrEnum):
    CREATED = "created"
    GENERATED = "generated"
    VALIDATED = "validated"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class GovernRun:
    run_id: str
    plan_fingerprint: str
    status: RunStatus
    result: GenerationResult | None = None
    validation: object | None = None
    error: str | None = None


class GovernRunStore(Protocol):
    """Persistence port for Govern Studio runs."""

    def put(self, run: GovernRun, *, idempotency_key: str, plan: GenerationPlan) -> None: ...
    def get(self, run_id: str) -> GovernRun: ...
    def find_by_idempotency(self, key: str) -> GovernRun | None: ...
    def all(self, *, limit: int | None = None) -> tuple[GovernRun, ...]: ...
    def add_artifact(self, run_id: str, artifact: dict[str, Any]) -> None: ...
    def artifacts(self, run_id: str, *, limit: int | None = None) -> tuple[dict[str, Any], ...]: ...


def _plan_payload(plan: GenerationPlan) -> dict[str, Any]:
    return canonical_plan_payload(plan)


def _plan_fingerprint(plan: GenerationPlan) -> str:
    return plan_fingerprint(plan)


def _result_json(result: GenerationResult | None) -> str | None:
    if result is None:
        return None
    return json.dumps(
        {
            "tables": [{"name": t.name, "rows": list(t.rows)} for t in result.tables],
            "plan_fingerprint": result.plan_fingerprint,
            "warnings": list(result.warnings),
            "state": result.state.value,
        },
        sort_keys=True,
    )


def _result_from_json(value: str | None) -> GenerationResult | None:
    if not value:
        return None
    payload = json.loads(value)
    return GenerationResult(
        tuple(SyntheticTable(t["name"], tuple(t["rows"])) for t in payload["tables"]),
        payload["plan_fingerprint"],
        tuple(payload["warnings"]),
        GovernanceState(payload["state"]),
    )


def _validation_json(report: object | None) -> str | None:
    if report is None:
        return None
    validation = cast(ValidationReport, report)
    return json.dumps(
        {
            "passed": validation.passed,
            "checks": list(validation.checks),
            "errors": list(validation.errors),
            "evidence_id": validation.evidence_id,
        },
        sort_keys=True,
    )


def _validation_from_json(value: str | None) -> ValidationReport | None:
    if not value:
        return None
    payload = json.loads(value)
    return ValidationReport(
        payload["passed"],
        tuple(payload["checks"]),
        tuple(payload["errors"]),
        payload["evidence_id"],
    )


class InMemoryRunStore:
    def __init__(self) -> None:
        self._runs: dict[str, GovernRun] = {}
        self._keys: dict[str, str] = {}
        self._artifacts: dict[str, list[dict[str, Any]]] = {}

    def put(self, run: GovernRun, *, idempotency_key: str, plan: GenerationPlan) -> None:
        del plan
        self._keys[idempotency_key] = run.run_id
        self._runs[run.run_id] = run

    def get(self, run_id: str) -> GovernRun:
        return self._runs[run_id]

    def find_by_idempotency(self, key: str) -> GovernRun | None:
        run_id = self._keys.get(key)
        return self._runs.get(run_id) if run_id else None

    def all(self, *, limit: int | None = None) -> tuple[GovernRun, ...]:
        if limit is not None and limit < 1:
            raise ValueError("run inventory limit must be positive")
        runs = tuple(self._runs.values())
        return runs if limit is None else runs[:limit]

    def add_artifact(self, run_id: str, artifact: dict[str, Any]) -> None:
        if run_id not in self._runs:
            raise KeyError(run_id)
        self._artifacts.setdefault(run_id, []).append(dict(artifact))

    def artifacts(self, run_id: str, *, limit: int | None = None) -> tuple[dict[str, Any], ...]:
        if limit is not None and limit < 1:
            raise ValueError("artifact inventory limit must be positive")
        artifacts = self._artifacts.get(run_id, ())
        selected = artifacts if limit is None else artifacts[:limit]
        return tuple(selected)


class SqliteRunStore:
    """Durable local adapter; the database is deliberately portable SQLite."""

    def __init__(self, path: str) -> None:
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._lock = RLock()
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version > 1:
            raise ValueError(f"unsupported Govern Studio database version: {version}")
        self._db.execute("""CREATE TABLE IF NOT EXISTS govern_runs (
            run_id TEXT PRIMARY KEY, idempotency_key TEXT UNIQUE NOT NULL,
            plan_json TEXT NOT NULL, plan_fingerprint TEXT NOT NULL, status TEXT NOT NULL,
            result_json TEXT, validation_json TEXT, error TEXT)""")
        self._db.execute("""CREATE TABLE IF NOT EXISTS govern_artifacts (
            run_id TEXT NOT NULL, sequence INTEGER NOT NULL, artifact_json TEXT NOT NULL,
            PRIMARY KEY (run_id, sequence), FOREIGN KEY (run_id) REFERENCES govern_runs(run_id))""")
        if version == 0:
            self._db.execute("PRAGMA user_version = 1")
        self._db.commit()

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def put(self, run: GovernRun, *, idempotency_key: str, plan: GenerationPlan) -> None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    """INSERT INTO govern_runs
                (run_id,idempotency_key,plan_json,plan_fingerprint,status,result_json,validation_json,error)
                VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET
                status=excluded.status,result_json=excluded.result_json,
                validation_json=excluded.validation_json,error=excluded.error""",
                    (
                        run.run_id,
                        idempotency_key,
                        json.dumps(_plan_payload(plan), sort_keys=True),
                        run.plan_fingerprint,
                        run.status.value,
                        _result_json(run.result),
                        _validation_json(run.validation),
                        run.error,
                    ),
                )
                self._db.commit()
            except Exception:
                if self._db.in_transaction:
                    self._db.rollback()
                raise

    @staticmethod
    def _row(row: tuple[Any, ...]) -> GovernRun:
        return GovernRun(
            row[0],
            row[3],
            RunStatus(row[4]),
            _result_from_json(row[5]),
            _validation_from_json(row[6]),
            row[7],
        )

    def get(self, run_id: str) -> GovernRun:
        with self._lock:
            row = self._db.execute(
                "SELECT run_id,idempotency_key,plan_json,plan_fingerprint,status,result_json,validation_json,error FROM govern_runs WHERE run_id=?",  # noqa: E501
                (run_id,),
            ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return self._row(row)

    def find_by_idempotency(self, key: str) -> GovernRun | None:
        with self._lock:
            row = self._db.execute(
                "SELECT run_id,idempotency_key,plan_json,plan_fingerprint,status,result_json,validation_json,error FROM govern_runs WHERE idempotency_key=?",  # noqa: E501
                (key,),
            ).fetchone()
        return self._row(row) if row else None

    def all(self, *, limit: int | None = None) -> tuple[GovernRun, ...]:
        if limit is not None and limit < 1:
            raise ValueError("run inventory limit must be positive")
        with self._lock:
            query = (
                "SELECT run_id,idempotency_key,plan_json,plan_fingerprint,status,result_json,"
                "validation_json,error "
                "FROM govern_runs ORDER BY run_id"
            )
            if limit is not None:
                query += " LIMIT ?"
                parameters: tuple[int, ...] = (limit,)
            else:
                parameters = ()
            return tuple(self._row(row) for row in self._db.execute(query, parameters))

    def add_artifact(self, run_id: str, artifact: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                sequence = self._db.execute(
                    "SELECT COALESCE(MAX(sequence), -1) + 1 FROM govern_artifacts WHERE run_id=?",
                    (run_id,),
                ).fetchone()[0]
                self._db.execute(
                    "INSERT INTO govern_artifacts(run_id,sequence,artifact_json) VALUES(?,?,?)",
                    (run_id, sequence, json.dumps(artifact, sort_keys=True)),
                )
                self._db.commit()
            except Exception:
                if self._db.in_transaction:
                    self._db.rollback()
                raise

    def artifacts(self, run_id: str, *, limit: int | None = None) -> tuple[dict[str, Any], ...]:
        if limit is not None and limit < 1:
            raise ValueError("artifact inventory limit must be positive")
        with self._lock:
            query = "SELECT artifact_json FROM govern_artifacts WHERE run_id=? ORDER BY sequence"
            parameters: tuple[str, ...] | tuple[str, int] = (run_id,)
            if limit is not None:
                query += " LIMIT ?"
                parameters = (run_id, limit)
            rows = self._db.execute(query, parameters)
            return tuple(json.loads(row[0]) for row in rows)


class GovernStudioService:
    """Idempotent local service for plan -> generate -> validate."""

    def __init__(
        self,
        store: GovernRunStore | None = None,
        *,
        publication_hook: Callable[[str, GenerationResult], None] | None = None,
    ) -> None:
        self._store = store or InMemoryRunStore()
        self._publication_hook = publication_hook
        self._lock = RLock()

    def close(self) -> None:
        """Close an optional durable store owned by this service composition."""

        close = getattr(self._store, "close", None)
        if callable(close):
            close()

    def create_run(self, plan: GenerationPlan, *, idempotency_key: str) -> GovernRun:
        if not idempotency_key.strip():
            raise ValueError("idempotency key is required")
        plan_fingerprint = _plan_fingerprint(plan)
        run_id = f"run-{plan_fingerprint}"
        with self._lock:
            existing = self._store.find_by_idempotency(idempotency_key)
            if existing is not None:
                if existing.plan_fingerprint != plan_fingerprint:
                    raise ValueError("idempotency key already belongs to another plan") from None
                return existing
            run = GovernRun(run_id, plan_fingerprint, RunStatus.CREATED)
            try:
                self._store.put(run, idempotency_key=idempotency_key, plan=plan)
            except sqlite3.IntegrityError as exc:
                # Another process won the idempotency race; return its durable record.
                winner = self._store.find_by_idempotency(idempotency_key)
                if winner is None:
                    raise exc from None
                if winner.plan_fingerprint != plan_fingerprint:
                    raise ValueError("idempotency key already belongs to another plan") from None
                return winner
            return run

    def generate(self, run_id: str, plan: GenerationPlan) -> GovernRun:
        with self._lock:
            run = self._store.get(run_id)
            if run.plan_fingerprint != _plan_fingerprint(plan):
                raise ValueError("plan does not match the run fingerprint")
            if (
                run.status in {RunStatus.GENERATED, RunStatus.VALIDATED}
                and run.result is not None
            ):
                return run
            try:
                result = generate(plan)
            except Exception as exc:
                failed = GovernRun(
                    run.run_id, run.plan_fingerprint, RunStatus.FAILED, error=str(exc)
                )
                self._store.put(failed, idempotency_key=run_id, plan=plan)
                return failed
            updated = GovernRun(
                run.run_id, run.plan_fingerprint, RunStatus.GENERATED, result=result
            )
            self._store.put(updated, idempotency_key=run_id, plan=plan)
            return updated

    def validate(self, run_id: str, plan: GenerationPlan) -> GovernRun:
        with self._lock:
            run = self._store.get(run_id)
            if run.plan_fingerprint != _plan_fingerprint(plan):
                raise ValueError("plan does not match the run fingerprint")
            if run.result is None:
                raise ValueError("run has no generated result")
            if run.status is RunStatus.VALIDATED and isinstance(run.validation, ValidationReport):
                return run
            report = validate(plan, run.result)
            if not report.passed:
                updated = GovernRun(
                    run.run_id, run.plan_fingerprint, RunStatus.FAILED, run.result, report
                )
                self._store.put(updated, idempotency_key=run_id, plan=plan)
                return updated
            if self._publication_hook is not None:
                try:
                    self._publication_hook(run.run_id, run.result)
                except Exception as exc:
                    failed = GovernRun(
                        run.run_id,
                        run.plan_fingerprint,
                        RunStatus.FAILED,
                        result=run.result,
                        validation=report,
                        error=f"output publication failed: {exc}",
                    )
                    self._store.put(failed, idempotency_key=run_id, plan=plan)
                    return failed
            updated = GovernRun(
                run.run_id, run.plan_fingerprint, RunStatus.VALIDATED, run.result, report
            )
            self._store.put(updated, idempotency_key=run_id, plan=plan)
            return updated

    def get_run(self, run_id: str) -> GovernRun:
        with self._lock:
            return self._store.get(run_id)

    def snapshot(self, *, limit: int | None = None) -> tuple[GovernRun, ...]:
        with self._lock:
            return self._store.all(limit=limit)

    def export(
        self,
        run_id: str,
        *,
        format_id: str,
        table_name: str,
        max_bytes: int | None = None,
    ) -> str:
        """Serialize one generated table through the extensible format registry."""
        with self._lock:
            run = self._store.get(run_id)
            if run.result is None:
                raise ValueError("run has no generated result")
            table = next((item for item in run.result.tables if item.name == table_name), None)
            if table is None:
                raise ValueError(f"unknown generated table: {table_name}")
            from .formats import builtin_format_providers

            registry = ExporterRegistry((CsvExporter(),))
            for provider in builtin_format_providers():
                if provider.format_id not in registry.formats:
                    registry.register(provider)
            content = registry.export(format_id, table)
            content_bytes = content.encode("utf-8")
            if max_bytes is not None and (max_bytes < 1 or len(content_bytes) > max_bytes):
                raise ValueError("synthetic export exceeds its byte limit")
            digest = hashlib.sha256(content_bytes).hexdigest()
            self._store.add_artifact(
                run_id,
                {
                    "format_id": format_id,
                    "table": table_name,
                    "size_bytes": len(content_bytes),
                    "digest": digest,
                    "storage_ref": f"artifact://sha256/{digest}",
                },
            )
            return content

    def artifacts(self, run_id: str, *, limit: int | None = None) -> tuple[dict[str, Any], ...]:
        with self._lock:
            return self._store.artifacts(run_id, limit=limit)


def plan_from_payload(payload: Mapping[str, Any]) -> GenerationPlan:
    """Parse the minimal UI/API plan shape without accepting executable code."""
    from .engine import ColumnSpec, ForeignKey, TableSpec

    if not isinstance(payload, Mapping):
        raise ValueError("synthetic plan must be an object")
    raw_tables = payload.get("tables", ())
    raw_relationships = payload.get("relationships", ())
    if not isinstance(raw_tables, (list, tuple)):
        raise ValueError("tables must be an array")
    if not isinstance(raw_relationships, (list, tuple)):
        raise ValueError("relationships must be an array")

    def text(value: object, field: str) -> str:
        if not isinstance(value, str):
            raise ValueError(f"{field} must be a string")
        return value

    def integer(value: object, field: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{field} must be an integer")
        return value

    def number(value: object, field: str) -> float:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{field} must be a number")
        if not math.isfinite(value):
            raise ValueError(f"{field} must be finite")
        return float(value)

    def boolean(value: object, field: str) -> bool:
        if not isinstance(value, bool):
            raise ValueError(f"{field} must be a boolean")
        return value

    parsed_tables: list[TableSpec] = []
    for table_index, raw_table in enumerate(raw_tables):
        if not isinstance(raw_table, Mapping):
            raise ValueError(f"tables[{table_index}] must be an object")
        raw_columns = raw_table.get("columns", ())
        if not isinstance(raw_columns, (list, tuple)):
            raise ValueError(f"tables[{table_index}].columns must be an array")
        columns: list[ColumnSpec] = []
        for column_index, raw_column in enumerate(raw_columns):
            if not isinstance(raw_column, Mapping):
                raise ValueError(
                    f"tables[{table_index}].columns[{column_index}] must be an object"
                )
            values = raw_column.get("values", ())
            if not isinstance(values, (list, tuple)) or not all(
                isinstance(value, str) for value in values
            ):
                raise ValueError(
                    f"tables[{table_index}].columns[{column_index}].values must be strings"
                )
            null_rate = number(
                raw_column.get("null_rate", 0),
                f"tables[{table_index}].columns[{column_index}].null_rate",
            )
            columns.append(
                ColumnSpec(
                    text(
                        raw_column.get("name"),
                        f"tables[{table_index}].columns[{column_index}].name",
                    ),
                    text(
                        raw_column.get("kind", "string"),
                        f"tables[{table_index}].columns[{column_index}].kind",
                    ),
                    boolean(
                        raw_column.get("nullable", True),
                        f"tables[{table_index}].columns[{column_index}].nullable",
                    ),
                    null_rate,
                    tuple(values),
                    integer(
                        raw_column.get("minimum", 0),
                        f"tables[{table_index}].columns[{column_index}].minimum",
                    ),
                    integer(
                        raw_column.get("maximum", 100),
                        f"tables[{table_index}].columns[{column_index}].maximum",
                    ),
                )
            )
        primary_key = raw_table.get("primary_key")
        if primary_key is not None:
            primary_key = text(primary_key, f"tables[{table_index}].primary_key")
        parsed_tables.append(
            TableSpec(
                text(raw_table.get("name"), f"tables[{table_index}].name"),
                tuple(columns),
                primary_key,
                integer(raw_table.get("rows", 100), f"tables[{table_index}].rows"),
            )
        )

    parsed_relationships: list[ForeignKey] = []
    for relationship_index, raw_relationship in enumerate(raw_relationships):
        if not isinstance(raw_relationship, Mapping):
            raise ValueError(f"relationships[{relationship_index}] must be an object")
        parsed_relationships.append(
            ForeignKey(
                text(
                    raw_relationship.get("child_table"),
                    f"relationships[{relationship_index}].child_table",
                ),
                text(
                    raw_relationship.get("child_column"),
                    f"relationships[{relationship_index}].child_column",
                ),
                text(
                    raw_relationship.get("parent_table"),
                    f"relationships[{relationship_index}].parent_table",
                ),
                text(
                    raw_relationship.get("parent_column"),
                    f"relationships[{relationship_index}].parent_column",
                ),
            )
        )
    seed = integer(payload.get("seed", 0), "seed")
    return GenerationPlan(tuple(parsed_tables), tuple(parsed_relationships), seed)


__all__ = [
    "GovernRun",
    "GovernRunStore",
    "InMemoryRunStore",
    "SqliteRunStore",
    "GovernStudioService",
    "RunStatus",
    "plan_from_payload",
]
