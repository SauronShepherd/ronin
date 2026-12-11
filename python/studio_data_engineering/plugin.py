"""Ronin plugin boundary for Data Enginerring Studio."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Any, Literal, cast
from urllib.parse import parse_qs

from studio_core.operators import builtin_operator_catalog
from studio_core.plugins import (
    PluginContext,
    PluginDependency,
    PluginManifest,
    SurfaceContribution,
)
from studio_query_engine import DEFAULT_MAX_RESULT_BYTES, MAX_RESULT_BYTES, QueryRequest

from .compilations import SqliteCompilationStore
from .compiler import compile_pipeline
from .debugger import DebuggerService
from .execution import plan_pipeline_execution
from .ide import IdeCell
from .previews import preview_pipeline
from .query_execution import QueryTransport, execute_query
from .queryflux_execution import plan_queryflux_execution
from .queryflux_lifecycle import QueryFluxExecution
from .result_paging import page_query_result
from .revisions import RevisionApplication, RevisionArtifactStore, RevisionRecordStore
from .runtimes import QueryEngineRuntimeProvider
from .sdp_adapter import SdpProjectSource
from .worker import PipelineExecutionError, execute_pipeline_job

_LOGGER = logging.getLogger(__name__)


def _plugin_error(code: str, message: str) -> dict[str, object]:
    return {"error": {"code": code, "message": message}}


def _bounded_queryflux_int(value: object, name: str, *, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if not 1 <= value <= maximum:
        raise ValueError(f"{name} is outside the configured bound")
    return value


def _bounded_queryflux_text(value: object, name: str, *, maximum: int = 512) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(char in value for char in "\r\n\x00")
        or len(value) > maximum
    ):
        raise ValueError(f"{name} must be bounded trimmed single-line text")
    return value


class DataEnginerringStudioPlugin:
    manifest = PluginManifest(
        id="com.sauronshepherd.ronin.data-enginerring-studio",
        name="Data Enginerring Studio",
        version="0.1.0",
        plugin_api="1.0",
        host_requires=">=1,<2",
        edition="community",
        capabilities=(
            "data-engineering.projects.v1",
            "data-engineering.pipelines.v1",
            "data-engineering.ir.v1",
            "data-engineering.compiler.v1",
            "data-engineering.preview.v1",
            "data-engineering.quality.v1",
            "data-engineering.lineage.v1",
            "data-engineering.runtime-provider.v1",
        ),
        dependencies=(PluginDependency("com.sauronshepherd.ronin.workspaces"),),
        permissions=(
            "data-engineering:read",
            "data-engineering:write",
            "data-engineering:execute",
        ),
        isolation="in_process",
        critical=False,
        job_types=("data-engineering.pipeline-run.v1",),
        event_types=(
            "data-engineering.pipeline-revision-created.v1",
            "data-engineering.run-completed.v1",
            "data-engineering.schema-drift-detected.v1",
        ),
        migration_ids=("data-engineering.schema.v1",),
        surface_ids=(
            "data-engineering.health.v1",
            "data-engineering.validate.v1",
            "data-engineering.preview.v1",
            "data-engineering.debugger.create.v1",
            "data-engineering.debugger.get.v1",
            "data-engineering.debugger.breakpoint.v1",
        ),
        ui_entry="studio_data_engineering.ui",
        config_schema="studio_data_engineering/config.schema.json",
    )

    def __init__(self) -> None:
        self.started = False
        self.context: PluginContext | None = None
        self._revisions: RevisionApplication | None = None
        self._compilations: SqliteCompilationStore | None = None
        self._debugger = DebuggerService()
        self._queryflux_runtime: QueryEngineRuntimeProvider | None = None
        self._queryflux_transport: QueryTransport | None = None
        self._queryflux_evidence_store: Any | None = None
        self._queryflux_evidence_reference_store: Any | None = None
        self._queryflux_execution_store: Any | None = None
        self._queryflux_execution_canceller: Any | None = None
        self._queryflux_job_submitter: Any | None = None
        self._artifact_reference_barrier: Any | None = None

    def register(self, context: PluginContext) -> None:
        self.context = context
        configured_queryflux = context.services.get("queryflux_runtime_provider")
        if configured_queryflux is not None and not isinstance(
            configured_queryflux, QueryEngineRuntimeProvider
        ):
            raise TypeError("queryflux_runtime_provider must use the query-engine runtime adapter")
        self._queryflux_runtime = cast(QueryEngineRuntimeProvider | None, configured_queryflux)
        configured_transport = context.services.get("queryflux_transport")
        if configured_transport is not None and not all(
            hasattr(configured_transport, method) for method in ("submit", "poll", "cancel")
        ):
            raise TypeError("queryflux_transport must implement submit, poll, and cancel")
        self._queryflux_transport = cast(QueryTransport | None, configured_transport)
        artifact_store = context.services.get("artifact_store")
        self._queryflux_evidence_store = context.services.get(
            "queryflux_evidence_store", artifact_store
        )
        self._queryflux_evidence_reference_store = context.services.get(
            "queryflux_evidence_reference_store"
        )
        self._queryflux_execution_store = context.services.get("queryflux_execution_store")
        self._queryflux_execution_canceller = context.services.get("queryflux_execution_canceller")
        self._queryflux_job_submitter = context.services.get("queryflux_job_submitter")
        self._artifact_reference_barrier = context.services.get("artifact_reference_barrier")
        if artifact_store is not None:
            self._revisions = RevisionApplication(
                cast(RevisionArtifactStore, artifact_store),
                cast(RevisionRecordStore | None, context.services.get("revision_store")),
                artifact_reference_barrier=cast(
                    Any, context.services.get("artifact_reference_barrier")
                ),
            )
        compilation_store = context.services.get("compilation_store")
        if isinstance(compilation_store, SqliteCompilationStore):
            self._compilations = compilation_store
        context.contributions.add_route(
            "POST",
            "/v1/workspaces/{workspace_id}/projects/{project_id}/data-engineering/queryflux/executions",
            context.plugin_id,
            self.queryflux_execution_create,
            permission="data-engineering:execute",
        )
        context.contributions.add_route(
            "GET",
            "/v1/data-engineering/health",
            context.plugin_id,
            self.health,
            permission="data-engineering:read",
        )
        context.contributions.add_route(
            "GET",
            "/v1/data-engineering/queryflux/capabilities",
            context.plugin_id,
            self.queryflux_capabilities,
            permission="data-engineering:read",
        )
        context.contributions.add_route(
            "POST",
            "/v1/workspaces/{workspace_id}/projects/{project_id}/data-engineering/queryflux/execute",
            context.plugin_id,
            self.queryflux_execute,
            permission="data-engineering:execute",
        )
        context.contributions.add_route(
            "GET",
            "/v1/workspaces/{workspace_id}/projects/{project_id}/data-engineering/queryflux/executions/{run_id}/{attempt_id}",
            context.plugin_id,
            self.queryflux_execution_status,
            permission="data-engineering:read",
        )
        context.contributions.add_route(
            "POST",
            "/v1/workspaces/{workspace_id}/projects/{project_id}/data-engineering/queryflux/executions/{run_id}/{attempt_id}/cancel",
            context.plugin_id,
            self.queryflux_execution_cancel,
            permission="data-engineering:execute",
        )
        context.contributions.add_route(
            "GET",
            "/v1/workspaces/{workspace_id}/projects/{project_id}/data-engineering/queryflux/executions/{run_id}/{attempt_id}/results",
            context.plugin_id,
            self.queryflux_results,
            permission="data-engineering:read",
        )
        context.contributions.add_route(
            "POST",
            "/v1/data-engineering/debugger/sessions",
            context.plugin_id,
            self.debugger_create,
            permission="data-engineering:read",
        )
        context.contributions.add_route(
            "GET",
            "/v1/data-engineering/debugger/sessions/{session_id}",
            context.plugin_id,
            self.debugger_get,
            permission="data-engineering:read",
        )
        context.contributions.add_route(
            "POST",
            "/v1/data-engineering/debugger/sessions/{session_id}/breakpoints/{cell_id}",
            context.plugin_id,
            self.debugger_breakpoint,
            permission="data-engineering:read",
        )
        context.contributions.add_surface(
            SurfaceContribution(
                id="data-engineering.health.v1",
                plugin_id=context.plugin_id,
                namespace="data-engineering",
                command="health",
                operation_id="data-engineering.health.v1",
                capability="data-engineering.projects.v1",
                permission="data-engineering:read",
                path="/v1/data-engineering/health",
                method="GET",
                output_schema={"type": "object"},
            )
        )
        for contribution in (
            SurfaceContribution(
                id="data-engineering.debugger.create.v1",
                plugin_id=context.plugin_id,
                namespace="debugger",
                command="create",
                operation_id="data-engineering.debugger.create.v1",
                capability="data-engineering.pipelines.v1",
                permission="data-engineering:read",
                path="/v1/data-engineering/debugger/sessions",
                method="POST",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
            ),
            SurfaceContribution(
                id="data-engineering.debugger.get.v1",
                plugin_id=context.plugin_id,
                namespace="debugger",
                command="get",
                operation_id="data-engineering.debugger.get.v1",
                capability="data-engineering.pipelines.v1",
                permission="data-engineering:read",
                path="/v1/data-engineering/debugger/sessions/{session_id}",
                method="GET",
                output_schema={"type": "object"},
            ),
            SurfaceContribution(
                id="data-engineering.debugger.breakpoint.v1",
                plugin_id=context.plugin_id,
                namespace="debugger",
                command="breakpoint",
                operation_id="data-engineering.debugger.breakpoint.v1",
                capability="data-engineering.pipelines.v1",
                permission="data-engineering:read",
                path="/v1/data-engineering/debugger/sessions/{session_id}/breakpoints/{cell_id}",
                method="POST",
                output_schema={"type": "object"},
            ),
        ):
            context.contributions.add_surface(contribution)
        context.contributions.add_route(
            "GET",
            "/v1/data-engineering/runtimes",
            context.plugin_id,
            self.list_runtimes,
            permission="data-engineering:read",
        )
        context.contributions.add_surface(
            SurfaceContribution(
                id="data-engineering.validate.v1",
                plugin_id=context.plugin_id,
                namespace="data-engineering",
                command="validate",
                operation_id="data-engineering.validate.v1",
                capability="data-engineering.pipelines.v1",
                permission="data-engineering:read",
                path="/v1/data-engineering/pipelines/validate",
                method="POST",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
            )
        )
        context.contributions.add_route(
            "POST",
            "/v1/data-engineering/pipelines/validate",
            context.plugin_id,
            self.validate_pipeline,
            permission="data-engineering:read",
        )
        context.contributions.add_route(
            "POST",
            "/v1/data-engineering/pipelines/preview",
            context.plugin_id,
            self.preview_pipeline,
            permission="data-engineering:execute",
        )
        context.contributions.add_surface(
            SurfaceContribution(
                id="data-engineering.preview.v1",
                plugin_id=context.plugin_id,
                namespace="data-engineering",
                command="preview",
                operation_id="data-engineering.preview.v1",
                capability="data-engineering.preview.v1",
                permission="data-engineering:execute",
                path="/v1/data-engineering/pipelines/preview",
                method="POST",
                input_schema={"type": "object"},
                output_schema={"type": "object"},
            )
        )
        context.contributions.add_route(
            "POST",
            "/v1/data-engineering/pipelines/runs",
            context.plugin_id,
            self.submit_run,
            permission="data-engineering:execute",
        )
        context.contributions.add_route(
            "POST",
            "/v1/data-engineering/sdp/import",
            context.plugin_id,
            self.import_sdp,
            permission="data-engineering:write",
        )
        context.contributions.add_route(
            "GET",
            "/v1/data-engineering/compilations/{revision_key}/{runtime}",
            context.plugin_id,
            self.get_compilation,
            permission="data-engineering:read",
        )
        context.contributions.add_route(
            "GET",
            "/v1/data-engineering/outbox/pending",
            context.plugin_id,
            self.pending_events,
            permission="data-engineering:read",
        )
        context.contributions.add_job(
            "data-engineering.pipeline-run.v1",
            context.plugin_id,
            self.run_pipeline,
        )
        context.contributions.add_migration("data-engineering.schema.v1", context.plugin_id)
        context.contributions.add_ui(
            context.plugin_id,
            {
                "uiApi": "1.0",
                "entry": "/studio/data-enginerring-studio.html",
                "assets": {
                    "html": "/studio/data-enginerring-studio.html",
                    "javascript": "/studio/data-enginerring-studio.js",
                    "stylesheet": "/studio/data-enginerring-studio.css",
                },
                "navigation": [
                    {
                        "id": "data-enginerring-studio",
                        "label": "Data Enginerring Studio",
                        "route": "/data-enginerring-studio",
                        "permission": "data-engineering:read",
                    }
                ],
                "routes": [
                    "/data-enginerring-studio/projects",
                    "/data-enginerring-studio/designer",
                    "/data-enginerring-studio/code",
                    "/data-enginerring-studio/runs",
                    "/data-enginerring-studio/lineage",
                    "/data-enginerring-studio/runtimes",
                ],
            },
        )

    def debugger_create(self, *, body: object | None = None, **_kwargs: Any) -> dict[str, object]:
        if not isinstance(body, dict) or not isinstance(body.get("session_id"), str):
            raise ValueError("debugger session requires session_id")
        cells = tuple(
            IdeCell(str(item["cell_id"]), str(item.get("source", "")))
            for item in body.get("cells", [])
            if isinstance(item, dict) and "cell_id" in item
        )
        return self._debugger.create(str(body["session_id"]), cells).to_payload()

    def debugger_get(self, session_id: str, **_kwargs: Any) -> dict[str, object]:
        return self._debugger.get(session_id).to_payload()

    def debugger_breakpoint(
        self, session_id: str, cell_id: str, **_kwargs: Any
    ) -> dict[str, object]:
        return self._debugger.breakpoint(session_id, cell_id).to_payload()

    def startup(self) -> None:
        self.started = True

    def shutdown(self) -> None:
        self.started = False

    def list_runtimes(self, **_kwargs: Any) -> dict[str, object]:
        self._assert_ready()
        return {
            "items": [
                {
                    "id": "local-preview",
                    "kind": "preview",
                    "capabilities": ["batch", "sample", "schema-inference"],
                    "status": "planned",
                },
                {
                    "id": "spark-connect",
                    "kind": "spark-connect",
                    "capabilities": ["batch", "dataframe", "logical-plan"],
                    "status": "planned",
                },
                {
                    "id": "spark-sdp",
                    "kind": "spark-declarative-pipelines",
                    "capabilities": ["declarative", "batch", "streaming"],
                    "status": "planned",
                },
            ]
        }

    def queryflux_capabilities(self, **_kwargs: Any) -> dict[str, object]:
        """Expose safe provider status without leaking cluster configuration."""

        self._assert_ready()
        if self._queryflux_runtime is None:
            return {
                "profile": "queryflux",
                "provider": "queryflux",
                "status": "not_configured",
                "target": "provider-neutral query engine",
                "allowed_engines": [],
                "capabilities": {
                    "routing_trace": True,
                    "bounded_preview": True,
                    "cancellation": False,
                    "stable_result_paging": True,
                },
                "translation_policies": ["native_only", "best_effort"],
            }
        handshake = self._queryflux_runtime.handshake()
        capability_values = self._queryflux_runtime.capability_values()
        translation_policies = ["native_only", "best_effort"]
        if capability_values.get("strict_translation") is True:
            translation_policies.append("strict")
        return {
            "profile": "queryflux",
            "provider": handshake.provider,
            "provider_version": handshake.version,
            "status": "ready" if self._queryflux_runtime.is_healthy() else "degraded",
            "target": "provider-neutral query engine",
            "allowed_engines": list(
                self._queryflux_runtime.allowed_engines("queryflux")
                if "queryflux" in self._queryflux_runtime.profiles()
                else ()
            ),
            "capabilities": {
                **dict(capability_values),
                "cancellation": capability_values.get("cancel") is True,
                "stable_result_paging": True,
            },
            "translation_policies": translation_policies,
        }

    def queryflux_execute(
        self,
        *,
        workspace_id: str,
        project_id: str,
        body: object | None = None,
        **_kwargs: Any,
    ) -> dict[str, object]:
        """Execute one authorized QueryFlux query and persist durable evidence."""

        self._assert_ready()
        if (
            self._queryflux_runtime is None
            or self._queryflux_transport is None
            or self._queryflux_evidence_store is None
            or self._queryflux_evidence_reference_store is None
        ):
            raise LookupError(
                "queryflux execution and durable evidence references are not configured"
            )
        if not isinstance(body, dict):
            raise ValueError("queryflux execution body must be an object")
        allowed = {
            "sql",
            "parameters",
            "profile",
            "translation_policy",
            "max_rows",
            "page_size",
            "max_result_bytes",
            "engine",
            "run_id",
            "attempt_id",
        }
        if set(body) - allowed:
            raise ValueError("queryflux execution body contains unknown fields")
        required = ("sql", "profile", "engine", "run_id", "attempt_id")
        if any(
            not isinstance(body.get(name), str)
            or not body[name]
            or body[name] != body[name].strip()
            or len(body[name]) > 512
            or any(char in body[name] for char in "\r\n\x00")
            for name in required[1:]
        ):
            raise ValueError(
                "queryflux execution identifiers must be trimmed single-line text up to 512 chars"
            )
        if body.get("profile") != "queryflux":
            raise ValueError("queryflux execution profile must be queryflux")
        if any(
            not isinstance(value, str)
            or not value
            or value != value.strip()
            or len(value) > 512
            or any(char in value for char in "\r\n\x00")
            for value in (workspace_id, project_id)
        ):
            raise ValueError(
                "queryflux route identifiers must be trimmed single-line text up to 512 chars"
            )
        if not isinstance(body.get("sql"), str) or not str(body["sql"]).strip():
            raise ValueError("queryflux execution requires non-empty SQL text")
        max_rows = body.get("max_rows", 1_000)
        if isinstance(max_rows, bool) or not isinstance(max_rows, int):
            raise ValueError("max_rows must be an integer")
        page_size = body.get("page_size", 1_000)
        if isinstance(page_size, bool) or not isinstance(page_size, int):
            raise ValueError("page_size must be an integer")
        parameters = body.get("parameters", [])
        if not isinstance(parameters, list):
            raise ValueError("parameters must be an array")
        request = QueryRequest(
            cast(str, body["sql"]),
            cast(str, body["profile"]),
            cast(
                Literal["native_only", "best_effort", "strict"],
                str(body.get("translation_policy", "native_only")),
            ),
            max_rows,
            tuple(parameters),
            max_result_bytes=body.get("max_result_bytes", DEFAULT_MAX_RESULT_BYTES),
        )
        lifecycle = QueryFluxExecution(
            workspace_id, project_id, cast(str, body["run_id"]), cast(str, body["attempt_id"])
        )
        lifecycle_store = self._queryflux_execution_store
        if lifecycle_store is not None:
            create_if_absent = getattr(lifecycle_store, "create_if_absent", None)
            if callable(create_if_absent):
                lifecycle, created = create_if_absent(lifecycle)
            else:
                existing = lifecycle_store.get(
                    workspace_id, project_id, lifecycle.run_id, lifecycle.attempt_id
                )
                if existing is not None:
                    return _plugin_error(
                        "query_execution_conflict",
                        "QueryFlux execution attempt already exists",
                    )
                lifecycle = lifecycle_store.create(lifecycle)
                created = True
            if not created:
                return _plugin_error(
                    "query_execution_conflict", "QueryFlux execution attempt already exists"
                )
            lifecycle = lifecycle_store.transition(lifecycle.transition("running"))
        try:
            result = execute_query(
                self._queryflux_runtime,
                self._queryflux_transport,
                cast(Any, self._queryflux_evidence_store),
                request,
                engine=cast(str, body["engine"]),
                project_id=project_id,
                run_id=cast(str, body["run_id"]),
                attempt_id=cast(str, body["attempt_id"]),
                workspace_id=workspace_id,
                evidence_reference_store=cast(Any, self._queryflux_evidence_reference_store),
                artifact_reference_barrier=cast(Any, self._artifact_reference_barrier),
                page_size=page_size,
            )
        except Exception as error:
            if lifecycle_store is not None:
                lifecycle_store.transition(
                    lifecycle.transition("failed", failure_code=type(error).__name__)
                )
            raise
        if lifecycle_store is not None:
            terminal_state = cast(Any, result.status.state)
            if terminal_state == "succeeded":
                lifecycle_store.transition(lifecycle.transition("succeeded"))
            elif terminal_state == "cancelled":
                lifecycle_store.transition(lifecycle.transition("cancelled"))
            else:
                lifecycle_store.transition(
                    lifecycle.transition(
                        "failed", failure_code=result.status.message or "query_failed"
                    )
                )
        return {
            "status": result.status.state,
            "message": result.status.message,
            "selected_engine": result.selected_engine,
            "columns": list(result.page.columns) if result.page is not None else [],
            "rows": [list(row) for row in result.page.rows] if result.page is not None else [],
            "row_count": result.row_count,
            "next_cursor": result.next_cursor,
            "evidence": {
                "role": result.evidence_artifact.role,
                "digest": result.evidence_artifact.digest,
                "storage_ref": result.evidence_artifact.storage_ref,
            },
        }

    def queryflux_execution_status(
        self,
        *,
        workspace_id: str,
        project_id: str,
        run_id: str,
        attempt_id: str,
        **_kwargs: Any,
    ) -> dict[str, object]:
        """Read safe lifecycle metadata for one scoped QueryFlux attempt."""

        self._assert_ready()
        store = self._queryflux_execution_store
        if store is None:
            return _plugin_error(
                "query_execution_status_not_configured",
                "durable QueryFlux execution status is not configured",
            )
        execution = store.get(workspace_id, project_id, run_id, attempt_id)
        if execution is None:
            return _plugin_error("query_execution_not_found", "QueryFlux execution was not found")
        return {
            "workspace_id": execution.workspace_id,
            "project_id": execution.project_id,
            "run_id": execution.run_id,
            "attempt_id": execution.attempt_id,
            "state": execution.state,
            "cancel_requested": execution.cancel_requested,
            "failure_code": execution.failure_code,
        }

    def queryflux_execution_create(
        self,
        *,
        workspace_id: str,
        project_id: str,
        body: object | None = None,
        **_kwargs: Any,
    ) -> dict[str, object]:
        """Create one durable QueryFlux execution before worker dispatch."""

        self._assert_ready()
        store = self._queryflux_execution_store
        submitter = self._queryflux_job_submitter
        if store is None or not callable(submitter):
            return _plugin_error(
                "query_execution_not_configured",
                "durable QueryFlux creation and dispatch are not configured",
            )
        if not isinstance(body, dict):
            raise ValueError("queryflux execution body must be an object")
        _bounded_queryflux_text(body.get("sql"), "sql", maximum=1_000_000)
        for key in ("engine", "run_id", "attempt_id"):
            _bounded_queryflux_text(body.get(key), key)
        allowed = {
            "sql",
            "engine",
            "translation_policy",
            "max_rows",
            "page_size",
            "max_result_bytes",
            "parameters",
            "run_id",
            "attempt_id",
        }
        if set(body) - allowed:
            raise ValueError("queryflux execution body contains unknown fields")
        parameters = body.get("parameters", [])
        if not isinstance(parameters, list):
            raise ValueError("parameters must be an array")
        translation_policy = body.get("translation_policy", "native_only")
        if not isinstance(translation_policy, str) or translation_policy not in {
            "native_only",
            "best_effort",
            "strict",
        }:
            raise ValueError("translation_policy is unsupported")
        max_rows = _bounded_queryflux_int(
            body.get("max_rows", 1_000), "max_rows", maximum=1_000_000
        )
        page_size = _bounded_queryflux_int(
            body.get("page_size", 1_000), "page_size", maximum=10_000
        )
        max_result_bytes = _bounded_queryflux_int(
            body.get("max_result_bytes", DEFAULT_MAX_RESULT_BYTES),
            "max_result_bytes",
            maximum=MAX_RESULT_BYTES,
        )
        plan = plan_queryflux_execution(
            workspace_id=workspace_id,
            project_id=project_id,
            run_id=cast(str, body["run_id"]),
            attempt_id=cast(str, body["attempt_id"]),
            sql=cast(str, body["sql"]),
            engine=cast(str, body["engine"]),
            translation_policy=cast(str, translation_policy),
            max_rows=max_rows,
            page_size=page_size,
            max_result_bytes=max_result_bytes,
            parameters=parameters,
            now=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        )
        candidate = QueryFluxExecution(workspace_id, project_id, plan.run_id, plan.attempt_id)
        create_if_absent = getattr(store, "create_if_absent", None)
        if callable(create_if_absent):
            existing, created = create_if_absent(candidate)
        else:
            existing = store.get(workspace_id, project_id, plan.run_id, plan.attempt_id)
            if existing is None:
                existing = store.create(candidate)
                created = True
            else:
                created = False
        if created:
            try:
                submitter(plan.job, plan.run)
            except Exception:
                try:
                    current = store.get(workspace_id, project_id, plan.run_id, plan.attempt_id)
                    if current is not None and not current.terminal:
                        store.transition(
                            current.transition("failed", failure_code="dispatch_failed")
                        )
                except Exception:
                    _LOGGER.warning(
                        "unable to mark failed QueryFlux dispatch as terminal",
                        exc_info=True,
                    )
                return _plugin_error(
                    "query_execution_dispatch_unavailable",
                    "durable QueryFlux job dispatch is unavailable",
                )
        return {
            "id": f"{plan.run_id}/{plan.attempt_id}",
            "workspace_id": workspace_id,
            "project_id": project_id,
            "run_id": plan.run_id,
            "attempt_id": plan.attempt_id,
            "state": existing.state,
            "provider": "queryflux",
            "selected_engine": cast(str, body["engine"]),
        }

    def queryflux_execution_cancel(
        self,
        *,
        workspace_id: str,
        project_id: str,
        run_id: str,
        attempt_id: str,
        **_kwargs: Any,
    ) -> dict[str, object]:
        """Request cancellation only when a durable worker coordinator is present.

        The lifecycle store alone records intent; it cannot safely claim that a
        provider query was cancelled.  Fail closed until the worker coordinator
        can delegate and confirm ``transport.cancel(handle)``.
        """

        self._assert_ready()
        store = self._queryflux_execution_store
        if store is None:
            return _plugin_error(
                "query_execution_cancel_not_configured",
                "durable QueryFlux execution cancellation is not configured",
            )
        execution = store.get(workspace_id, project_id, run_id, attempt_id)
        if execution is None:
            return _plugin_error(
                "queryflux_execution_not_found", "QueryFlux execution was not found"
            )
        if execution.terminal:
            return {
                "workspace_id": execution.workspace_id,
                "project_id": execution.project_id,
                "run_id": execution.run_id,
                "attempt_id": execution.attempt_id,
                "state": execution.state,
                "cancel_requested": execution.cancel_requested,
                "failure_code": execution.failure_code,
            }
        coordinator = self._queryflux_execution_canceller
        if not callable(coordinator):
            return _plugin_error(
                "query_execution_cancel_unavailable",
                "QueryFlux cancellation requires a durable worker coordinator",
            )
        cancelled = coordinator(execution)
        if not isinstance(cancelled, QueryFluxExecution):
            raise TypeError("queryflux_execution_canceller must return QueryFluxExecution")
        return {
            "workspace_id": cancelled.workspace_id,
            "project_id": cancelled.project_id,
            "run_id": cancelled.run_id,
            "attempt_id": cancelled.attempt_id,
            "state": cancelled.state,
            "cancel_requested": cancelled.cancel_requested,
            "failure_code": cancelled.failure_code,
        }

    def queryflux_results(
        self,
        *,
        workspace_id: str,
        project_id: str,
        run_id: str,
        attempt_id: str,
        query: str | None = None,
        **_kwargs: Any,
    ) -> dict[str, object]:
        """Read a stable page from immutable, workspace-scoped query evidence."""

        self._assert_ready()
        reference_store = self._queryflux_evidence_reference_store
        artifact_store = self._queryflux_evidence_store
        if reference_store is None or artifact_store is None:
            return _plugin_error(
                "query_results_not_configured", "durable QueryFlux results are not configured"
            )
        get_bytes = getattr(artifact_store, "get_bytes_by_storage_ref", None)
        get_reference = getattr(reference_store, "get_evidence_reference", None)
        if not callable(get_bytes) or not callable(get_reference):
            return _plugin_error(
                "query_results_not_configured", "durable QueryFlux result reads are unavailable"
            )
        params = parse_qs(query or "", keep_blank_values=True)
        if set(params) - {"cursor", "page_size"}:
            raise ValueError("QueryFlux result requests accept only cursor and page_size")
        if any(len(values) != 1 for values in params.values()):
            raise ValueError("QueryFlux result parameters must not be repeated")
        raw_cursor = params.get("cursor", [None])[0]
        if "cursor" in params and not raw_cursor:
            raise ValueError("cursor must be non-empty when provided")
        cursor = raw_cursor
        raw_page_size = params.get("page_size", ["1000"])[0]
        if not raw_page_size.isascii() or not raw_page_size.isdigit():
            raise ValueError("page_size must be an integer")
        page_size = int(raw_page_size)
        reference = get_reference(
            workspace_id=workspace_id,
            project_id=project_id,
            run_id=run_id,
            attempt_id=attempt_id,
        )
        if reference is None:
            return _plugin_error("query_results_not_found", "QueryFlux results do not exist")
        digest = reference.get("digest")
        storage_ref = reference.get("storage_ref")
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
            or not isinstance(storage_ref, str)
        ):
            raise RuntimeError("stored QueryFlux evidence reference is invalid")
        try:
            evidence_bytes = get_bytes(storage_ref, digest=digest)
            evidence = json.loads(evidence_bytes)
        except (OSError, ValueError, TypeError) as exc:
            raise RuntimeError("stored QueryFlux evidence is unavailable or invalid") from exc
        if (
            not isinstance(evidence, dict)
            or evidence.get("version") != "data-engineering.query-engine-evidence.v1"
            or evidence.get("workspace_id") != workspace_id
            or evidence.get("project_id") != project_id
            or evidence.get("run_id") != run_id
            or evidence.get("attempt_id") != attempt_id
        ):
            raise RuntimeError("stored QueryFlux evidence identity does not match the request")
        status = evidence.get("status")
        if not isinstance(status, dict) or status.get("state") != "succeeded":
            return _plugin_error(
                "query_results_conflict", "results are available only for successful queries"
            )
        output = evidence.get("output")
        if not isinstance(output, dict):
            raise RuntimeError("stored QueryFlux result output is invalid")
        result_rows = output.get("rows")
        result_row_count = output.get("row_count")
        if (
            not isinstance(result_rows, list)
            or isinstance(result_row_count, bool)
            or not isinstance(result_row_count, int)
            or result_row_count != len(result_rows)
        ):
            raise RuntimeError("stored QueryFlux result rows are invalid")
        return dict(
            page_query_result(
                columns=output.get("columns"),
                rows=result_rows,
                digest=digest,
                cursor=cursor,
                page_size=page_size,
            )
        )

    def health(self, **_kwargs: Any) -> dict[str, object]:
        return {
            "plugin": self.manifest.id,
            "status": "ready" if self.started else "starting",
            "revision_store": self._revisions is not None,
            "compilation_store": self._compilations is not None,
            "runtimes": {
                "local-preview": "ready",
                "spark-connect": "external-provider",
                "spark-sdp": "external-provider",
            },
        }

    def validate_pipeline(self, *, body: object | None = None, **_kwargs: Any) -> dict[str, object]:
        self._assert_ready()
        if not isinstance(body, dict):
            raise ValueError("pipeline body must be an object")
        runtime = body.get("runtime", "local-preview")
        pipeline = body.get("pipeline", body)
        if not isinstance(runtime, str) or not isinstance(pipeline, dict):
            raise ValueError("runtime must be a string and pipeline must be an object")
        report = compile_pipeline(pipeline, runtime=runtime, catalog=builtin_operator_catalog())
        ir_digest = hashlib.sha256(
            json.dumps(pipeline, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        revision_key = str(body.get("revision_key", "unpersisted"))
        if self._compilations is not None:
            self._compilations.save_report_and_enqueue(
                revision_key=revision_key,
                ir_digest=ir_digest,
                report=report,
                event_id=f"compilation:{revision_key}:{runtime}:{ir_digest}",
                event_type="data-engineering.compilation-completed.v1",
                aggregate_key=revision_key,
                payload={
                    "revision_key": revision_key,
                    "runtime": runtime,
                    "ir_digest": ir_digest,
                    "portable": report.portable,
                },
            )
        return {
            "valid": report.portable,
            "contract": "data-engineering.ir.v1",
            "portable": report.portable,
            "runtime": report.runtime,
            "node_count": report.node_count,
            "edge_count": report.edge_count,
            "ir_digest": ir_digest,
            "diagnostics": [
                {
                    "code": item.code,
                    "message": item.message,
                    "path": item.path,
                    "severity": item.severity,
                }
                for item in report.diagnostics
            ],
        }

    def preview_pipeline(self, *, body: object | None = None, **_kwargs: Any) -> dict[str, object]:
        self._assert_ready()
        if not isinstance(body, dict):
            raise ValueError("pipeline body must be an object")
        pipeline = body.get("pipeline", body)
        fixtures = body.get("fixtures", {})
        row_limit = body.get("row_limit", 100)
        max_total_rows = body.get("max_total_rows", 10_000)
        if not isinstance(pipeline, dict):
            raise ValueError("pipeline must be an object")
        if not isinstance(fixtures, dict) or not all(
            isinstance(key, str) and isinstance(value, list) for key, value in fixtures.items()
        ):
            raise ValueError("fixtures must be an object of arrays")
        if not isinstance(row_limit, int) or isinstance(row_limit, bool):
            raise ValueError("row_limit must be an integer")
        if not isinstance(max_total_rows, int) or isinstance(max_total_rows, bool):
            raise ValueError("max_total_rows must be an integer")
        result = preview_pipeline(
            pipeline,
            fixtures=fixtures,
            row_limit=row_limit,
            max_total_rows=max_total_rows,
        )
        return {
            "status": "completed",
            "mode": "preview",
            "runtime": result.runtime,
            "rows_by_node": {key: list(rows) for key, rows in result.rows_by_node.items()},
            "metrics": dict(result.metrics),
            "diagnostics": list(result.diagnostics),
        }

    def submit_run(self, *, body: object | None = None, **_kwargs: Any) -> dict[str, object]:
        self._assert_ready()
        if not isinstance(body, dict):
            raise ValueError("pipeline run body must be an object")
        project_id = body.get("project_id")
        revision_key = body.get("revision_key")
        ir_digest = body.get("ir_digest")
        runtime = body.get("runtime", "local-preview")
        required = (project_id, revision_key, ir_digest, runtime)
        if not all(isinstance(value, str) for value in required):
            raise ValueError("project_id, revision_key, ir_digest and runtime are required strings")
        project_id = cast(str, project_id)
        revision_key = cast(str, revision_key)
        ir_digest = cast(str, ir_digest)
        runtime = cast(str, runtime)
        plan = plan_pipeline_execution(
            project_id=project_id,
            revision_key=revision_key,
            ir_digest=ir_digest,
            runtime=runtime,
            parameters=body.get("parameters") if isinstance(body.get("parameters"), dict) else None,
            now=body.get("now", "2026-09-19T00:00:00.000000Z"),
        )
        return {
            "status": "planned",
            "job_type": "data-engineering.pipeline-run.v1",
            "delegation": "jobs.execution.v1",
            "job_id": str(plan.job.id),
            "run_id": str(plan.run.id),
            "idempotency_key": plan.job.idempotency_key,
            "request_digest": plan.job.request_digest,
        }

    def import_sdp(
        self,
        *,
        body: object | None = None,
        idempotency_key: str | None = None,
        **_kwargs: Any,
    ) -> dict[str, object]:
        self._assert_ready()
        if not idempotency_key or not idempotency_key.strip():
            raise ValueError("Idempotency-Key is required")
        if not isinstance(body, dict):
            raise ValueError("import body must be an object")
        project_id = body.get("project_id")
        pipeline_id = body.get("pipeline_id")
        project_yaml = body.get("project_yaml")
        pipeline_documents = body.get("pipeline_documents", [])
        required = (project_id, pipeline_id, project_yaml)
        if not all(isinstance(value, str) and value.strip() for value in required):
            raise ValueError("project_id, pipeline_id and project_yaml are required strings")
        project_id = cast(str, project_id)
        pipeline_id = cast(str, pipeline_id)
        project_yaml = cast(str, project_yaml)
        if not isinstance(pipeline_documents, list):
            raise ValueError("pipeline_documents must be an array")
        documents: list[tuple[str, bytes]] = []
        for item in pipeline_documents:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("name"), str)
                or not isinstance(item.get("content"), str)
            ):
                raise ValueError("pipeline document requires string name and content")
            documents.append((item["name"], item["content"].encode("utf-8")))
        if self._revisions is None:
            raise RuntimeError("artifact store service is unavailable")
        expected_revision = body.get("expected_revision")
        record = self._revisions.import_sdp(
            project_id=project_id,
            pipeline_id=pipeline_id,
            source=SdpProjectSource(project_id, project_yaml.encode("utf-8"), tuple(documents)),
            expected_revision=expected_revision if isinstance(expected_revision, int) else None,
        )
        return {
            "project_id": record.project_id,
            "pipeline_id": record.pipeline_id,
            "revision": record.revision,
            "source_digest": record.source_digest,
            "project_artifact": record.project_artifact.storage_ref,
            "pipeline_artifacts": [
                {"name": name, "storage_ref": ref.storage_ref}
                for name, ref in record.pipeline_artifacts
            ],
            "metadata_artifact": record.metadata_artifact.storage_ref,
        }

    def get_compilation(self, revision_key: str, runtime: str, **_kwargs: Any) -> dict[str, object]:
        self._assert_ready()
        if self._compilations is None:
            raise RuntimeError("compilation store is unavailable")
        report = self._compilations.get_latest_report(revision_key=revision_key, runtime=runtime)
        if report is None:
            raise KeyError(f"compilation not found: {revision_key}/{runtime}")
        return dict(report)

    def pending_events(self, *, limit: int = 100, **_kwargs: Any) -> dict[str, object]:
        self._assert_ready()
        if self._compilations is None:
            raise RuntimeError("compilation store is unavailable")
        return {"items": list(self._compilations.pending_events(limit=limit))}

    def run_pipeline(self, payload: object | None = None, **_kwargs: Any) -> dict[str, object]:
        """Run a local-preview job; remote runtimes fail closed in the worker."""
        self._assert_ready()
        if not isinstance(payload, dict):
            raise ValueError("pipeline job payload must be an object")
        try:
            result = execute_pipeline_job(payload)
        except PipelineExecutionError as exc:
            return {
                "status": "failed",
                "error_code": exc.code,
                "message": str(exc),
                "retryable": exc.retryable,
            }
        return {
            "status": result.state,
            "runtime": result.runtime,
            "output": dict(result.output),
            "evidence": dict(result.evidence),
        }

    def _assert_ready(self) -> None:
        if not self.started:
            raise RuntimeError("Data Enginerring Studio plugin is not ready")


def factory() -> DataEnginerringStudioPlugin:
    return DataEnginerringStudioPlugin()


__all__ = ("DataEnginerringStudioPlugin", "factory")
