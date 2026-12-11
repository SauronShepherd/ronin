"""Minimal v0.1 HTTP adapter over the shared durable execution service."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import sys
from collections.abc import Coroutine
from concurrent.futures import Future
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from typing import Any, cast
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from studio_core import Action, GrantSet, Requirement, ResourceScope, redact_sensitive_text
from studio_core.canonical_json import decode as decode_canonical_json
from studio_core.canonical_json import encode as encode_canonical_json
from studio_execution import DurableExecutionService
from studio_migration import MIGRATION_ROUTES, MigrationAPIRouter
from studio_orchestrator import (
    EventPage,
    Instant,
    Job,
    JobId,
    JobState,
    Page,
    Run,
    RunId,
    RunState,
    StoredCellResult,
    StoredEvidenceRef,
)
from studio_sql import (
    DuckDbDependencyError,
    ProjectScopedDuckDbSqlEngine,
    SqlEngine,
    SqlExecutionError,
    SqlRelationUnavailableError,
    SqlResultLimitError,
    SqlTimeoutError,
    normalize_sql_parameters,
)
from studio_sql.wire import sql_wire_value
from studio_storage import IdempotencyConflict, StorageBackpressureError

_MAX_REQUEST_BYTES = 1024 * 1024
_MAX_MIGRATION_ARTIFACT_BYTES = 512 * 1024 * 1024
_MAX_CURSOR_BYTES = 4096
_MAX_LIST_LIMIT = 100
_DEFAULT_LIST_LIMIT = 50
_MAX_ERROR_MESSAGE_LENGTH = 512
_DEFAULT_SERVICE_TIMEOUT_SECONDS = 30.0
_REQUEST_READ_TIMEOUT_SECONDS = 30.0
_ACCESS_LOGGER = logging.getLogger("studio_server.http.access")
_STUDIO_EXTENSIONS = frozenset({".html", ".css", ".js", ".json", ".png", ".webp", ".svg"})
ML_PLUGIN_ROUTES = frozenset(
    {
        ("GET", "/v1/ml-studio/labs"),
        ("POST", "/v1/ml-studio/labs"),
        ("GET", "/v1/ml-studio/labs/{lab_id}"),
        ("POST", "/v1/ml-studio/labs/{lab_id}/compile"),
        ("POST", "/v1/ml-studio/labs/{lab_id}/runs"),
        ("GET", "/v1/ml-studio/runs/{run_id}"),
        ("POST", "/v1/ml-studio/labs/{lab_id}/quality"),
        ("GET", "/v1/ml-studio/labs/{lab_id}/quality-suites"),
        ("POST", "/v1/ml-studio/labs/{lab_id}/quality-suites"),
        ("GET", "/v1/ml-studio/labs/{lab_id}/quality-suites/{suite_id}/{version}"),
        ("GET", "/v1/ml-studio/labs/{lab_id}/drift-policies"),
        ("POST", "/v1/ml-studio/labs/{lab_id}/drift-policies"),
        ("GET", "/v1/ml-studio/labs/{lab_id}/drift-policies/{policy_id}/{version}"),
        ("POST", "/v1/ml-studio/labs/{lab_id}/drift"),
        ("POST", "/v1/ml-studio/labs/{lab_id}/executions"),
        ("POST", "/v1/ml-studio/labs/{lab_id}/compare"),
        ("POST", "/v1/ml-studio/labs/{lab_id}/search"),
        ("GET", "/v1/ml-studio/executions/{run_id}"),
        ("POST", "/v1/ml-studio/executions/{run_id}/register"),
        ("POST", "/v1/ml-studio/executions/{run_id}/cancel"),
        ("POST", "/v1/ml-studio/executions/{run_id}/retry"),
        ("GET", "/v1/ml-studio/backends"),
        ("POST", "/v1/ml-studio/experiments"),
        ("GET", "/v1/ml-studio/experiments"),
        ("GET", "/v1/ml-studio/experiments/{experiment_id}"),
        ("GET", "/v1/ml-studio/models"),
        ("POST", "/v1/ml-studio/models/{model_id}/{version}/promote"),
        ("POST", "/v1/ml-studio/models/{model_id}/{version}/evaluations"),
        ("POST", "/v1/ml-studio/models/{model_id}/{version}/predict"),
        ("POST", "/v1/ml-studio/models/{model_id}/{version}/batch-predict"),
        ("GET", "/v1/ml-studio/models/{model_id}/{version}/card"),
        ("GET", "/v1/ml-studio/models/{model_id}/{version}/artifact"),
        ("POST", "/v1/ml-studio/deployments"),
        ("GET", "/v1/ml-studio/deployments"),
        ("GET", "/v1/ml-studio/deployments/{deployment_id}"),
        ("GET", "/v1/ml-studio/deployments/{deployment_id}/health"),
        ("POST", "/v1/ml-studio/deployments/{deployment_id}/rollback"),
        ("POST", "/v1/ml-studio/deployments/{deployment_id}/predict"),
    }
)
SUPPORTED_ROUTES = (
    frozenset(
        {
            ("POST", "/v1/jobs"),
            ("GET", "/v1/jobs"),
            ("GET", "/v1/jobs/{job_id}"),
            ("GET", "/v1/jobs/{job_id}/events"),
            ("GET", "/v1/jobs/{job_id}/evidence"),
            ("GET", "/v1/jobs/{job_id}/results"),
            ("POST", "/v1/jobs/{job_id}/cancel"),
            ("POST", "/v1/sql"),
            # Public QueryFlux plugin routes; provider execution is optional.
            ("GET", "/v1/data-engineering/queryflux/capabilities"),
            (
                "POST",
                "/v1/workspaces/{workspace_id}/projects/{project_id}/data-engineering/queryflux/execute",
            ),
            (
                "GET",
                "/v1/workspaces/{workspace_id}/projects/{project_id}/data-engineering/queryflux/executions/{run_id}/{attempt_id}",
            ),
            (
                "POST",
                "/v1/workspaces/{workspace_id}/projects/{project_id}/data-engineering/queryflux/executions",
            ),
            (
                "POST",
                "/v1/workspaces/{workspace_id}/projects/{project_id}/data-engineering/queryflux/executions/{run_id}/{attempt_id}/cancel",
            ),
            (
                "GET",
                "/v1/workspaces/{workspace_id}/projects/{project_id}/data-engineering/queryflux/executions/{run_id}/{attempt_id}/results",
            ),
        }
    )
    | MIGRATION_ROUTES
    | ML_PLUGIN_ROUTES
)


class ServiceTimeoutError(TimeoutError):
    """Raised when an application service call exceeds its HTTP budget."""


class RequestReadTimeoutError(TimeoutError):
    """Raised when a client exceeds the request-body read budget."""


def _now() -> Instant:
    return Instant(datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))


def _safe_error_message(message: object) -> str:
    detail = (
        redact_sensitive_text(message)
        .replace("\x00", " ")
        .replace("\r", " ")
        .replace("\n", " ")
        .strip()
    )
    if not detail:
        return "request failed"
    if len(detail) > _MAX_ERROR_MESSAGE_LENGTH:
        return detail[: _MAX_ERROR_MESSAGE_LENGTH - 3] + "..."
    return detail


def _request_identity(
    project: str,
    target: str,
    parameters: dict[str, object],
) -> tuple[str, str]:
    parameters_bytes = encode_canonical_json(parameters)
    request_bytes = encode_canonical_json(
        {"parameters": parameters, "project": project, "target": target}
    )
    return parameters_bytes.decode("utf-8"), hashlib.sha256(request_bytes).hexdigest()


def _job_payload(job: Job) -> dict[str, object]:
    return {
        "id": str(job.id),
        "project_id": job.project_id,
        "state": job.state.value,
        "created_at": str(job.created_at),
        "updated_at": str(job.updated_at),
        "failure_code": job.failure_code,
    }


def _page_payload(page: Page) -> dict[str, object]:
    return {"items": [_job_payload(job) for job in page.items], "next_cursor": page.next_cursor}


def _event_page_payload(page: EventPage) -> dict[str, object]:
    return {
        "items": [
            {
                "sequence": event.sequence,
                "attempt_id": str(event.attempt_id),
                "attempt_sequence": event.attempt_sequence,
                "kind": event.kind,
                "message": event.message,
                "occurred_at": str(event.occurred_at),
            }
            for event in page.items
        ],
        "next_since": page.next_since,
    }


def _evidence_payload(refs: tuple[StoredEvidenceRef, ...]) -> dict[str, object]:
    return {"items": [ref.public_payload() for ref in refs]}


def _cell_results_payload(results: tuple[StoredCellResult, ...]) -> dict[str, object]:
    return {
        "items": [
            {
                "cell_id": result.cell_id,
                "state": result.state,
                "result_json": result.result_json,
                "updated_at": str(result.updated_at),
                "source_digest": result.source_digest,
                "execution_identity_digest": result.execution_identity_digest,
            }
            for result in results
        ]
    }


def _single_query_values(query: str, *, allowed: frozenset[str]) -> dict[str, str]:
    parsed = parse_qs(query, keep_blank_values=True, strict_parsing=False)
    unknown = set(parsed) - allowed
    if unknown:
        raise ValueError(f"unknown query parameter: {sorted(unknown)[0]}")
    values: dict[str, str] = {}
    for key, candidates in parsed.items():
        if len(candidates) != 1:
            raise ValueError(f"query parameter {key} must appear at most once")
        values[key] = candidates[0]
    return values


def _bounded_limit(value: str | None, *, default: int) -> int:
    if value is None:
        return default
    try:
        limit = int(value)
    except ValueError as exc:
        raise ValueError("limit must be an integer") from exc
    if not 1 <= limit <= _MAX_LIST_LIMIT:
        raise ValueError(f"limit must be between 1 and {_MAX_LIST_LIMIT}")
    return limit


def _opaque_cursor(value: str | None, *, name: str) -> str | None:
    if value is None:
        return None
    if not value or value != value.strip() or len(value.encode("utf-8")) > _MAX_CURSOR_BYTES:
        raise ValueError(f"{name} must be non-empty, trimmed, and within the byte limit")
    return value


def _submit_project(payload: object) -> str:
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")
    project = payload.get("project")
    if not isinstance(project, str) or not project.strip() or project != project.strip():
        raise ValueError("project must be a non-empty trimmed string")
    if len(project) > 256:
        raise ValueError("project must be at most 256 characters")
    return project


class _ServiceLoop:
    def __init__(self, service: DurableExecutionService, *, timeout_seconds: float) -> None:
        if timeout_seconds <= 0:
            raise ValueError("service timeout must be positive")
        self._service = service
        self._timeout_seconds = timeout_seconds
        self._loop = asyncio.new_event_loop()
        self._ready = Event()
        self._thread = Thread(target=self._run, name="ronin-http-service", daemon=True)
        self._thread.start()
        self._ready.wait()

    def _run(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._ready.set()
        self._loop.run_forever()

    def call(self, coroutine: Coroutine[Any, Any, Any]) -> Any:
        future: Future[Any] = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        try:
            return future.result(timeout=self._timeout_seconds)
        except TimeoutError as exc:
            future.cancel()
            raise ServiceTimeoutError("service request timed out") from exc

    def close(self) -> None:
        if not self._thread.is_alive():
            return
        self.call(self._service.aclose())
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join()
        self._loop.close()


class DurableHTTPApplication:
    def __init__(
        self,
        service: DurableExecutionService,
        *,
        sql_engine: SqlEngine | None = None,
        service_timeout_seconds: float = _DEFAULT_SERVICE_TIMEOUT_SECONDS,
    ) -> None:
        self._service = service
        self._sql_engine = sql_engine
        self._loop = _ServiceLoop(service, timeout_seconds=service_timeout_seconds)

    def close(self) -> None:
        self._loop.close()

    def get_job(self, job_id: str) -> Job | None:
        return cast(Job | None, self._loop.call(self._service.status(JobId(job_id))))

    def run_id_for_job(self, job_id: str) -> str | None:
        run_id = cast(
            RunId | None,
            self._loop.call(self._service.run_id_for_job(JobId(job_id))),
        )
        return None if run_id is None else str(run_id)

    def submit(
        self,
        payload: object,
        *,
        idempotency_key: str | None,
    ) -> tuple[HTTPStatus, dict[str, object]]:
        if not isinstance(payload, dict):
            raise ValueError("request body must be a JSON object")
        if set(payload) - {"project", "target", "parameters"}:
            raise ValueError("request body contains unknown fields")
        project = _submit_project(payload)
        target = payload.get("target")
        parameters = payload.get("parameters", {})
        if not isinstance(target, str) or not target.strip() or target != target.strip():
            raise ValueError("target must be a non-empty trimmed string")
        if not isinstance(parameters, dict) or not all(isinstance(key, str) for key in parameters):
            raise ValueError("parameters must be a JSON object with string keys")
        if idempotency_key is not None and (
            not idempotency_key
            or idempotency_key != idempotency_key.strip()
            or len(idempotency_key) > 256
        ):
            raise ValueError(
                "Idempotency-Key must be non-empty, trimmed, and at most 256 characters"
            )
        parameters_dict = cast(dict[str, object], parameters)
        parameters_json, request_digest = _request_identity(project, target, parameters_dict)
        now = _now()
        job_id = JobId(f"job-{uuid4().hex}")
        run_id = RunId(f"run-{uuid4().hex}")
        key = idempotency_key or f"generated-{uuid4().hex}"
        candidate = Job(
            id=job_id,
            project_id=project,
            idempotency_key=key,
            request_digest=request_digest,
            state=JobState.QUEUED,
            created_at=now,
            updated_at=now,
            target=target,
            parameters_json=parameters_json,
        )
        run = Run(
            id=run_id,
            job_id=job_id,
            ordinal=1,
            state=RunState.PENDING,
            not_before=now,
            created_at=now,
            updated_at=now,
        )
        stored = cast(Job, self._loop.call(self._service.submit(candidate, run)))
        status = HTTPStatus.CREATED if stored.id == candidate.id else HTTPStatus.OK
        return status, _job_payload(stored)

    def status(self, job_id: str) -> dict[str, object] | None:
        job = self.get_job(job_id)
        return None if job is None else _job_payload(job)

    def list_jobs(
        self,
        *,
        project: str | None,
        project_ids: tuple[str, ...] | None = None,
        state: str | None,
        limit: str | None,
        cursor: str | None,
    ) -> Page:
        if project is not None and (
            not project or project != project.strip() or len(project) > 256
        ):
            raise ValueError("project must be non-empty, trimmed, and at most 256 characters")
        job_state = None
        if state is not None:
            try:
                job_state = JobState(state)
            except ValueError as exc:
                raise ValueError("state is invalid") from exc
        return cast(
            Page,
            self._loop.call(
                self._service.list_jobs(
                    project_id=project,
                    project_ids=project_ids,
                    state=job_state,
                    limit=_bounded_limit(limit, default=_DEFAULT_LIST_LIMIT),
                    cursor=_opaque_cursor(cursor, name="cursor"),
                )
            ),
        )

    def events(
        self,
        job_id: str,
        *,
        since: str | None,
        limit: str | None,
    ) -> dict[str, object] | None:
        page = cast(
            EventPage | None,
            self._loop.call(
                self._service.events(
                    JobId(job_id),
                    since=_opaque_cursor(since, name="since"),
                    limit=_bounded_limit(limit, default=_DEFAULT_LIST_LIMIT),
                )
            ),
        )
        return None if page is None else _event_page_payload(page)

    def evidence(self, job_id: str) -> dict[str, object] | None:
        refs = cast(
            tuple[StoredEvidenceRef, ...] | None,
            self._loop.call(self._service.evidence(JobId(job_id))),
        )
        return None if refs is None else _evidence_payload(refs)

    def cell_results(self, job_id: str) -> dict[str, object] | None:
        results = cast(
            tuple[StoredCellResult, ...] | None,
            self._loop.call(self._service.cell_results(JobId(job_id))),
        )
        return None if results is None else _cell_results_payload(results)

    def cancel(self, job_id: str) -> dict[str, object]:
        job = cast(Job, self._loop.call(self._service.cancel(JobId(job_id), now=_now())))
        return _job_payload(job)

    def sql(self, payload: object) -> dict[str, object]:
        if self._sql_engine is None:
            raise LookupError("SQL engine is not configured")
        if not isinstance(payload, dict) or set(payload) - {
            "project",
            "sql",
            "parameters",
            "max_rows",
            "timeout_ms",
            "max_result_bytes",
            "profile",
            "translation_policy",
        }:
            raise ValueError("SQL request contains unknown fields")
        sql = payload.get("sql")
        project = payload.get("project")
        parameters = payload.get("parameters", [])
        max_rows = payload.get("max_rows", 10_000)
        timeout_ms = payload.get("timeout_ms", 5_000)
        max_result_bytes = payload.get("max_result_bytes", 1_048_576)
        profile = payload.get("profile", "local")
        translation_policy = payload.get("translation_policy", "native_only")
        if not isinstance(sql, str) or not sql.strip() or sql != sql.strip():
            raise ValueError("sql must be non-empty and trimmed")
        if not isinstance(project, str) or not project.strip() or project != project.strip():
            raise ValueError("project must be non-empty and trimmed")
        if not isinstance(profile, str) or profile not in {"local", "queryflux"}:
            raise ValueError("profile is unsupported")
        if not isinstance(translation_policy, str) or translation_policy not in {
            "native_only",
            "best_effort",
            "strict",
        }:
            raise ValueError("translation_policy is unsupported")
        if profile != "local":
            raise ValueError("requested query engine profile is not supported")
        if translation_policy != "native_only":
            raise ValueError("requested translation policy is not supported")
        normalized_parameters = normalize_sql_parameters(parameters)
        if (
            not isinstance(max_rows, int)
            or isinstance(max_rows, bool)
            or not 1 <= max_rows <= 10_000
        ):
            raise ValueError("max_rows must be between 1 and 10000")
        if (
            not isinstance(timeout_ms, int)
            or isinstance(timeout_ms, bool)
            or not 1 <= timeout_ms <= 60_000
        ):
            raise ValueError("timeout_ms must be between 1 and 60000")
        if (
            not isinstance(max_result_bytes, int)
            or isinstance(max_result_bytes, bool)
            or not 1 <= max_result_bytes <= 10_485_760
        ):
            raise ValueError("max_result_bytes must be between 1 and 10485760")
        try:
            if isinstance(self._sql_engine, ProjectScopedDuckDbSqlEngine):
                result = self._sql_engine.execute(
                    project,
                    sql,
                    normalized_parameters,
                    max_rows=max_rows,
                    timeout_ms=timeout_ms,
                    max_result_bytes=max_result_bytes,
                )
            else:
                result = self._sql_engine.execute(
                    sql,
                    normalized_parameters,
                    max_rows=max_rows,
                    timeout_ms=timeout_ms,
                    max_result_bytes=max_result_bytes,
                )
        except (SqlRelationUnavailableError, SqlExecutionError, SqlTimeoutError):
            raise
        response = {
            "columns": [
                {"name": column.name, "type": column.type_name} for column in result.columns
            ],
            "rows": [[sql_wire_value(value) for value in row] for row in result.rows],
            "query_evidence": {
                "provider_id": "ronin-local-sql",
                "provider_version": "1",
                "selected_engine": "duckdb",
                "routing_trace": {
                    "profile": profile,
                    "selected_engine": "duckdb",
                },
                "translation_policy": translation_policy,
            },
        }
        encoded_size = len(
            json.dumps(response, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        )
        if encoded_size > max_result_bytes:
            raise SqlResultLimitError(
                "SQL result exceeds max_result_bytes; select fewer or smaller values"
            )
        return response


class RoninHTTPServer(ThreadingHTTPServer):
    """Supported HTTP server with one bearer credential and typed project grants."""

    daemon_threads = True

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Ignore expected peer disconnects while retaining unexpected server traces."""
        if isinstance(
            sys.exception(),
            (BrokenPipeError, ConnectionAbortedError, ConnectionResetError),
        ):
            return
        super().handle_error(request, client_address)

    def __init__(
        self,
        server_address: tuple[str, int],
        service: DurableExecutionService,
        *,
        token: str,
        grants: GrantSet,
        sql_engine: SqlEngine | None = None,
        migration_router: MigrationAPIRouter | None = None,
    ) -> None:
        if not token or token != token.strip() or "\n" in token or "\r" in token:
            raise ValueError("token must be non-empty, trimmed, and single-line")
        if not grants.grants:
            raise ValueError("bearer token requires at least one typed authorization grant")
        self.application = DurableHTTPApplication(service, sql_engine=sql_engine)
        self.migration_router = migration_router
        self._token = token
        self._grants = grants
        try:
            super().__init__(server_address, _Handler)
        except BaseException:
            self.application.close()
            raise

    @property
    def effective_grants(self) -> GrantSet:
        return self._grants

    def authorized(self, authorization: str | None) -> bool:
        prefix = "Bearer "
        return (
            authorization is not None
            and authorization.startswith(prefix)
            and hmac.compare_digest(authorization[len(prefix) :], self._token)
        )

    def permits_project(self, action: Action, project_id: str) -> bool:
        requirement = Requirement(action, ResourceScope("project", project_id))
        return self._grants.permits(requirement).allowed

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            self.application.close()


class _Handler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(_REQUEST_READ_TIMEOUT_SECONDS)
        self._request_id = f"req-{uuid4().hex}"
        self._response_bytes: int | None = None

    def log_message(self, _format: str, *args: object) -> None:
        del args

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        """Emit one redacted JSON access event for every completed response."""
        try:
            status_code = int(code)
        except (TypeError, ValueError):
            status_code = 0
        outcome = "ERROR" if status_code >= 500 else "WARN" if status_code >= 400 else "OK"
        level = (
            logging.ERROR
            if outcome == "ERROR"
            else logging.WARNING
            if outcome == "WARN"
            else logging.INFO
        )
        request_path = urlsplit(self.path).path
        if request_path.startswith("/v1/jobs/"):
            segments = request_path.split("/")
            request_path = (
                "/v1/jobs/{job_id}/" + segments[4]
                if len(segments) == 5 and segments[4] in {"events", "evidence", "results", "cancel"}
                else "/v1/jobs/{job_id}"
            )
        elif request_path.startswith("/v1/workspaces/"):
            request_path = "/v1/workspaces/{workspace_id}"
        elif request_path.startswith("/v1/ml-studio/"):
            request_path = "/v1/ml-studio"
        elif request_path.startswith("/v1/") and request_path != "/v1/jobs":
            request_path = "/v1/other"
        elif request_path.startswith("/studio/"):
            request_path = "/studio/{asset}"
        response_bytes = getattr(self, "_response_bytes", None)
        event = {
            "timestamp": datetime.now(UTC)
            .isoformat(timespec="milliseconds")
            .replace("+00:00", "Z"),
            "level": logging.getLevelName(level),
            "outcome": outcome,
            "event": "http.request",
            "request_id": self._request_id,
            "method": self.command,
            "route": request_path,
            "status_code": status_code,
            "response_bytes": (
                response_bytes
                if response_bytes is not None
                else size
                if isinstance(size, int) and size >= 0
                else None
            ),
        }
        _ACCESS_LOGGER.log(level, json.dumps(event, separators=(",", ":"), ensure_ascii=False))

    def _ronin_server(self) -> RoninHTTPServer:
        return cast(RoninHTTPServer, self.server)

    def _write_json(self, status: HTTPStatus, payload: object) -> None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        self._response_bytes = len(body)
        self.send_response(status)
        self._send_security_headers(api=True)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_studio(self, path: str) -> bool:
        if path not in {"/studio", "/studio/"} and not path.startswith("/studio/"):
            return False
        relative = (
            "index.html" if path in {"/studio", "/studio/"} else path.removeprefix("/studio/")
        )
        if (
            not relative
            or ".." in Path(relative).parts
            or any(part.startswith(".") for part in Path(relative).parts)
        ):
            self._error(HTTPStatus.NOT_FOUND, "not_found", "Studio asset not found")
            return True
        asset_path = Path(relative)
        if asset_path.suffix not in _STUDIO_EXTENSIONS:
            self._error(HTTPStatus.NOT_FOUND, "not_found", "Studio asset not found")
            return True
        candidates = (
            Path(__file__).resolve().parents[2] / "web" / asset_path,
            Path("/usr/local/lib/ronin/web") / asset_path,
            Path(sys.prefix) / "share" / "ronin" / "web" / asset_path,
        )
        source = next((candidate for candidate in candidates if candidate.is_file()), candidates[0])
        try:
            body = source.read_bytes()
        except OSError:
            self._error(HTTPStatus.NOT_FOUND, "not_found", "Studio asset not found")
            return True
        self._response_bytes = len(body)
        media_type = (
            "text/html"
            if asset_path.suffix == ".html"
            else "text/javascript"
            if asset_path.suffix == ".js"
            else "text/css"
            if asset_path.suffix == ".css"
            else "image/png"
            if asset_path.suffix == ".png"
            else "application/json"
            if asset_path.suffix == ".json"
            else "image/webp"
            if asset_path.suffix == ".webp"
            else "image/svg+xml"
        )
        self.send_response(HTTPStatus.OK)
        self._send_security_headers(api=False)
        self.send_header(
            "Content-Type",
            f"{media_type}; charset=utf-8"
            if media_type.startswith("text/") or media_type == "image/svg+xml"
            else media_type,
        )
        self.send_header("Content-Length", str(len(body)))
        self.send_header(
            "Cache-Control",
            "no-cache"
            if asset_path.suffix in {".html", ".json", ".js", ".css"}
            else "public, max-age=3600",
        )
        if asset_path.suffix == ".svg":
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
                "frame-ancestors 'none'",
            )
        self.end_headers()
        self.wfile.write(body)
        return True

    def _send_security_headers(self, *, api: bool) -> None:
        self.send_header("X-Ronin-Request-Id", self._request_id)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        if api:
            self.send_header("Cache-Control", "no-store")

    def _error(self, status: HTTPStatus, code: str, message: str) -> None:
        self._write_json(
            status,
            {"error": {"code": code, "message": _safe_error_message(message)}},
        )

    def _require_auth(self) -> bool:
        if self._ronin_server().authorized(self.headers.get("Authorization")):
            return True
        self._error(HTTPStatus.UNAUTHORIZED, "unauthorized", "valid bearer authorization required")
        return False

    def _dispatch_migration(self, method: str, path: str) -> bool:
        router = self._ronin_server().migration_router
        if (
            router is None
            or not path.startswith("/v1/workspaces/")
            or "/migration/sessions" not in path
        ):
            return False
        segments = tuple(unquote(part) for part in path.split("/") if part)
        if len(segments) < 7 or segments[1] != "workspaces" or segments[3] != "projects":
            return False
        required_action = cast(Action, "read" if method == "GET" else "submit")
        if not self._ronin_server().permits_project(required_action, segments[4]):
            self._error(
                HTTPStatus.FORBIDDEN,
                "forbidden",
                "required authorization scope is not granted",
            )
            return True
        payload: object | None = None
        if method in {"POST", "PUT"}:
            try:
                if (
                    method == "PUT"
                    and "/source-artifacts/" in path
                    and self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
                    not in {"", "application/json"}
                ):
                    payload = self._read_bytes(max_bytes=_MAX_MIGRATION_ARTIFACT_BYTES)
                else:
                    payload = self._read_json()
            except (RequestReadTimeoutError, ValueError) as exc:
                self._error(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc))
                return True
        response = router.dispatch(method, path, payload, authorized=True)
        self._write_json(HTTPStatus(response.status), response.payload)
        return True

    def _require_project(self, action: Action, project_id: str) -> bool:
        if self._ronin_server().permits_project(action, project_id):
            return True
        self._error(
            HTTPStatus.FORBIDDEN,
            "forbidden",
            "required authorization scope is not granted",
        )
        return False

    def _require_visible_job(self, action: Action, job: Job | None) -> Job | None:
        if job is not None and self._ronin_server().permits_project(action, job.project_id):
            return job
        self._error(HTTPStatus.NOT_FOUND, "job_not_found", "job does not exist")
        return None

    def _read_json(self) -> object:
        if self.headers.get("Transfer-Encoding") is not None:
            raise ValueError("Transfer-Encoding request bodies are not supported")
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise ValueError("Content-Length is required")
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ValueError("Content-Length must be an integer") from exc
        if length < 0 or length > _MAX_REQUEST_BYTES:
            raise ValueError("request body exceeds configured byte limit")
        try:
            body = self.rfile.read(length)
        except TimeoutError as exc:
            raise RequestReadTimeoutError("request body read timed out") from exc
        try:
            return decode_canonical_json(body)
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError("request body must be valid canonical UTF-8 JSON") from exc

    def _read_bytes(self, *, max_bytes: int) -> bytes:
        if self.headers.get("Transfer-Encoding") is not None:
            raise ValueError("Transfer-Encoding request bodies are not supported")
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise ValueError("Content-Length is required")
        try:
            length = int(length_header)
        except ValueError as exc:
            raise ValueError("Content-Length must be an integer") from exc
        if length < 0 or length > max_bytes:
            raise ValueError("request body exceeds configured byte limit")
        try:
            body = self.rfile.read(length)
        except TimeoutError as exc:
            raise RequestReadTimeoutError("request body read timed out") from exc
        if len(body) != length:
            raise ValueError("request body ended before Content-Length")
        return body

    def do_POST(self) -> None:  # noqa: N802
        if not self._require_auth():
            return
        split = urlsplit(self.path)
        path = split.path
        if self._dispatch_migration("POST", path):
            return
        if path == "/v1/sql":
            if split.query:
                self._error(HTTPStatus.BAD_REQUEST, "invalid_request", "SQL does not accept query")
                return
            try:
                payload = self._read_json()
                if not isinstance(payload, dict):
                    raise ValueError("request body must be a JSON object")
                project = _submit_project(payload)
                if not self._require_project("read", project):
                    return
                response_payload = self._ronin_server().application.sql(payload)
            except SqlRelationUnavailableError:
                self._error(
                    HTTPStatus.NOT_FOUND,
                    "sql_relation_unavailable",
                    "SQL relation is unavailable",
                )
                return
            except LookupError:
                self._error(HTTPStatus.NOT_FOUND, "sql_unavailable", "SQL engine is not configured")
                return
            except DuckDbDependencyError:
                self._error(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    "sql_dependency_unavailable",
                    "SQL engine dependency is unavailable",
                )
                return
            except SqlTimeoutError as exc:
                self._error(HTTPStatus.GATEWAY_TIMEOUT, "sql_timeout", str(exc))
                return
            except SqlResultLimitError as exc:
                self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "sql_result_too_large", str(exc))
                return
            except SqlExecutionError:
                self._error(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    "sql_execution_failed",
                    "SQL backend execution failed",
                )
                return
            except RequestReadTimeoutError as exc:
                self._error(HTTPStatus.REQUEST_TIMEOUT, "request_timeout", str(exc))
                return
            except ServiceTimeoutError as exc:
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, "service_timeout", str(exc))
                return
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc))
                return
            self._write_json(HTTPStatus.OK, response_payload)
            return
        if path == "/v1/jobs":
            if split.query:
                self._error(
                    HTTPStatus.BAD_REQUEST, "invalid_request", "submit does not accept query"
                )
                return
            try:
                payload = self._read_json()
                project = _submit_project(payload)
                if not self._require_project("submit", project):
                    return
                if not self._require_project("execute", project):
                    return
                status, response_payload = self._ronin_server().application.submit(
                    payload, idempotency_key=self.headers.get("Idempotency-Key")
                )
            except IdempotencyConflict:
                self._error(
                    HTTPStatus.CONFLICT,
                    "idempotency_conflict",
                    "idempotency key already exists for a different request",
                )
                return
            except RequestReadTimeoutError as exc:
                self._error(HTTPStatus.REQUEST_TIMEOUT, "request_timeout", str(exc))
                return
            except ServiceTimeoutError as exc:
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, "service_timeout", str(exc))
                return
            except StorageBackpressureError:
                self._error(
                    HTTPStatus.SERVICE_UNAVAILABLE, "storage_backpressure", "server is busy"
                )
                return
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc))
                return
            self._write_json(status, response_payload)
            return

        prefix = "/v1/jobs/"
        suffix = "/cancel"
        if not path.startswith(prefix) or not path.endswith(suffix):
            self._error(HTTPStatus.NOT_FOUND, "not_found", "route not found")
            return
        encoded_job_id = path[len(prefix) : -len(suffix)]
        if not encoded_job_id or "/" in encoded_job_id or split.query:
            self._error(HTTPStatus.NOT_FOUND, "not_found", "route not found")
            return
        try:
            job_id = unquote(encoded_job_id, errors="strict")
            job = self._ronin_server().application.get_job(job_id)
            if self._require_visible_job("cancel", job) is None:
                return
            payload = self._ronin_server().application.cancel(job_id)
        except KeyError:
            self._error(HTTPStatus.NOT_FOUND, "job_not_found", "job does not exist")
            return
        except ServiceTimeoutError as exc:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "service_timeout", str(exc))
            return
        except StorageBackpressureError:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "storage_backpressure", "server is busy")
            return
        except (UnicodeError, ValueError):
            self._error(HTTPStatus.BAD_REQUEST, "invalid_job_id", "job id is invalid")
            return
        self._write_json(HTTPStatus.OK, payload)

    def do_PUT(self) -> None:  # noqa: N802
        if not self._require_auth():
            return
        path = urlsplit(self.path).path
        if self._dispatch_migration("PUT", path):
            return
        self._error(HTTPStatus.NOT_FOUND, "not_found", "route not found")

    def do_GET(self) -> None:  # noqa: N802
        if urlsplit(self.path).path == "/healthz":
            self._write_json(HTTPStatus.OK, {"status": "ok"})
            return
        if self._serve_studio(urlsplit(self.path).path):
            return
        if not self._require_auth():
            return
        split = urlsplit(self.path)
        path = split.path
        if self._dispatch_migration("GET", path):
            return
        if path == "/v1/jobs":
            try:
                query = _single_query_values(
                    split.query,
                    allowed=frozenset({"project", "state", "limit", "cursor"}),
                )
                project = query.get("project")
                if project is not None and not self._require_project("list", project):
                    return
                project_ids = None
                if project is None:
                    project_ids = self._ronin_server().effective_grants.exact_resource_ids(
                        "list", kind="project"
                    )
                page = self._ronin_server().application.list_jobs(
                    project=project,
                    project_ids=project_ids,
                    state=query.get("state"),
                    limit=query.get("limit"),
                    cursor=query.get("cursor"),
                )
                page_payload = _page_payload(page)
            except ServiceTimeoutError as exc:
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, "service_timeout", str(exc))
                return
            except StorageBackpressureError:
                self._error(
                    HTTPStatus.SERVICE_UNAVAILABLE, "storage_backpressure", "server is busy"
                )
                return
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc))
                return
            self._write_json(HTTPStatus.OK, page_payload)
            return

        prefix = "/v1/jobs/"
        events_suffix = "/events"
        if path.startswith(prefix) and path.endswith(events_suffix):
            encoded_job_id = path[len(prefix) : -len(events_suffix)]
            if not encoded_job_id or "/" in encoded_job_id:
                self._error(HTTPStatus.NOT_FOUND, "not_found", "route not found")
                return
            try:
                query = _single_query_values(split.query, allowed=frozenset({"since", "limit"}))
                job_id = unquote(encoded_job_id, errors="strict")
                job = self._ronin_server().application.get_job(job_id)
                if self._require_visible_job("events", job) is None:
                    return
                event_payload = self._ronin_server().application.events(
                    job_id, since=query.get("since"), limit=query.get("limit")
                )
            except ServiceTimeoutError as exc:
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, "service_timeout", str(exc))
                return
            except StorageBackpressureError:
                self._error(
                    HTTPStatus.SERVICE_UNAVAILABLE, "storage_backpressure", "server is busy"
                )
                return
            except UnicodeError:
                self._error(HTTPStatus.BAD_REQUEST, "invalid_job_id", "job id is invalid")
                return
            except ValueError as exc:
                self._error(HTTPStatus.BAD_REQUEST, "invalid_request", str(exc))
                return
            if event_payload is None:
                self._error(HTTPStatus.NOT_FOUND, "job_not_found", "job does not exist")
                return
            self._write_json(HTTPStatus.OK, event_payload)
            return

        evidence_suffix = "/evidence"
        if path.startswith(prefix) and path.endswith(evidence_suffix):
            encoded_job_id = path[len(prefix) : -len(evidence_suffix)]
            if not encoded_job_id or "/" in encoded_job_id or split.query:
                self._error(HTTPStatus.NOT_FOUND, "not_found", "route not found")
                return
            try:
                job_id = unquote(encoded_job_id, errors="strict")
                job = self._ronin_server().application.get_job(job_id)
                if self._require_visible_job("evidence:read", job) is None:
                    return
                evidence_payload = self._ronin_server().application.evidence(job_id)
            except ServiceTimeoutError as exc:
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, "service_timeout", str(exc))
                return
            except StorageBackpressureError:
                self._error(
                    HTTPStatus.SERVICE_UNAVAILABLE, "storage_backpressure", "server is busy"
                )
                return
            except (UnicodeError, ValueError):
                self._error(HTTPStatus.BAD_REQUEST, "invalid_job_id", "job id is invalid")
                return
            if evidence_payload is None:
                self._error(HTTPStatus.NOT_FOUND, "job_not_found", "job does not exist")
                return
            self._write_json(HTTPStatus.OK, evidence_payload)
            return

        results_suffix = "/results"
        if path.startswith(prefix) and path.endswith(results_suffix):
            encoded_job_id = path[len(prefix) : -len(results_suffix)]
            if not encoded_job_id or "/" in encoded_job_id or split.query:
                self._error(HTTPStatus.NOT_FOUND, "not_found", "route not found")
                return
            try:
                job_id = unquote(encoded_job_id, errors="strict")
                job = self._ronin_server().application.get_job(job_id)
                if self._require_visible_job("evidence:read", job) is None:
                    return
                results_payload = self._ronin_server().application.cell_results(job_id)
            except (ServiceTimeoutError, StorageBackpressureError) as exc:
                self._error(HTTPStatus.SERVICE_UNAVAILABLE, "service_unavailable", str(exc))
                return
            except (UnicodeError, ValueError):
                self._error(HTTPStatus.BAD_REQUEST, "invalid_job_id", "job id is invalid")
                return
            if results_payload is None:
                self._error(HTTPStatus.NOT_FOUND, "job_not_found", "job does not exist")
                return
            self._write_json(HTTPStatus.OK, results_payload)
            return

        if not path.startswith(prefix) or path == prefix:
            self._error(HTTPStatus.NOT_FOUND, "not_found", "route not found")
            return
        encoded_job_id = path[len(prefix) :]
        if "/" in encoded_job_id or split.query:
            self._error(HTTPStatus.NOT_FOUND, "not_found", "route not found")
            return
        try:
            job_id = unquote(encoded_job_id, errors="strict")
            job = self._ronin_server().application.get_job(job_id)
        except ServiceTimeoutError as exc:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "service_timeout", str(exc))
            return
        except StorageBackpressureError:
            self._error(HTTPStatus.SERVICE_UNAVAILABLE, "storage_backpressure", "server is busy")
            return
        except (UnicodeError, ValueError):
            self._error(HTTPStatus.BAD_REQUEST, "invalid_job_id", "job id is invalid")
            return
        visible_job = self._require_visible_job("read", job)
        if visible_job is None:
            return
        self._write_json(HTTPStatus.OK, _job_payload(visible_job))


__all__ = ("DurableHTTPApplication", "RoninHTTPServer", "SUPPORTED_ROUTES")
