"""Provider-neutral application adapter for the bounded SQL service."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Protocol

from .contracts import (
    SqlExplainUnsupportedError,
    SqlQueryResult,
    SqlResultLimitError,
    SqlValidationError,
    normalize_sql_parameters,
    validate_read_only_select,
)
from .wire import sql_wire_value


class SqlQueryEngine(Protocol):
    def execute(
        self,
        project_id: str,
        sql: str,
        parameters: tuple[object, ...] = (),
        *,
        max_rows: int = 10_000,
        timeout_ms: int = 5_000,
        max_result_bytes: int = 1_048_576,
    ) -> SqlQueryResult: ...


class SqlHTTPAdapter:
    """Validate a public SQL request and return a stable JSON-compatible payload."""

    def __init__(self, engine: SqlQueryEngine) -> None:
        self._engine = engine

    def close(self) -> None:
        """Close an owned engine when the hosting HTTP server shuts down."""
        close = getattr(self._engine, "close", None)
        if callable(close):
            close()

    def query(self, project_id: str, body: object) -> dict[str, object]:
        if not project_id or project_id != project_id.strip():
            raise ValueError("SQL project_id must be non-empty and trimmed")
        if not isinstance(body, Mapping):
            raise ValueError("SQL query body must be an object")
        if set(body) - {"sql", "parameters", "max_rows", "timeout_ms", "max_result_bytes"}:
            raise ValueError("SQL query body contains unknown fields")
        sql = body.get("sql")
        if not isinstance(sql, str):
            raise ValueError("SQL query body requires non-empty sql")
        validate_read_only_select(sql)
        max_rows = body.get("max_rows", 10_000)
        if (
            not isinstance(max_rows, int)
            or isinstance(max_rows, bool)
            or not 1 <= max_rows <= 10_000
        ):
            raise ValueError("SQL max_rows must be between 1 and 10000")
        timeout_ms = body.get("timeout_ms", 5_000)
        if (
            not isinstance(timeout_ms, int)
            or isinstance(timeout_ms, bool)
            or not 1 <= timeout_ms <= 60_000
        ):
            raise ValueError("SQL timeout_ms must be between 1 and 60000")
        max_result_bytes = body.get("max_result_bytes", 1_048_576)
        if (
            not isinstance(max_result_bytes, int)
            or isinstance(max_result_bytes, bool)
            or not 1 <= max_result_bytes <= 10_485_760
        ):
            raise ValueError("SQL max_result_bytes must be between 1 and 10485760")
        parameters = normalize_sql_parameters(body.get("parameters", []))
        result = self._engine.execute(
            project_id,
            sql,
            parameters,
            max_rows=max_rows,
            timeout_ms=timeout_ms,
            max_result_bytes=max_result_bytes,
        )
        payload: dict[str, object] = {
            "columns": [
                {"name": column.name, "type_name": column.type_name} for column in result.columns
            ],
            "rows": [[sql_wire_value(value) for value in row] for row in result.rows],
            "row_count": len(result.rows),
            "max_rows": max_rows,
            "max_result_bytes": max_result_bytes,
        }
        encoded_size = len(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
        if encoded_size > max_result_bytes:
            raise SqlResultLimitError(
                "SQL result exceeds max_result_bytes; select fewer or smaller values"
            )
        return payload

    def explain(self, project_id: str, body: object) -> dict[str, object]:
        """Return sanitized provider-neutral plan rows, failing closed by capability."""
        if not project_id or project_id != project_id.strip():
            raise SqlValidationError("SQL project_id must be non-empty and trimmed")
        if not isinstance(body, Mapping) or set(body) - {
            "sql",
            "parameters",
            "max_bytes",
            "timeout_ms",
        }:
            raise SqlValidationError("SQL explain body contains unknown fields")
        sql = body.get("sql")
        if not isinstance(sql, str):
            raise SqlValidationError("SQL explain body requires non-empty sql")
        validate_read_only_select(sql)
        max_bytes = body.get("max_bytes", 262_144)
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or not 1 <= max_bytes <= 1_048_576
        ):
            raise SqlValidationError("SQL explain max_bytes is outside the configured bound")
        timeout_ms = body.get("timeout_ms", 5_000)
        if (
            isinstance(timeout_ms, bool)
            or not isinstance(timeout_ms, int)
            or not 1 <= timeout_ms <= 60_000
        ):
            raise SqlValidationError("SQL explain timeout_ms must be between 1 and 60000")
        explain = getattr(self._engine, "explain", None)
        if not callable(explain):
            raise SqlExplainUnsupportedError("SQL provider does not support EXPLAIN")
        result = explain(
            project_id,
            sql,
            normalize_sql_parameters(body.get("parameters", [])),
            max_bytes=max_bytes,
            timeout_ms=timeout_ms,
        )
        payload: dict[str, object] = {
            "rows": [[key, value] for key, value in result.rows],
            "max_bytes": max_bytes,
        }
        encoded_size = len(
            json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        if encoded_size > max_bytes:
            raise SqlResultLimitError(
                "SQL EXPLAIN result exceeds max_bytes; request a smaller plan"
            )
        return payload


__all__ = ("SqlHTTPAdapter", "SqlQueryEngine")
