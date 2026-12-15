"""PostgreSQL scheduler persistence adapters."""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from studio_core import (
    EnvironmentDefinition,
    NodeId,
    TaskRun,
    TaskRunId,
    TaskRunState,
    Trigger,
    WorkflowDefinition,
    WorkflowId,
    WorkflowRun,
    WorkflowRunId,
    WorkflowRunState,
    WorkspaceId,
)
from studio_core.branching import BranchDecision, Scalar, evaluate_branch
from studio_core.scheduler_deployment import WorkflowDeploymentBinding
from studio_core.scheduler_events import (
    EventTriggerDefinition,
    SchedulerEventId,
)
from studio_core.scheduler_resources import ResourcePoolDefinition
from studio_orchestrator import (
    EvidenceAvailability,
    Instant,
    Job,
    JobId,
    JobState,
    LeaseToken,
    Run,
    RunId,
    StoredEvidenceRef,
)

from .environments import EnvironmentConflict
from .postgres_scheduler_backfills import PostgresSchedulerBackfillMixin
from .postgres_scheduler_schedule import PostgresSchedulerScheduleMixin
from .postgres_workflow import PostgresWorkflowBundleImportStore
from .scheduler import (
    WorkflowNotFound,
    WorkflowRunConflict,
    _task_run_id,
)
from .scheduler_controller import WorkflowDeploymentConflict
from .scheduler_events import (
    EventDelivery,
    SchedulerEventConflict,
    SchedulerEventRecord,
    _delivery_from_row,
    _event_from_row,
    _event_run_id,
)
from .scheduler_execution import (
    TaskExecutionIntent,
    TaskExecutionLink,
    TaskExecutionLinkConflict,
    _intent_from_row,
)
from .scheduler_fencing import ClaimedTask, TaskAttemptId
from .scheduler_timeout import TaskTimeoutRequest

_SCHEMA_VERSION = 10
_SCHEMA = """
CREATE TABLE ronin_workflow_runs (
    workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) ON DELETE CASCADE,
    workflow_run_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    trigger_key TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('pending','running','succeeded','failed','cancelling','cancelled')
    ),
    run_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_version BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (workspace_id, workflow_run_id),
    UNIQUE (workspace_id, workflow_id, trigger_key),
    FOREIGN KEY (workspace_id, workflow_id)
        REFERENCES ronin_workflows(workspace_id, workflow_id) ON DELETE CASCADE
);
CREATE TABLE ronin_task_runs (
    workspace_id TEXT NOT NULL,
    task_run_id TEXT NOT NULL,
    workflow_run_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    state TEXT NOT NULL CHECK (
        state IN ('pending','running','retry_wait','succeeded','failed','cancelled','blocked')
    ),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    row_version BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY (workspace_id, task_run_id),
    UNIQUE (workspace_id, workflow_run_id, node_id),
    FOREIGN KEY (workspace_id, workflow_run_id)
        REFERENCES ronin_workflow_runs(workspace_id, workflow_run_id) ON DELETE CASCADE
);
CREATE INDEX ronin_workflow_runs_state_idx
    ON ronin_workflow_runs(workspace_id, state, created_at, workflow_run_id);
CREATE INDEX ronin_task_runs_state_idx
    ON ronin_task_runs(workspace_id, state, created_at, task_run_id);
"""


class PostgresSchedulerSnapshotStore(
    PostgresSchedulerScheduleMixin,
    PostgresSchedulerBackfillMixin,
    PostgresWorkflowBundleImportStore,
):
    """PostgreSQL workflow/task, execution, event, backfill and schedule persistence.

    The HTTP adapter contract is complete for this store. Full daemon/controller restart,
    notification-provider qualification and broader operator conformance remain separate
    release gates.
    """

    def __init__(self, dsn: str, *, application_name: str = "ronin-scheduler-snapshots") -> None:
        super().__init__(dsn, application_name=application_name)
        # The control plane and streaming supervisor are threaded.  Keep the
        # event-session/batch state local to each worker so a connection and
        # its trigger cache cannot leak across concurrent stream runs.
        self._event_state = threading.local()
        self.migrate_scheduler()

    @contextmanager
    def event_session(self) -> Any:
        """Reuse one PostgreSQL session across independently committed batches."""
        session_connection = getattr(self._event_state, "session_connection", None)
        if session_connection is not None:
            yield session_connection
            return
        connection = self._connect()
        self._event_state.session_connection = connection
        try:
            yield connection
        finally:
            self._event_state.session_connection = None
            connection.close()

    @contextmanager
    def event_batch(self) -> Any:
        """Reuse one PostgreSQL connection while ingesting one stream microbatch."""
        batch_connection = getattr(self._event_state, "batch_connection", None)
        if batch_connection is not None:
            yield batch_connection
            return
        session_connection = getattr(self._event_state, "session_connection", None)
        connection = session_connection or self._connect()
        owns_connection = session_connection is None
        self._event_state.batch_connection = connection
        self._event_state.batch_workspaces = set()
        self._event_state.batch_triggers = {}
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            self._event_state.batch_connection = None
            self._event_state.batch_workspaces = set()
            self._event_state.batch_triggers = {}
            if owns_connection:
                connection.close()

    def migrate_scheduler(self) -> None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    ("ronin:postgres-scheduler-snapshots",),
                )
                cursor.execute(
                    "CREATE TABLE IF NOT EXISTS ronin_scheduler_schema_migrations "
                    "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
                )
                cursor.execute(
                    "SELECT COALESCE(MAX(version),0) AS version "
                    "FROM ronin_scheduler_schema_migrations"
                )
                current = int(cursor.fetchone()["version"])
                if current > _SCHEMA_VERSION:
                    raise RuntimeError(
                        f"PostgreSQL scheduler schema {current} is newer than supported "
                        f"{_SCHEMA_VERSION}"
                    )
                if current == 0:
                    cursor.execute(_SCHEMA)
                    cursor.execute(
                        "INSERT INTO ronin_scheduler_schema_migrations(version,applied_at) "
                        "VALUES (%s,%s)",
                        (
                            1,
                            datetime.now(UTC)
                            .isoformat(timespec="microseconds")
                            .replace("+00:00", "Z"),
                        ),
                    )
                    current = 1
                if current == 1:
                    cursor.execute(
                        "ALTER TABLE ronin_task_runs ADD COLUMN branch_decision_json TEXT"
                    )
                    cursor.execute(
                        "INSERT INTO ronin_scheduler_schema_migrations(version,applied_at) "
                        "VALUES (%s,%s)",
                        (
                            2,
                            datetime.now(UTC)
                            .isoformat(timespec="microseconds")
                            .replace("+00:00", "Z"),
                        ),
                    )
                    current = 2
                if current == 2:
                    cursor.execute("ALTER TABLE ronin_task_runs ADD COLUMN next_eligible_at TEXT")
                    cursor.execute(
                        "CREATE TABLE ronin_task_attempts ("
                        "workspace_id TEXT NOT NULL,task_attempt_id TEXT NOT NULL,"
                        "task_run_id TEXT NOT NULL,ordinal INTEGER NOT NULL CHECK (ordinal >= 1),"
                        "state TEXT NOT NULL CHECK "
                        "(state IN ('running','succeeded','failed','lost')),"
                        "lease_owner TEXT NOT NULL,lease_token TEXT NOT NULL,"
                        "lease_expires_at TEXT NOT NULL,heartbeat_at TEXT NOT NULL,"
                        "failure_code TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                        "pool_name TEXT,PRIMARY KEY(workspace_id,task_attempt_id),"
                        "UNIQUE(workspace_id,task_run_id,ordinal),"
                        "FOREIGN KEY(workspace_id,task_run_id) "
                        "REFERENCES ronin_task_runs(workspace_id,task_run_id) ON DELETE CASCADE)"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_task_attempts_active_idx "
                        "ON ronin_task_attempts(workspace_id,state,lease_expires_at,"
                        "task_attempt_id)"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_task_attempts_task_idx "
                        "ON ronin_task_attempts(workspace_id,task_run_id,ordinal)"
                    )
                    cursor.execute(
                        "CREATE TABLE ronin_scheduler_resource_pools ("
                        "workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) "
                        "ON DELETE CASCADE,pool_name TEXT NOT NULL,"
                        "capacity INTEGER NOT NULL CHECK (capacity >= 1),"
                        "created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                        "row_version BIGINT NOT NULL DEFAULT 0,PRIMARY KEY(workspace_id,pool_name))"
                    )
                    cursor.execute(
                        "INSERT INTO ronin_scheduler_schema_migrations(version,applied_at) "
                        "VALUES (%s,%s)",
                        (
                            3,
                            datetime.now(UTC)
                            .isoformat(timespec="microseconds")
                            .replace("+00:00", "Z"),
                        ),
                    )
                    current = 3
                if current == 3:
                    cursor.execute(
                        "CREATE TABLE ronin_task_execution_links ("
                        "workspace_id TEXT NOT NULL,task_attempt_id TEXT NOT NULL,"
                        "job_id TEXT NOT NULL,request_digest TEXT NOT NULL,"
                        "created_at TEXT NOT NULL,"
                        "PRIMARY KEY(workspace_id,task_attempt_id),UNIQUE(job_id),"
                        "FOREIGN KEY(workspace_id,task_attempt_id) REFERENCES "
                        "ronin_task_attempts(workspace_id,task_attempt_id) ON DELETE CASCADE)"
                    )
                    cursor.execute(
                        "CREATE TABLE ronin_task_execution_intents ("
                        "workspace_id TEXT NOT NULL,task_attempt_id TEXT NOT NULL,"
                        "job_id TEXT NOT NULL,run_id TEXT NOT NULL,project_id TEXT NOT NULL,"
                        "idempotency_key TEXT NOT NULL,request_digest TEXT NOT NULL,"
                        "target TEXT NOT NULL,parameters_json TEXT NOT NULL,"
                        "created_at TEXT NOT NULL,not_before TEXT NOT NULL,"
                        "PRIMARY KEY(workspace_id,task_attempt_id),UNIQUE(job_id),"
                        "FOREIGN KEY(workspace_id,task_attempt_id) REFERENCES "
                        "ronin_task_execution_links(workspace_id,task_attempt_id) "
                        "ON DELETE CASCADE)"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_task_execution_intents_order_idx "
                        "ON ronin_task_execution_intents(created_at,task_attempt_id)"
                    )
                    cursor.execute(
                        "INSERT INTO ronin_scheduler_schema_migrations(version,applied_at) "
                        "VALUES (%s,%s)",
                        (
                            4,
                            datetime.now(UTC)
                            .isoformat(timespec="microseconds")
                            .replace("+00:00", "Z"),
                        ),
                    )
                    current = 4
                if current == 4:
                    cursor.execute(
                        "CREATE TABLE ronin_event_triggers ("
                        "workspace_id TEXT NOT NULL, event_trigger_id TEXT NOT NULL,"
                        "workflow_id TEXT NOT NULL,definition_json TEXT NOT NULL,"
                        "created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                        "row_version BIGINT NOT NULL DEFAULT 0,"
                        "PRIMARY KEY(workspace_id,event_trigger_id),"
                        "FOREIGN KEY(workspace_id,workflow_id) REFERENCES "
                        "ronin_workflows(workspace_id,workflow_id) ON DELETE CASCADE)"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_event_triggers_match_idx "
                        "ON ronin_event_triggers(workspace_id,workflow_id,event_trigger_id)"
                    )
                    cursor.execute(
                        "CREATE TABLE ronin_scheduler_events ("
                        "workspace_id TEXT NOT NULL,event_id TEXT NOT NULL,"
                        "event_type TEXT NOT NULL,"
                        "source_ref TEXT,subject_ref TEXT,payload_digest TEXT NOT NULL,"
                        "occurred_at TEXT NOT NULL,received_at TEXT NOT NULL,"
                        "PRIMARY KEY(workspace_id,event_id))"
                    )
                    cursor.execute(
                        "CREATE TABLE ronin_scheduler_event_deliveries ("
                        "workspace_id TEXT NOT NULL,event_id TEXT NOT NULL,"
                        "event_trigger_id TEXT NOT NULL,workflow_id TEXT NOT NULL,"
                        "trigger_snapshot_json TEXT NOT NULL,workflow_run_id TEXT,"
                        "state TEXT NOT NULL CHECK (state IN ('pending','delivered')),"
                        "created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                        "PRIMARY KEY(workspace_id,event_id,event_trigger_id),"
                        "FOREIGN KEY(workspace_id,event_id) REFERENCES "
                        "ronin_scheduler_events(workspace_id,event_id) ON DELETE CASCADE,"
                        "FOREIGN KEY(workspace_id,workflow_id) REFERENCES "
                        "ronin_workflows(workspace_id,workflow_id) ON DELETE CASCADE)"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_scheduler_event_deliveries_pending_idx "
                        "ON ronin_scheduler_event_deliveries"
                        "(workspace_id,state,created_at,event_id,event_trigger_id)"
                    )
                    cursor.execute(
                        "INSERT INTO ronin_scheduler_schema_migrations(version,applied_at) "
                        "VALUES (%s,%s)",
                        (
                            5,
                            datetime.now(UTC)
                            .isoformat(timespec="microseconds")
                            .replace("+00:00", "Z"),
                        ),
                    )
                    current = 5
                if current == 5:
                    cursor.execute(
                        "CREATE TABLE ronin_scheduler_backfills ("
                        "workspace_id TEXT NOT NULL REFERENCES ronin_workspaces(workspace_id) "
                        "ON DELETE CASCADE,backfill_id TEXT NOT NULL,schedule_id TEXT NOT NULL,"
                        "start_at TEXT NOT NULL,end_at TEXT NOT NULL,state TEXT NOT NULL CHECK "
                        "(state IN ('pending','running','completed','cancelled')),"
                        "created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                        "row_version BIGINT NOT NULL DEFAULT 0,"
                        "PRIMARY KEY(workspace_id,backfill_id),"
                        "FOREIGN KEY(workspace_id,schedule_id) REFERENCES "
                        "ronin_schedules(workspace_id,schedule_id))"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_scheduler_backfills_state_idx "
                        "ON ronin_scheduler_backfills(workspace_id,state,created_at,backfill_id)"
                    )
                    cursor.execute(
                        "CREATE TABLE ronin_scheduler_backfill_plans ("
                        "workspace_id TEXT NOT NULL,backfill_id TEXT NOT NULL,"
                        "schedule_json TEXT NOT NULL,workflow_json TEXT NOT NULL,cursor_at TEXT,"
                        "max_concurrency INTEGER NOT NULL CHECK(max_concurrency >= 1),"
                        "generation_complete BOOLEAN NOT NULL DEFAULT FALSE,"
                        "created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                        "PRIMARY KEY(workspace_id,backfill_id),"
                        "FOREIGN KEY(workspace_id,backfill_id) REFERENCES "
                        "ronin_scheduler_backfills(workspace_id,backfill_id) ON DELETE CASCADE)"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_scheduler_backfill_plans_generation_idx "
                        "ON ronin_scheduler_backfill_plans"
                        "(workspace_id,generation_complete,updated_at,backfill_id)"
                    )
                    cursor.execute(
                        "CREATE TABLE ronin_scheduler_backfill_runs ("
                        "workspace_id TEXT NOT NULL,backfill_id TEXT NOT NULL,"
                        "logical_time TEXT NOT NULL,workflow_run_id TEXT NOT NULL,"
                        "state TEXT NOT NULL CHECK(state IN ('reserved','created')),"
                        "created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                        "PRIMARY KEY(workspace_id,backfill_id,logical_time),"
                        "UNIQUE(workspace_id,workflow_run_id),"
                        "FOREIGN KEY(workspace_id,backfill_id) REFERENCES "
                        "ronin_scheduler_backfills(workspace_id,backfill_id) ON DELETE CASCADE)"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_scheduler_backfill_runs_state_idx "
                        "ON ronin_scheduler_backfill_runs"
                        "(workspace_id,backfill_id,state,logical_time)"
                    )
                    cursor.execute(
                        "INSERT INTO ronin_scheduler_schema_migrations(version,applied_at) "
                        "VALUES (%s,%s)",
                        (
                            6,
                            datetime.now(UTC)
                            .isoformat(timespec="microseconds")
                            .replace("+00:00", "Z"),
                        ),
                    )
                    current = 6
                if current == 6:
                    cursor.execute(
                        "CREATE TABLE ronin_workflow_deployments ("
                        "workspace_id TEXT NOT NULL,workflow_id TEXT NOT NULL,"
                        "project_id TEXT NOT NULL,environment_id TEXT,binding_json TEXT NOT NULL,"
                        "created_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                        "row_version BIGINT NOT NULL DEFAULT 0,"
                        "PRIMARY KEY(workspace_id,workflow_id),"
                        "FOREIGN KEY(workspace_id,workflow_id) REFERENCES "
                        "ronin_workflows(workspace_id,workflow_id) ON DELETE CASCADE,"
                        "FOREIGN KEY(workspace_id,project_id) REFERENCES "
                        "ronin_projects(workspace_id,project_id) ON DELETE CASCADE,"
                        "FOREIGN KEY(workspace_id,environment_id) REFERENCES "
                        "ronin_environments(workspace_id,environment_id) ON DELETE RESTRICT)"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_workflow_deployments_project_idx "
                        "ON ronin_workflow_deployments(workspace_id,project_id,workflow_id)"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_workflow_deployments_environment_idx "
                        "ON ronin_workflow_deployments(workspace_id,environment_id,workflow_id)"
                    )
                    cursor.execute(
                        "INSERT INTO ronin_scheduler_schema_migrations(version,applied_at) "
                        "VALUES (%s,%s)",
                        (
                            7,
                            datetime.now(UTC)
                            .isoformat(timespec="microseconds")
                            .replace("+00:00", "Z"),
                        ),
                    )
                    current = 7
                if current == 7:
                    cursor.execute(
                        "CREATE TABLE ronin_task_timeout_requests ("
                        "workspace_id TEXT NOT NULL,task_attempt_id TEXT NOT NULL,job_id TEXT,"
                        "requested_at TEXT NOT NULL,PRIMARY KEY(workspace_id,task_attempt_id),"
                        "FOREIGN KEY(workspace_id,task_attempt_id) REFERENCES "
                        "ronin_task_attempts(workspace_id,task_attempt_id) ON DELETE CASCADE)"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_task_timeout_requests_job_idx "
                        "ON ronin_task_timeout_requests(job_id,workspace_id,task_attempt_id)"
                    )
                    cursor.execute(
                        "INSERT INTO ronin_scheduler_schema_migrations(version,applied_at) "
                        "VALUES (%s,%s)",
                        (
                            8,
                            datetime.now(UTC)
                            .isoformat(timespec="microseconds")
                            .replace("+00:00", "Z"),
                        ),
                    )
                    current = 8
                if current == 8:
                    cursor.execute(
                        "ALTER TABLE ronin_task_attempts "
                        "DROP CONSTRAINT ronin_task_attempts_state_check"
                    )
                    cursor.execute(
                        "ALTER TABLE ronin_task_attempts ADD CONSTRAINT "
                        "ronin_task_attempts_state_check CHECK "
                        "(state IN ('running','succeeded','failed','lost','cancelled'))"
                    )
                    cursor.execute(
                        "INSERT INTO ronin_scheduler_schema_migrations(version,applied_at) "
                        "VALUES (%s,%s)",
                        (
                            9,
                            datetime.now(UTC)
                            .isoformat(timespec="microseconds")
                            .replace("+00:00", "Z"),
                        ),
                    )
                    current = 9
                if current == 9:
                    cursor.execute(
                        "CREATE TABLE ronin_scheduler_schedule_cursors ("
                        "workspace_id TEXT NOT NULL,schedule_id TEXT NOT NULL,"
                        "last_evaluated_at TEXT NOT NULL,updated_at TEXT NOT NULL,"
                        "PRIMARY KEY(workspace_id,schedule_id),"
                        "FOREIGN KEY(workspace_id,schedule_id) REFERENCES "
                        "ronin_schedules(workspace_id,schedule_id) ON DELETE CASCADE)"
                    )
                    cursor.execute(
                        "CREATE TABLE ronin_scheduler_schedule_fires ("
                        "workspace_id TEXT NOT NULL,schedule_id TEXT NOT NULL,"
                        "scheduled_for TEXT NOT NULL,workflow_run_id TEXT NOT NULL,"
                        "created_at TEXT NOT NULL,"
                        "PRIMARY KEY(workspace_id,schedule_id,scheduled_for),"
                        "UNIQUE(workspace_id,workflow_run_id),"
                        "FOREIGN KEY(workspace_id,schedule_id) REFERENCES "
                        "ronin_schedules(workspace_id,schedule_id) ON DELETE CASCADE,"
                        "FOREIGN KEY(workspace_id,workflow_run_id) REFERENCES "
                        "ronin_workflow_runs(workspace_id,workflow_run_id) ON DELETE CASCADE)"
                    )
                    cursor.execute(
                        "CREATE INDEX ronin_scheduler_schedule_fires_run_idx "
                        "ON ronin_scheduler_schedule_fires(workspace_id,workflow_run_id)"
                    )
                    cursor.execute(
                        "INSERT INTO ronin_scheduler_schema_migrations(version,applied_at) "
                        "VALUES (%s,%s)",
                        (
                            10,
                            datetime.now(UTC)
                            .isoformat(timespec="microseconds")
                            .replace("+00:00", "Z"),
                        ),
                    )
                    current = 10
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _add_seconds(value: Instant, seconds: int) -> Instant:
        parsed = datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        return Instant((parsed + timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))

    def put_workflow_deployment(
        self,
        workspace_id: WorkspaceId,
        binding: WorkflowDeploymentBinding,
        *,
        now: Instant | str,
    ) -> WorkflowDeploymentBinding:
        """Persist a workspace-scoped workflow deployment binding."""
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "SELECT 1 FROM ronin_workflows WHERE workspace_id=%s AND workflow_id=%s",
                    (str(workspace_id), str(binding.workflow_id)),
                )
                if cursor.fetchone() is None:
                    raise WorkflowNotFound(str(binding.workflow_id))
                cursor.execute(
                    "SELECT archived_at FROM ronin_projects "
                    "WHERE workspace_id=%s AND project_id=%s",
                    (str(workspace_id), str(binding.project_id)),
                )
                project = cursor.fetchone()
                if project is None or project["archived_at"] is not None:
                    raise WorkflowDeploymentConflict(
                        "project is not registered and active in workspace"
                    )
                if binding.environment_id is not None:
                    cursor.execute(
                        "SELECT definition_json FROM ronin_environments "
                        "WHERE workspace_id=%s AND environment_id=%s",
                        (str(workspace_id), str(binding.environment_id)),
                    )
                    environment = cursor.fetchone()
                    if environment is None:
                        raise WorkflowDeploymentConflict("environment does not exist in workspace")
                    if EnvironmentDefinition.from_json(environment["definition_json"]).disabled:
                        raise EnvironmentConflict(
                            "cannot deploy workflow to a disabled environment"
                        )
                cursor.execute(
                    "INSERT INTO ronin_workflow_deployments("
                    "workspace_id,workflow_id,project_id,environment_id,binding_json,"
                    "created_at,updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT(workspace_id,workflow_id) DO UPDATE SET "
                    "project_id=EXCLUDED.project_id,environment_id=EXCLUDED.environment_id,"
                    "binding_json=EXCLUDED.binding_json,updated_at=EXCLUDED.updated_at,"
                    "row_version=ronin_workflow_deployments.row_version+1 "
                    "WHERE ronin_workflow_deployments.binding_json<>EXCLUDED.binding_json",
                    (
                        str(workspace_id),
                        str(binding.workflow_id),
                        str(binding.project_id),
                        None if binding.environment_id is None else str(binding.environment_id),
                        binding.to_json(),
                        str(current),
                        str(current),
                    ),
                )
            connection.commit()
            return binding
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_workflow_deployment(
        self, workspace_id: WorkspaceId, workflow_id: WorkflowId
    ) -> WorkflowDeploymentBinding | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT binding_json FROM ronin_workflow_deployments "
                    "WHERE workspace_id=%s AND workflow_id=%s",
                    (str(workspace_id), str(workflow_id)),
                )
                row = cursor.fetchone()
                return (
                    None
                    if row is None
                    else WorkflowDeploymentBinding.from_json(row["binding_json"])
                )
        finally:
            connection.close()

    def get_runnable_workflow_deployment(
        self, workspace_id: WorkspaceId, workflow_id: WorkflowId
    ) -> WorkflowDeploymentBinding | None:
        """Return a binding only while its project and optional environment are active."""
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT d.binding_json,p.archived_at,e.definition_json AS environment_json "
                    "FROM ronin_workflow_deployments d "
                    "JOIN ronin_projects p ON p.workspace_id=d.workspace_id "
                    "AND p.project_id=d.project_id "
                    "LEFT JOIN ronin_environments e ON e.workspace_id=d.workspace_id "
                    "AND e.environment_id=d.environment_id "
                    "WHERE d.workspace_id=%s AND d.workflow_id=%s",
                    (str(workspace_id), str(workflow_id)),
                )
                row = cursor.fetchone()
                if row is None or row["archived_at"] is not None:
                    return None
                binding = WorkflowDeploymentBinding.from_json(row["binding_json"])
                if binding.environment_id is not None:
                    if row["environment_json"] is None:
                        return None
                    if EnvironmentDefinition.from_json(row["environment_json"]).disabled:
                        return None
                return binding
        finally:
            connection.close()

    def postgres_execution_intent_dispatch_allowed(self, intent: TaskExecutionIntent) -> bool:
        """Check that an outbox intent still belongs to an active scheduler attempt."""
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT a.state AS attempt_state,t.state AS task_state,"
                    "w.state AS workflow_state FROM ronin_task_execution_intents i "
                    "JOIN ronin_task_attempts a ON a.workspace_id=i.workspace_id "
                    "AND a.task_attempt_id=i.task_attempt_id "
                    "JOIN ronin_task_runs t ON t.workspace_id=a.workspace_id "
                    "AND t.task_run_id=a.task_run_id "
                    "JOIN ronin_workflow_runs w ON w.workspace_id=t.workspace_id "
                    "AND w.workflow_run_id=t.workflow_run_id "
                    "WHERE i.workspace_id=%s AND i.task_attempt_id=%s AND i.job_id=%s",
                    (
                        str(intent.workspace_id),
                        str(intent.task_attempt_id),
                        str(intent.job.id),
                    ),
                )
                row = cursor.fetchone()
                return row is not None and (
                    row["attempt_state"] == "running"
                    and row["task_state"] == "running"
                    and row["workflow_state"] in {"pending", "running"}
                )
        finally:
            connection.close()

    def postgres_request_workflow_cancellation(
        self,
        workspace_id: WorkspaceId,
        workflow_run_id: WorkflowRunId,
        *,
        now: Instant | str,
    ) -> tuple[JobId, ...]:
        """Persist cancellation authority loss before returning linked Jobs."""
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                # Commit authority loss first so a task claimant holding a task
                # lock cannot deadlock against cancellation while both wait for
                # the workflow row.
                workflow = self._workflow_state(cursor, workspace_id, workflow_run_id)
                if workflow.state in {"succeeded", "failed", "cancelled"}:
                    connection.commit()
                    return ()
                if workflow.state != "cancelling":
                    self._write_workflow_state(
                        cursor, workspace_id, workflow, "cancelling", current
                    )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                # Existing attempts are then locked before their tasks, matching
                # the order used by lease fencing and timeout finalization.
                cursor.execute(
                    "SELECT a.task_run_id,a.task_attempt_id FROM ronin_task_attempts a "
                    "JOIN ronin_task_runs t ON t.workspace_id=a.workspace_id "
                    "AND t.task_run_id=a.task_run_id "
                    "WHERE a.workspace_id=%s AND t.workflow_run_id=%s AND a.state='running' "
                    "ORDER BY a.task_attempt_id FOR UPDATE OF a",
                    (str(workspace_id), str(workflow_run_id)),
                )
                attempts_by_task = {
                    row["task_run_id"]: row["task_attempt_id"] for row in cursor.fetchall()
                }
                cursor.execute(
                    "SELECT task_run_id,state FROM ronin_task_runs "
                    "WHERE workspace_id=%s AND workflow_run_id=%s "
                    "ORDER BY task_run_id FOR UPDATE",
                    (str(workspace_id), str(workflow_run_id)),
                )
                tasks = cursor.fetchall()
                workflow = self._workflow_state(cursor, workspace_id, workflow_run_id)
                outstanding: list[JobId] = []
                for task in tasks:
                    state = task["state"]
                    if state in {"succeeded", "failed", "cancelled"}:
                        continue
                    if state in {"pending", "retry_wait", "blocked"}:
                        cursor.execute(
                            "UPDATE ronin_task_runs SET state='cancelled',next_eligible_at=NULL,"
                            "updated_at=%s,row_version=row_version+1 "
                            "WHERE workspace_id=%s AND task_run_id=%s",
                            (str(current), str(workspace_id), task["task_run_id"]),
                        )
                        continue
                    if state != "running":
                        raise AssertionError(f"unsupported cancellable task state: {state}")

                    attempt_id = attempts_by_task.get(task["task_run_id"])
                    if attempt_id is None:
                        raise AssertionError("running task has no running task attempt")
                    cursor.execute(
                        "SELECT job_id FROM ronin_task_execution_intents "
                        "WHERE workspace_id=%s AND task_attempt_id=%s",
                        (str(workspace_id), attempt_id),
                    )
                    intent = cursor.fetchone()
                    if intent is not None:
                        outstanding.append(JobId(intent["job_id"]))
                        continue

                    cursor.execute(
                        "UPDATE ronin_task_attempts SET state='cancelled',failure_code=NULL,"
                        "updated_at=%s WHERE workspace_id=%s AND task_attempt_id=%s "
                        "AND state='running'",
                        (str(current), str(workspace_id), attempt_id),
                    )
                    cursor.execute(
                        "UPDATE ronin_task_runs SET state='cancelled',next_eligible_at=NULL,"
                        "updated_at=%s,row_version=row_version+1 WHERE workspace_id=%s "
                        "AND task_run_id=%s AND state='running'",
                        (str(current), str(workspace_id), task["task_run_id"]),
                    )

                cursor.execute(
                    "SELECT COUNT(*) AS count FROM ronin_task_runs WHERE workspace_id=%s "
                    "AND workflow_run_id=%s AND state NOT IN ('succeeded','failed','cancelled')",
                    (str(workspace_id), str(workflow_run_id)),
                )
                if int(cursor.fetchone()["count"]) == 0:
                    workflow = self._workflow_state(cursor, workspace_id, workflow_run_id)
                    if workflow.state == "cancelling":
                        self._write_workflow_state(
                            cursor, workspace_id, workflow, "cancelled", current
                        )
            connection.commit()
            return tuple(outstanding)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def postgres_cancel_unsubmitted_execution(
        self,
        workspace_id: WorkspaceId,
        job_id: JobId,
        *,
        now: Instant | str,
    ) -> bool:
        """Retire an outbox intent whose Job was never durably submitted."""
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT task_attempt_id FROM ronin_task_execution_intents "
                    "WHERE workspace_id=%s AND job_id=%s FOR UPDATE",
                    (str(workspace_id), str(job_id)),
                )
                intent = cursor.fetchone()
                if intent is None:
                    connection.commit()
                    return False
                attempt_id = intent["task_attempt_id"]
                cursor.execute(
                    "SELECT task_run_id FROM ronin_task_attempts "
                    "WHERE workspace_id=%s AND task_attempt_id=%s FOR UPDATE",
                    (str(workspace_id), attempt_id),
                )
                attempt = cursor.fetchone()
                if attempt is None:
                    raise AssertionError("execution intent references missing task attempt")
                cursor.execute(
                    "SELECT workflow_run_id,state FROM ronin_task_runs "
                    "WHERE workspace_id=%s AND task_run_id=%s FOR UPDATE",
                    (str(workspace_id), attempt["task_run_id"]),
                )
                task = cursor.fetchone()
                if task is None:
                    raise AssertionError("task attempt references missing task run")
                workflow_run_id = WorkflowRunId(task["workflow_run_id"])
                workflow = self._workflow_state(cursor, workspace_id, workflow_run_id)
                if workflow.state not in {"cancelling", "cancelled"}:
                    raise RuntimeError(
                        "cannot cancel unsubmitted execution without workflow cancellation"
                    )
                cursor.execute(
                    "UPDATE ronin_task_attempts SET state='cancelled',failure_code=NULL,"
                    "updated_at=%s WHERE workspace_id=%s AND task_attempt_id=%s "
                    "AND state='running'",
                    (str(current), str(workspace_id), attempt_id),
                )
                cursor.execute(
                    "UPDATE ronin_task_runs SET state='cancelled',next_eligible_at=NULL,"
                    "updated_at=%s,row_version=row_version+1 WHERE workspace_id=%s "
                    "AND task_run_id=%s AND state NOT IN ('succeeded','failed','cancelled')",
                    (str(current), str(workspace_id), attempt["task_run_id"]),
                )
                cursor.execute(
                    "DELETE FROM ronin_task_execution_intents "
                    "WHERE workspace_id=%s AND task_attempt_id=%s",
                    (str(workspace_id), attempt_id),
                )
                cursor.execute(
                    "DELETE FROM ronin_task_timeout_requests "
                    "WHERE workspace_id=%s AND task_attempt_id=%s",
                    (str(workspace_id), attempt_id),
                )
                cursor.execute(
                    "SELECT COUNT(*) AS count FROM ronin_task_runs WHERE workspace_id=%s "
                    "AND workflow_run_id=%s AND state NOT IN ('succeeded','failed','cancelled')",
                    (str(workspace_id), str(workflow_run_id)),
                )
                if int(cursor.fetchone()["count"]) == 0 and workflow.state == "cancelling":
                    self._write_workflow_state(cursor, workspace_id, workflow, "cancelled", current)
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def postgres_reconcile_cancelled_execution(
        self,
        workspace_id: WorkspaceId,
        attempt_id: TaskAttemptId,
        job: Job,
        *,
        now: Instant | str,
    ) -> bool:
        """Project a verified terminal Job cancellation into scheduler state."""
        if job.state is not JobState.CANCELLED:
            return False
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT job_id,request_digest FROM ronin_task_execution_intents "
                    "WHERE workspace_id=%s AND task_attempt_id=%s FOR UPDATE",
                    (str(workspace_id), str(attempt_id)),
                )
                intent = cursor.fetchone()
                if intent is None:
                    connection.commit()
                    return False
                if (
                    intent["job_id"] != str(job.id)
                    or intent["request_digest"] != job.request_digest
                ):
                    raise TaskExecutionLinkConflict("cancelled job does not match execution intent")
                cursor.execute(
                    "SELECT task_run_id FROM ronin_task_attempts "
                    "WHERE workspace_id=%s AND task_attempt_id=%s FOR UPDATE",
                    (str(workspace_id), str(attempt_id)),
                )
                attempt = cursor.fetchone()
                if attempt is None:
                    raise KeyError(str(attempt_id))
                cursor.execute(
                    "SELECT workflow_run_id,state FROM ronin_task_runs "
                    "WHERE workspace_id=%s AND task_run_id=%s FOR UPDATE",
                    (str(workspace_id), attempt["task_run_id"]),
                )
                task = cursor.fetchone()
                if task is None:
                    raise AssertionError("task attempt references missing task run")
                if task["state"] in {"succeeded", "failed", "cancelled"}:
                    connection.commit()
                    return True
                workflow_run_id = WorkflowRunId(task["workflow_run_id"])
                workflow = self._workflow_state(cursor, workspace_id, workflow_run_id)
                cursor.execute(
                    "UPDATE ronin_task_attempts SET state='cancelled',failure_code=NULL,"
                    "updated_at=%s WHERE workspace_id=%s AND task_attempt_id=%s",
                    (str(current), str(workspace_id), str(attempt_id)),
                )
                cursor.execute(
                    "UPDATE ronin_task_runs SET state='cancelled',next_eligible_at=NULL,"
                    "updated_at=%s,row_version=row_version+1 WHERE workspace_id=%s "
                    "AND task_run_id=%s",
                    (str(current), str(workspace_id), attempt["task_run_id"]),
                )
                cursor.execute(
                    "SELECT COUNT(*) AS count FROM ronin_task_runs WHERE workspace_id=%s "
                    "AND workflow_run_id=%s AND state NOT IN ('succeeded','failed','cancelled')",
                    (str(workspace_id), str(workflow_run_id)),
                )
                if int(cursor.fetchone()["count"]) == 0 and workflow.state == "cancelling":
                    self._write_workflow_state(cursor, workspace_id, workflow, "cancelled", current)
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def postgres_request_overdue_timeouts(
        self,
        *,
        now: Instant | str,
        limit: int = 100,
    ) -> tuple[TaskTimeoutRequest, ...]:
        if not 1 <= limit <= 1000:
            raise ValueError("timeout request limit must be between 1 and 1000")
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT a.workspace_id,a.task_attempt_id,a.created_at,t.node_id,"
                    "t.workflow_run_id,i.job_id,i.parameters_json "
                    "FROM ronin_task_attempts a "
                    "JOIN ronin_task_runs t ON t.workspace_id=a.workspace_id "
                    "AND t.task_run_id=a.task_run_id "
                    "JOIN ronin_workflow_runs w ON w.workspace_id=t.workspace_id "
                    "AND w.workflow_run_id=t.workflow_run_id "
                    "LEFT JOIN ronin_task_execution_intents i ON i.workspace_id=a.workspace_id "
                    "AND i.task_attempt_id=a.task_attempt_id "
                    "LEFT JOIN ronin_task_timeout_requests r ON r.workspace_id=a.workspace_id "
                    "AND r.task_attempt_id=a.task_attempt_id "
                    "WHERE a.state='running' AND t.state='running' AND w.state='running' "
                    "AND r.task_attempt_id IS NULL "
                    "ORDER BY a.created_at,a.task_attempt_id FOR UPDATE OF a SKIP LOCKED"
                )
                rows = cursor.fetchall()
                requested: list[TaskTimeoutRequest] = []
                for row in rows:
                    workspace_id = WorkspaceId(row["workspace_id"])
                    run = self._workflow_state(
                        cursor, workspace_id, WorkflowRunId(row["workflow_run_id"])
                    )
                    if run.state != "running":
                        continue
                    timeout_seconds = run.workflow_snapshot.policy_for(
                        NodeId(row["node_id"])
                    ).timeout_seconds
                    parameters_json = row["parameters_json"]
                    if parameters_json is not None:
                        try:
                            parameters = json.loads(parameters_json)
                        except (TypeError, ValueError) as exc:
                            raise ValueError(
                                "scheduler execution parameters are invalid JSON"
                            ) from exc
                        adapter_timeout = (
                            parameters.get("timeout_seconds")
                            if isinstance(parameters, dict)
                            else None
                        )
                        if adapter_timeout is not None:
                            if (
                                not isinstance(adapter_timeout, int)
                                or isinstance(adapter_timeout, bool)
                                or not 1 <= adapter_timeout <= 7 * 24 * 60 * 60
                            ):
                                raise ValueError("scheduler adapter timeout_seconds is invalid")
                            timeout_seconds = adapter_timeout
                    if timeout_seconds is None or current < self._add_seconds(
                        Instant(row["created_at"]), timeout_seconds
                    ):
                        continue
                    request = TaskTimeoutRequest(
                        workspace_id,
                        TaskAttemptId(row["task_attempt_id"]),
                        None if row["job_id"] is None else JobId(row["job_id"]),
                        current,
                    )
                    cursor.execute(
                        "INSERT INTO ronin_task_timeout_requests("
                        "workspace_id,task_attempt_id,job_id,requested_at) "
                        "VALUES (%s,%s,%s,%s) ON CONFLICT(workspace_id,task_attempt_id) "
                        "DO NOTHING RETURNING task_attempt_id",
                        (
                            str(request.workspace_id),
                            str(request.task_attempt_id),
                            None if request.job_id is None else str(request.job_id),
                            str(request.requested_at),
                        ),
                    )
                    if cursor.fetchone() is not None:
                        requested.append(request)
                        if len(requested) >= limit:
                            break
                connection.commit()
                return tuple(requested)
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def postgres_list_timeout_requests(self, *, limit: int = 100) -> tuple[TaskTimeoutRequest, ...]:
        if not 1 <= limit <= 1000:
            raise ValueError("timeout request limit must be between 1 and 1000")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT workspace_id,task_attempt_id,job_id,requested_at "
                    "FROM ronin_task_timeout_requests "
                    "ORDER BY requested_at,task_attempt_id LIMIT %s",
                    (limit,),
                )
                return tuple(
                    TaskTimeoutRequest(
                        WorkspaceId(row["workspace_id"]),
                        TaskAttemptId(row["task_attempt_id"]),
                        None if row["job_id"] is None else JobId(row["job_id"]),
                        Instant(row["requested_at"]),
                    )
                    for row in cursor.fetchall()
                )
        finally:
            connection.close()

    def postgres_timeout_requested(
        self, workspace_id: WorkspaceId, attempt_id: TaskAttemptId
    ) -> bool:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM ronin_task_timeout_requests "
                    "WHERE workspace_id=%s AND task_attempt_id=%s",
                    (str(workspace_id), str(attempt_id)),
                )
                return cursor.fetchone() is not None
        finally:
            connection.close()

    def postgres_clear_timeout_request(
        self, workspace_id: WorkspaceId, attempt_id: TaskAttemptId
    ) -> None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM ronin_task_timeout_requests "
                    "WHERE workspace_id=%s AND task_attempt_id=%s",
                    (str(workspace_id), str(attempt_id)),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def postgres_finalize_timed_out_attempt(
        self,
        request: TaskTimeoutRequest,
        *,
        now: Instant | str,
    ) -> bool:
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT job_id FROM ronin_task_timeout_requests "
                    "WHERE workspace_id=%s AND task_attempt_id=%s FOR UPDATE",
                    (str(request.workspace_id), str(request.task_attempt_id)),
                )
                marker = cursor.fetchone()
                if marker is None:
                    connection.commit()
                    return False
                marker_job = None if marker["job_id"] is None else JobId(marker["job_id"])
                if marker_job != request.job_id:
                    raise RuntimeError("timeout request job identity changed")
                cursor.execute(
                    "SELECT * FROM ronin_task_attempts "
                    "WHERE workspace_id=%s AND task_attempt_id=%s FOR UPDATE",
                    (str(request.workspace_id), str(request.task_attempt_id)),
                )
                attempt = cursor.fetchone()
                if attempt is None:
                    raise KeyError(str(request.task_attempt_id))
                cursor.execute(
                    "SELECT * FROM ronin_task_runs "
                    "WHERE workspace_id=%s AND task_run_id=%s FOR UPDATE",
                    (str(request.workspace_id), attempt["task_run_id"]),
                )
                task = cursor.fetchone()
                if task is None:
                    raise AssertionError("timeout attempt references missing task run")
                workflow = self._workflow_state(
                    cursor,
                    request.workspace_id,
                    WorkflowRunId(task["workflow_run_id"]),
                )
                if task["state"] not in {"succeeded", "failed", "cancelled"}:
                    if workflow.state == "cancelling":
                        cursor.execute(
                            "UPDATE ronin_task_attempts SET state='cancelled',failure_code=NULL,"
                            "updated_at=%s WHERE workspace_id=%s AND task_attempt_id=%s",
                            (str(current), str(request.workspace_id), str(request.task_attempt_id)),
                        )
                        cursor.execute(
                            "UPDATE ronin_task_runs SET state='cancelled',next_eligible_at=NULL,"
                            "updated_at=%s,row_version=row_version+1 "
                            "WHERE workspace_id=%s AND task_run_id=%s",
                            (str(current), str(request.workspace_id), task["task_run_id"]),
                        )
                        cursor.execute(
                            "SELECT COUNT(*) AS count FROM ronin_task_runs "
                            "WHERE workspace_id=%s AND workflow_run_id=%s "
                            "AND state NOT IN ('succeeded','failed','cancelled')",
                            (str(request.workspace_id), str(workflow.id)),
                        )
                        if int(cursor.fetchone()["count"]) == 0:
                            self._write_workflow_state(
                                cursor,
                                request.workspace_id,
                                workflow,
                                "cancelled",
                                current,
                            )
                    else:
                        cursor.execute(
                            "UPDATE ronin_task_attempts SET state='failed',"
                            "failure_code='timeout',updated_at=%s "
                            "WHERE workspace_id=%s AND task_attempt_id=%s",
                            (str(current), str(request.workspace_id), str(request.task_attempt_id)),
                        )
                        self._mark_failure_or_retry(
                            cursor,
                            request.workspace_id,
                            workflow,
                            task_run_id=TaskRunId(task["task_run_id"]),
                            node_id=NodeId(task["node_id"]),
                            attempt_ordinal=int(attempt["ordinal"]),
                            now=current,
                        )
                cursor.execute(
                    "DELETE FROM ronin_task_execution_intents "
                    "WHERE workspace_id=%s AND task_attempt_id=%s",
                    (str(request.workspace_id), str(request.task_attempt_id)),
                )
                cursor.execute(
                    "DELETE FROM ronin_task_timeout_requests "
                    "WHERE workspace_id=%s AND task_attempt_id=%s",
                    (str(request.workspace_id), str(request.task_attempt_id)),
                )
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def put_resource_pool(
        self,
        workspace_id: WorkspaceId,
        definition: ResourcePoolDefinition,
        *,
        now: Instant | str,
    ) -> ResourcePoolDefinition:
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "INSERT INTO ronin_scheduler_resource_pools "
                    "(workspace_id,pool_name,capacity,created_at,updated_at) "
                    "VALUES (%s,%s,%s,%s,%s) ON CONFLICT(workspace_id,pool_name) DO UPDATE "
                    "SET capacity=EXCLUDED.capacity,updated_at=EXCLUDED.updated_at,"
                    "row_version=ronin_scheduler_resource_pools.row_version+1 "
                    "WHERE ronin_scheduler_resource_pools.capacity "
                    "IS DISTINCT FROM EXCLUDED.capacity",
                    (
                        str(workspace_id),
                        definition.name,
                        definition.capacity,
                        str(current),
                        str(current),
                    ),
                )
            connection.commit()
            return definition
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_resource_pool(
        self, workspace_id: WorkspaceId, pool_name: str
    ) -> ResourcePoolDefinition | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pool_name,capacity FROM ronin_scheduler_resource_pools "
                    "WHERE workspace_id=%s AND pool_name=%s",
                    (str(workspace_id), pool_name),
                )
                row = cursor.fetchone()
            return (
                None
                if row is None
                else ResourcePoolDefinition(row["pool_name"], int(row["capacity"]))
            )
        finally:
            connection.close()

    def list_resource_pools(self, workspace_id: WorkspaceId) -> tuple[ResourcePoolDefinition, ...]:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pool_name,capacity FROM ronin_scheduler_resource_pools "
                    "WHERE workspace_id=%s ORDER BY pool_name",
                    (str(workspace_id),),
                )
                rows = cursor.fetchall()
            return tuple(
                ResourcePoolDefinition(row["pool_name"], int(row["capacity"])) for row in rows
            )
        finally:
            connection.close()

    def resource_pool_usage(self, workspace_id: WorkspaceId, pool_name: str) -> int:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT COUNT(*) AS count FROM ronin_task_attempts "
                    "WHERE workspace_id=%s AND pool_name=%s AND state='running'",
                    (str(workspace_id), pool_name),
                )
                row = cursor.fetchone()
            if row is None:
                raise AssertionError("resource pool usage query returned no row")
            return int(row["count"])
        finally:
            connection.close()

    @staticmethod
    def _predecessor_ids(run: WorkflowRun, node_id: NodeId) -> tuple[str, ...]:
        return tuple(
            sorted(
                edge.source.value
                for edge in run.workflow_snapshot.pipeline.edges
                if edge.target == node_id
            )
        )

    @staticmethod
    def _workflow_state(
        cursor: Any, workspace_id: WorkspaceId, run_id: WorkflowRunId
    ) -> WorkflowRun:
        cursor.execute(
            "SELECT run_json FROM ronin_workflow_runs WHERE workspace_id=%s "
            "AND workflow_run_id=%s FOR UPDATE",
            (str(workspace_id), str(run_id)),
        )
        row = cursor.fetchone()
        if row is None:
            raise KeyError(str(run_id))
        return WorkflowRun.from_json(row["run_json"])

    @staticmethod
    def _write_workflow_state(
        cursor: Any,
        workspace_id: WorkspaceId,
        run: WorkflowRun,
        state: WorkflowRunState,
        now: Instant,
    ) -> None:
        updated = replace(run, state=state)
        cursor.execute(
            "UPDATE ronin_workflow_runs SET state=%s,run_json=%s,updated_at=%s,"
            "row_version=row_version+1 WHERE workspace_id=%s AND workflow_run_id=%s",
            (state, updated.to_json(), str(now), str(workspace_id), str(run.id)),
        )

    @staticmethod
    def _finish_workflow_if_all_tasks_terminal_success(
        cursor: Any,
        workspace_id: WorkspaceId,
        run_id: WorkflowRunId,
        *,
        now: Instant,
    ) -> None:
        """Treat durably skipped (blocked) tasks as successful completion work."""

        run = PostgresSchedulerSnapshotStore._workflow_state(cursor, workspace_id, run_id)
        if run.state not in {"pending", "running"}:
            return
        cursor.execute(
            "SELECT COUNT(*) AS count FROM ronin_task_runs WHERE workspace_id=%s "
            "AND workflow_run_id=%s AND state NOT IN ('succeeded','blocked')",
            (str(workspace_id), str(run_id)),
        )
        if int(cursor.fetchone()["count"]) != 0:
            return
        PostgresSchedulerSnapshotStore._write_workflow_state(
            cursor, workspace_id, run, "succeeded", now
        )

    @staticmethod
    def _mark_failure_or_retry(
        cursor: Any,
        workspace_id: WorkspaceId,
        run: WorkflowRun,
        *,
        task_run_id: TaskRunId,
        node_id: NodeId,
        attempt_ordinal: int,
        now: Instant,
    ) -> None:
        policy = run.workflow_snapshot.policy_for(node_id)
        if attempt_ordinal < policy.retry.max_attempts:
            multiplier = 2 ** (attempt_ordinal - 1) if policy.retry.exponential_backoff else 1
            next_eligible = PostgresSchedulerSnapshotStore._add_seconds(
                now, policy.retry.delay_seconds * multiplier
            )
            cursor.execute(
                "UPDATE ronin_task_runs SET state='retry_wait',next_eligible_at=%s,updated_at=%s,"
                "row_version=row_version+1 "
                "WHERE workspace_id=%s AND task_run_id=%s",
                (str(next_eligible), str(now), str(workspace_id), str(task_run_id)),
            )
            return
        cursor.execute(
            "UPDATE ronin_task_runs SET state='failed',next_eligible_at=NULL,updated_at=%s,"
            "row_version=row_version+1 "
            "WHERE workspace_id=%s AND task_run_id=%s",
            (str(now), str(workspace_id), str(task_run_id)),
        )
        PostgresSchedulerSnapshotStore._write_workflow_state(
            cursor, workspace_id, run, "failed", now
        )

    def _reclaim_expired_in_transaction(self, cursor: Any, *, now: Instant) -> int:
        cursor.execute(
            "SELECT workspace_id,task_attempt_id,task_run_id,ordinal FROM ronin_task_attempts "
            "WHERE state='running' AND lease_expires_at<=%s "
            "ORDER BY workspace_id,task_attempt_id FOR UPDATE SKIP LOCKED",
            (str(now),),
        )
        attempts = cursor.fetchall()
        reclaimed = 0
        for attempt in attempts:
            workspace_id = WorkspaceId(attempt["workspace_id"])
            cursor.execute(
                "SELECT 1 FROM ronin_task_execution_intents "
                "WHERE workspace_id=%s AND task_attempt_id=%s",
                (str(workspace_id), attempt["task_attempt_id"]),
            )
            if cursor.fetchone() is not None:
                # The durable intent is the outbox record. A dispatcher can replay it
                # with the same Job id after restart, so this attempt must not be retried.
                continue
            cursor.execute(
                "SELECT workflow_run_id,node_id FROM ronin_task_runs "
                "WHERE workspace_id=%s AND task_run_id=%s FOR UPDATE",
                (str(workspace_id), attempt["task_run_id"]),
            )
            task = cursor.fetchone()
            if task is None:
                raise AssertionError("task attempt references missing task run")
            run = self._workflow_state(cursor, workspace_id, WorkflowRunId(task["workflow_run_id"]))
            cursor.execute(
                "UPDATE ronin_task_attempts SET state='lost',failure_code='lease_expired',"
                "updated_at=%s WHERE workspace_id=%s AND task_attempt_id=%s AND state='running'",
                (str(now), str(workspace_id), attempt["task_attempt_id"]),
            )
            self._mark_failure_or_retry(
                cursor,
                workspace_id,
                run,
                task_run_id=TaskRunId(attempt["task_run_id"]),
                node_id=NodeId(task["node_id"]),
                attempt_ordinal=int(attempt["ordinal"]),
                now=now,
            )
            reclaimed += 1
        return reclaimed

    def reclaim_expired(self, *, now: Instant | str) -> int:
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                reclaimed = self._reclaim_expired_in_transaction(cursor, now=current)
            connection.commit()
            return reclaimed
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def claim_next_task(
        self,
        *,
        owner: str,
        lease_token: LeaseToken,
        attempt_id: TaskAttemptId,
        lease_seconds: int,
        now: Instant | str,
        workspace_id: WorkspaceId | None = None,
    ) -> ClaimedTask | None:
        if not owner or owner != owner.strip():
            raise ValueError("task lease owner must be non-empty and trimmed")
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        current = Instant(now)
        expiry = self._add_seconds(current, lease_seconds)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._reclaim_expired_in_transaction(cursor, now=current)
                query = (
                    "SELECT t.workspace_id,t.task_run_id,t.workflow_run_id,t.node_id "
                    "FROM ronin_task_runs t JOIN ronin_workflow_runs w "
                    "ON w.workspace_id=t.workspace_id AND w.workflow_run_id=t.workflow_run_id "
                    "WHERE t.state IN ('pending','retry_wait') AND "
                    "(t.next_eligible_at IS NULL OR t.next_eligible_at<=%s) "
                    "AND w.state IN ('pending','running')"
                )
                params: list[object] = [str(current)]
                if workspace_id is not None:
                    query += " AND t.workspace_id=%s"
                    params.append(str(workspace_id))
                query += " ORDER BY w.created_at,w.workflow_run_id,t.created_at,t.task_run_id"
                cursor.execute(query, tuple(params))
                candidates = cursor.fetchall()
                blocked_workflows: set[tuple[WorkspaceId, WorkflowRunId]] = set()
                for candidate in candidates:
                    task_workspace = WorkspaceId(candidate["workspace_id"])
                    cursor.execute(
                        "SELECT state,attempt_count,next_eligible_at FROM ronin_task_runs "
                        "WHERE workspace_id=%s AND task_run_id=%s FOR UPDATE SKIP LOCKED",
                        (str(task_workspace), candidate["task_run_id"]),
                    )
                    task = cursor.fetchone()
                    if (
                        task is None
                        or task["state"] not in {"pending", "retry_wait"}
                        or (
                            task["next_eligible_at"] is not None
                            and task["next_eligible_at"] > str(current)
                        )
                    ):
                        continue
                    run = self._workflow_state(
                        cursor, task_workspace, WorkflowRunId(candidate["workflow_run_id"])
                    )
                    if run.state not in {"pending", "running"}:
                        continue
                    node_id = NodeId(candidate["node_id"])
                    predecessors = self._predecessor_ids(run, node_id)
                    if predecessors:
                        cursor.execute(
                            "SELECT node_id,state FROM ronin_task_runs WHERE workspace_id=%s "
                            "AND workflow_run_id=%s AND node_id=ANY(%s)",
                            (str(task_workspace), str(run.id), list(predecessors)),
                        )
                        states = {row["node_id"]: row["state"] for row in cursor.fetchall()}
                        predecessor_states = tuple(states.get(item) for item in predecessors)
                        if any(
                            state in {"failed", "cancelled", "blocked"}
                            for state in predecessor_states
                        ):
                            cursor.execute(
                                "UPDATE ronin_task_runs SET state='blocked',updated_at=%s,"
                                "row_version=row_version+1 "
                                "WHERE workspace_id=%s AND task_run_id=%s",
                                (str(current), str(task_workspace), candidate["task_run_id"]),
                            )
                            blocked_workflows.add((task_workspace, run.id))
                            continue
                        if any(state != "succeeded" for state in predecessor_states):
                            continue
                    max_concurrency = run.workflow_snapshot.max_concurrency
                    if max_concurrency is not None:
                        cursor.execute(
                            "SELECT COUNT(*) AS count FROM ronin_task_runs WHERE workspace_id=%s "
                            "AND workflow_run_id=%s AND state='running'",
                            (str(task_workspace), str(run.id)),
                        )
                        if int(cursor.fetchone()["count"]) >= max_concurrency:
                            continue
                    policy = run.workflow_snapshot.policy_for(node_id)
                    pool_name = policy.pool
                    if pool_name is not None:
                        cursor.execute(
                            "SELECT capacity FROM ronin_scheduler_resource_pools "
                            "WHERE workspace_id=%s AND pool_name=%s FOR UPDATE",
                            (str(task_workspace), pool_name),
                        )
                        pool = cursor.fetchone()
                        if pool is None:
                            continue
                        cursor.execute(
                            "SELECT COUNT(*) AS count FROM ronin_task_attempts "
                            "WHERE workspace_id=%s AND pool_name=%s AND state='running'",
                            (str(task_workspace), pool_name),
                        )
                        if int(cursor.fetchone()["count"]) >= int(pool["capacity"]):
                            continue
                    ordinal = int(task["attempt_count"]) + 1
                    if ordinal > policy.retry.max_attempts:
                        cursor.execute(
                            "UPDATE ronin_task_runs SET state='failed',updated_at=%s,"
                            "row_version=row_version+1 "
                            "WHERE workspace_id=%s AND task_run_id=%s",
                            (str(current), str(task_workspace), candidate["task_run_id"]),
                        )
                        self._write_workflow_state(cursor, task_workspace, run, "failed", current)
                        continue
                    cursor.execute(
                        "INSERT INTO ronin_task_attempts(workspace_id,task_attempt_id,task_run_id,"
                        "ordinal,state,lease_owner,lease_token,lease_expires_at,heartbeat_at,"
                        "failure_code,created_at,updated_at,pool_name) "
                        "VALUES (%s,%s,%s,%s,'running',%s,%s,%s,%s,NULL,%s,%s,%s)",
                        (
                            str(task_workspace),
                            str(attempt_id),
                            candidate["task_run_id"],
                            ordinal,
                            owner,
                            str(lease_token),
                            str(expiry),
                            str(current),
                            str(current),
                            str(current),
                            pool_name,
                        ),
                    )
                    cursor.execute(
                        "UPDATE ronin_task_runs SET state='running',attempt_count=%s,"
                        "next_eligible_at=NULL,updated_at=%s,row_version=row_version+1 "
                        "WHERE workspace_id=%s AND task_run_id=%s",
                        (ordinal, str(current), str(task_workspace), candidate["task_run_id"]),
                    )
                    if run.state == "pending":
                        self._write_workflow_state(cursor, task_workspace, run, "running", current)
                    for blocked_workspace, blocked_run_id in blocked_workflows:
                        self._finish_workflow_if_all_tasks_terminal_success(
                            cursor,
                            blocked_workspace,
                            blocked_run_id,
                            now=current,
                        )
                    connection.commit()
                    return ClaimedTask(
                        task_workspace,
                        run.id,
                        TaskRunId(candidate["task_run_id"]),
                        node_id,
                        attempt_id,
                        ordinal,
                        owner,
                        lease_token,
                        expiry,
                        pool_name,
                    )
                for blocked_workspace, blocked_run_id in blocked_workflows:
                    self._finish_workflow_if_all_tasks_terminal_success(
                        cursor,
                        blocked_workspace,
                        blocked_run_id,
                        now=current,
                    )
            connection.commit()
            return None
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def _active_attempt(
        self,
        cursor: Any,
        workspace_id: WorkspaceId,
        attempt_id: TaskAttemptId,
        *,
        owner: str,
        lease_token: LeaseToken,
        now: Instant,
    ) -> Any:
        cursor.execute(
            "SELECT * FROM ronin_task_attempts WHERE workspace_id=%s AND task_attempt_id=%s "
            "AND state='running' AND lease_owner=%s AND lease_token=%s AND lease_expires_at>%s "
            "FOR UPDATE",
            (str(workspace_id), str(attempt_id), owner, str(lease_token), str(now)),
        )
        attempt = cursor.fetchone()
        if attempt is None:
            raise ValueError("task attempt lease ownership lost")
        return attempt

    def heartbeat_task(
        self,
        workspace_id: WorkspaceId,
        attempt_id: TaskAttemptId,
        *,
        owner: str,
        lease_token: LeaseToken,
        lease_seconds: int,
        now: Instant | str,
    ) -> Instant:
        if lease_seconds < 1:
            raise ValueError("lease_seconds must be positive")
        current = Instant(now)
        expiry = self._add_seconds(current, lease_seconds)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._active_attempt(
                    cursor,
                    workspace_id,
                    attempt_id,
                    owner=owner,
                    lease_token=lease_token,
                    now=current,
                )
                cursor.execute(
                    "UPDATE ronin_task_attempts SET heartbeat_at=%s,lease_expires_at=%s,"
                    "updated_at=%s "
                    "WHERE workspace_id=%s AND task_attempt_id=%s",
                    (str(current), str(expiry), str(current), str(workspace_id), str(attempt_id)),
                )
            connection.commit()
            return expiry
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def complete_task(
        self,
        workspace_id: WorkspaceId,
        attempt_id: TaskAttemptId,
        *,
        owner: str,
        lease_token: LeaseToken,
        succeeded: bool,
        failure_code: str | None,
        now: Instant | str,
    ) -> None:
        current = Instant(now)
        if succeeded and failure_code is not None:
            raise ValueError("successful task attempt cannot include failure_code")
        if not succeeded and failure_code is None:
            raise ValueError("failed task attempt requires failure_code")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                attempt = self._active_attempt(
                    cursor,
                    workspace_id,
                    attempt_id,
                    owner=owner,
                    lease_token=lease_token,
                    now=current,
                )
                cursor.execute(
                    "SELECT workflow_run_id,node_id FROM ronin_task_runs "
                    "WHERE workspace_id=%s AND task_run_id=%s FOR UPDATE",
                    (str(workspace_id), attempt["task_run_id"]),
                )
                task = cursor.fetchone()
                if task is None:
                    raise AssertionError("task attempt references missing task run")
                run = self._workflow_state(
                    cursor, workspace_id, WorkflowRunId(task["workflow_run_id"])
                )
                attempt_state = "succeeded" if succeeded else "failed"
                cursor.execute(
                    "UPDATE ronin_task_attempts SET state=%s,failure_code=%s,updated_at=%s "
                    "WHERE workspace_id=%s AND task_attempt_id=%s",
                    (attempt_state, failure_code, str(current), str(workspace_id), str(attempt_id)),
                )
                if succeeded:
                    cursor.execute(
                        "UPDATE ronin_task_runs SET state='succeeded',next_eligible_at=NULL,"
                        "updated_at=%s,"
                        "row_version=row_version+1 "
                        "WHERE workspace_id=%s AND task_run_id=%s",
                        (str(current), str(workspace_id), attempt["task_run_id"]),
                    )
                    cursor.execute(
                        "SELECT COUNT(*) AS count FROM ronin_task_runs WHERE workspace_id=%s "
                        "AND workflow_run_id=%s AND state NOT IN ('succeeded','blocked')",
                        (str(workspace_id), str(run.id)),
                    )
                    if int(cursor.fetchone()["count"]) == 0:
                        self._write_workflow_state(cursor, workspace_id, run, "succeeded", current)
                else:
                    self._mark_failure_or_retry(
                        cursor,
                        workspace_id,
                        run,
                        task_run_id=TaskRunId(attempt["task_run_id"]),
                        node_id=NodeId(task["node_id"]),
                        attempt_ordinal=int(attempt["ordinal"]),
                        now=current,
                    )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def put_execution_intent(
        self,
        workspace_id: WorkspaceId,
        attempt_id: TaskAttemptId,
        *,
        job: Job,
        run: Run,
        owner: str,
        lease_token: LeaseToken,
        now: Instant | str,
    ) -> TaskExecutionIntent:
        """Persist a replayable execution outbox intent under the task lease fence."""
        current = Instant(now)
        intent = TaskExecutionIntent(workspace_id, attempt_id, job, run)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._active_attempt(
                    cursor,
                    workspace_id,
                    attempt_id,
                    owner=owner,
                    lease_token=lease_token,
                    now=current,
                )
                cursor.execute(
                    "SELECT job_id,request_digest FROM ronin_task_execution_links "
                    "WHERE workspace_id=%s AND task_attempt_id=%s FOR UPDATE",
                    (str(workspace_id), str(attempt_id)),
                )
                link = cursor.fetchone()
                if link is not None and (
                    link["job_id"] != str(job.id) or link["request_digest"] != job.request_digest
                ):
                    raise TaskExecutionLinkConflict(
                        "task attempt is already bound to different execution identity"
                    )
                if link is None:
                    cursor.execute(
                        "INSERT INTO ronin_task_execution_links"
                        "(workspace_id,task_attempt_id,job_id,request_digest,created_at) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (
                            str(workspace_id),
                            str(attempt_id),
                            str(job.id),
                            job.request_digest,
                            str(current),
                        ),
                    )
                cursor.execute(
                    "SELECT * FROM ronin_task_execution_intents "
                    "WHERE workspace_id=%s AND task_attempt_id=%s FOR UPDATE",
                    (str(workspace_id), str(attempt_id)),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    found = _intent_from_row(existing)
                    if found != intent:
                        raise TaskExecutionLinkConflict(
                            "task attempt already has a different execution intent"
                        )
                    connection.commit()
                    return found
                cursor.execute(
                    "INSERT INTO ronin_task_execution_intents"
                    "(workspace_id,task_attempt_id,job_id,run_id,project_id,idempotency_key,"
                    "request_digest,target,parameters_json,created_at,not_before) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        str(workspace_id),
                        str(attempt_id),
                        str(job.id),
                        str(run.id),
                        job.project_id,
                        job.idempotency_key,
                        job.request_digest,
                        job.target,
                        job.parameters_json,
                        str(job.created_at),
                        str(run.not_before),
                    ),
                )
            connection.commit()
            return intent
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_execution_link(
        self, workspace_id: WorkspaceId, attempt_id: TaskAttemptId
    ) -> TaskExecutionLink | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT job_id,request_digest FROM ronin_task_execution_links "
                    "WHERE workspace_id=%s AND task_attempt_id=%s",
                    (str(workspace_id), str(attempt_id)),
                )
                row = cursor.fetchone()
            connection.commit()
            return (
                None
                if row is None
                else TaskExecutionLink(
                    workspace_id,
                    attempt_id,
                    JobId(row["job_id"]),
                    row["request_digest"],
                )
            )
        finally:
            connection.close()

    def get_execution_intent(
        self, workspace_id: WorkspaceId, attempt_id: TaskAttemptId
    ) -> TaskExecutionIntent | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM ronin_task_execution_intents "
                    "WHERE workspace_id=%s AND task_attempt_id=%s",
                    (str(workspace_id), str(attempt_id)),
                )
                row = cursor.fetchone()
            connection.commit()
            return None if row is None else _intent_from_row(row)
        finally:
            connection.close()

    def read_task_evidence(
        self, workspace_id: WorkspaceId, attempt_id: TaskAttemptId
    ) -> tuple[StoredEvidenceRef, ...]:
        """Read Job evidence linked to one workspace-scoped scheduler attempt."""
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT e.* FROM ronin_task_execution_intents i "
                    "JOIN ronin_evidence_refs e ON e.run_id=i.run_id "
                    "WHERE i.workspace_id=%s AND i.task_attempt_id=%s "
                    "ORDER BY e.cell_id NULLS FIRST,e.role,e.availability,e.digest",
                    (str(workspace_id), str(attempt_id)),
                )
                rows = cursor.fetchall()
            connection.commit()
            return tuple(
                StoredEvidenceRef(
                    run_id=RunId(str(row["run_id"])),
                    cell_id=None if row["cell_id"] is None else str(row["cell_id"]),
                    role=str(row["role"]),
                    digest_algorithm=(
                        None if row["digest_algorithm"] is None else str(row["digest_algorithm"])
                    ),
                    digest=None if row["digest"] is None else str(row["digest"]),
                    media_type=None if row["media_type"] is None else str(row["media_type"]),
                    size_bytes=None if row["size_bytes"] is None else int(row["size_bytes"]),
                    storage_ref=None if row["storage_ref"] is None else str(row["storage_ref"]),
                    availability=EvidenceAvailability(str(row["availability"])),
                    unavailable_reason=(
                        None
                        if row["unavailable_reason"] is None
                        else str(row["unavailable_reason"])
                    ),
                )
                for row in rows
            )
        finally:
            connection.close()

    def list_execution_intents(self, *, limit: int = 100) -> tuple[TaskExecutionIntent, ...]:
        if not 1 <= limit <= 1000:
            raise ValueError("execution intent limit must be between 1 and 1000")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM ronin_task_execution_intents "
                    "ORDER BY created_at,task_attempt_id LIMIT %s",
                    (limit,),
                )
                rows = cursor.fetchall()
            connection.commit()
            return tuple(_intent_from_row(row) for row in rows)
        finally:
            connection.close()

    def list_active_execution_intents(self, *, limit: int = 100) -> tuple[TaskExecutionIntent, ...]:
        """List only intents whose task attempt is still actionable.

        Terminal intents remain durable for evidence, so controller scans must
        not let those retained rows consume the bounded dispatch window.
        """

        if not 1 <= limit <= 1000:
            raise ValueError("execution intent limit must be between 1 and 1000")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT i.* FROM ronin_task_execution_intents i "
                    "JOIN ronin_task_attempts a ON a.workspace_id=i.workspace_id "
                    "AND a.task_attempt_id=i.task_attempt_id AND a.state='running' "
                    "JOIN ronin_task_runs t ON t.workspace_id=a.workspace_id "
                    "AND t.task_run_id=a.task_run_id AND t.state='running' "
                    "ORDER BY i.created_at,i.task_attempt_id LIMIT %s",
                    (limit,),
                )
                rows = cursor.fetchall()
            connection.commit()
            return tuple(_intent_from_row(row) for row in rows)
        finally:
            connection.close()

    def reconcile_execution(
        self,
        workspace_id: WorkspaceId,
        attempt_id: TaskAttemptId,
        job: Job,
        *,
        now: Instant | str,
    ) -> bool:
        """Project a matching terminal Job result into the scheduler task state."""
        if job.state not in {JobState.SUCCEEDED, JobState.FAILED}:
            return False
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM ronin_task_attempts "
                    "WHERE workspace_id=%s AND task_attempt_id=%s FOR UPDATE",
                    (str(workspace_id), str(attempt_id)),
                )
                attempt = cursor.fetchone()
                if attempt is None:
                    raise KeyError(str(attempt_id))
                cursor.execute(
                    "SELECT * FROM ronin_task_execution_intents "
                    "WHERE workspace_id=%s AND task_attempt_id=%s FOR UPDATE",
                    (str(workspace_id), str(attempt_id)),
                )
                intent_row = cursor.fetchone()
                if intent_row is None:
                    raise KeyError(f"execution intent does not exist: {workspace_id}/{attempt_id}")
                intent = _intent_from_row(intent_row)
                if intent.job.id != job.id or intent.job.request_digest != job.request_digest:
                    raise TaskExecutionLinkConflict("terminal job does not match execution intent")
                cursor.execute(
                    "SELECT * FROM ronin_task_runs "
                    "WHERE workspace_id=%s AND task_run_id=%s FOR UPDATE",
                    (str(workspace_id), attempt["task_run_id"]),
                )
                task = cursor.fetchone()
                if task is None:
                    raise AssertionError("task attempt references missing task run")
                if task["state"] in {"succeeded", "failed"}:
                    connection.commit()
                    return True
                workflow = self._workflow_state(
                    cursor, workspace_id, WorkflowRunId(task["workflow_run_id"])
                )
                if job.state is JobState.SUCCEEDED:
                    cursor.execute(
                        "UPDATE ronin_task_attempts SET state='succeeded',failure_code=NULL,"
                        "updated_at=%s WHERE workspace_id=%s AND task_attempt_id=%s",
                        (str(current), str(workspace_id), str(attempt_id)),
                    )
                    cursor.execute(
                        "UPDATE ronin_task_runs SET state='succeeded',next_eligible_at=NULL,"
                        "updated_at=%s,row_version=row_version+1 "
                        "WHERE workspace_id=%s AND task_run_id=%s",
                        (str(current), str(workspace_id), task["task_run_id"]),
                    )
                    cursor.execute(
                        "SELECT COUNT(*) AS count FROM ronin_task_runs "
                        "WHERE workspace_id=%s AND workflow_run_id=%s "
                        "AND state NOT IN ('succeeded','blocked')",
                        (str(workspace_id), workflow.id.value),
                    )
                    if int(cursor.fetchone()["count"]) == 0:
                        self._write_workflow_state(
                            cursor, workspace_id, workflow, "succeeded", current
                        )
                else:
                    failure_code = job.failure_code or "execution_failed"
                    cursor.execute(
                        "UPDATE ronin_task_attempts SET state='failed',failure_code=%s,"
                        "updated_at=%s WHERE workspace_id=%s AND task_attempt_id=%s",
                        (failure_code, str(current), str(workspace_id), str(attempt_id)),
                    )
                    self._mark_failure_or_retry(
                        cursor,
                        workspace_id,
                        workflow,
                        task_run_id=TaskRunId(task["task_run_id"]),
                        node_id=NodeId(task["node_id"]),
                        attempt_ordinal=int(attempt["ordinal"]),
                        now=current,
                    )
            connection.commit()
            return True
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _lock_event_workspace(cursor: Any, workspace_id: WorkspaceId) -> None:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s),hashtext(%s))",
            (str(workspace_id), "ronin:scheduler-events"),
        )

    def put_event_trigger(
        self,
        workspace_id: WorkspaceId,
        definition: EventTriggerDefinition,
        *,
        now: Instant | str,
    ) -> EventTriggerDefinition:
        current = Instant(now)
        payload = definition.to_json()
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                self._lock_event_workspace(cursor, workspace_id)
                cursor.execute(
                    "SELECT 1 FROM ronin_workflows WHERE workspace_id=%s AND workflow_id=%s",
                    (str(workspace_id), str(definition.workflow_id)),
                )
                if cursor.fetchone() is None:
                    raise SchedulerEventConflict("event trigger workflow does not exist")
                cursor.execute(
                    "SELECT definition_json FROM ronin_event_triggers "
                    "WHERE workspace_id=%s AND event_trigger_id=%s FOR UPDATE",
                    (str(workspace_id), str(definition.id)),
                )
                existing = cursor.fetchone()
                if existing is None:
                    cursor.execute(
                        "INSERT INTO ronin_event_triggers"
                        "(workspace_id,event_trigger_id,workflow_id,definition_json,"
                        "created_at,updated_at) VALUES (%s,%s,%s,%s,%s,%s)",
                        (
                            str(workspace_id),
                            str(definition.id),
                            str(definition.workflow_id),
                            payload,
                            str(current),
                            str(current),
                        ),
                    )
                elif existing["definition_json"] != payload:
                    cursor.execute(
                        "UPDATE ronin_event_triggers SET workflow_id=%s,definition_json=%s,"
                        "updated_at=%s,row_version=row_version+1 "
                        "WHERE workspace_id=%s AND event_trigger_id=%s",
                        (
                            str(definition.workflow_id),
                            payload,
                            str(current),
                            str(workspace_id),
                            str(definition.id),
                        ),
                    )
            connection.commit()
            return definition
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def list_event_triggers(self, workspace_id: WorkspaceId) -> tuple[EventTriggerDefinition, ...]:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT definition_json FROM ronin_event_triggers "
                    "WHERE workspace_id=%s ORDER BY event_trigger_id",
                    (str(workspace_id),),
                )
                rows = cursor.fetchall()
            connection.commit()
            return tuple(EventTriggerDefinition.from_json(row["definition_json"]) for row in rows)
        finally:
            connection.close()

    def ingest_event(self, event: SchedulerEventRecord) -> tuple[EventDelivery, ...]:
        """Persist an event and freeze matching trigger snapshots exactly once."""
        batch_connection = getattr(self._event_state, "batch_connection", None)
        connection = batch_connection or self._connect()
        owns_connection = batch_connection is None
        try:
            with connection.cursor() as cursor:
                workspace_key = str(event.workspace_id)
                batch_workspaces: set[str] = cast(
                    set[str], getattr(self._event_state, "batch_workspaces", set())
                )
                if not owns_connection and workspace_key not in batch_workspaces:
                    self._require_active_workspace(cursor, event.workspace_id)
                    self._lock_event_workspace(cursor, event.workspace_id)
                    batch_workspaces.add(workspace_key)
                elif owns_connection:
                    self._require_active_workspace(cursor, event.workspace_id)
                    self._lock_event_workspace(cursor, event.workspace_id)
                cursor.execute(
                    "INSERT INTO ronin_scheduler_events"
                    "(workspace_id,event_id,event_type,source_ref,subject_ref,payload_digest,"
                    "occurred_at,received_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT (workspace_id,event_id) DO NOTHING RETURNING event_id",
                    (
                        str(event.workspace_id),
                        str(event.id),
                        event.event_type,
                        event.source_ref,
                        event.subject_ref,
                        event.payload_digest,
                        str(event.occurred_at),
                        str(event.received_at),
                    ),
                )
                inserted = cursor.fetchone() is not None
                if not inserted:
                    cursor.execute(
                        "SELECT * FROM ronin_scheduler_events "
                        "WHERE workspace_id=%s AND event_id=%s FOR UPDATE",
                        (str(event.workspace_id), str(event.id)),
                    )
                    existing = cursor.fetchone()
                    if existing is None:
                        raise SchedulerEventConflict("scheduler event disappeared during ingest")
                    if _event_from_row(existing) != event:
                        raise SchedulerEventConflict("scheduler event id has conflicting content")
                    cursor.execute(
                        "SELECT * FROM ronin_scheduler_event_deliveries "
                        "WHERE workspace_id=%s AND event_id=%s "
                        "ORDER BY event_trigger_id",
                        (str(event.workspace_id), str(event.id)),
                    )
                    rows = cursor.fetchall()
                    if owns_connection:
                        connection.commit()
                    return tuple(_delivery_from_row(row) for row in rows)
                workspace_key = str(event.workspace_id)
                batch_triggers = getattr(self._event_state, "batch_triggers", {})
                trigger_rows = batch_triggers.get(workspace_key)
                if trigger_rows is None:
                    cursor.execute(
                        "SELECT definition_json FROM ronin_event_triggers "
                        "WHERE workspace_id=%s ORDER BY event_trigger_id",
                        (workspace_key,),
                    )
                    trigger_rows = tuple(cursor.fetchall())
                    batch_triggers[workspace_key] = trigger_rows
                deliveries: list[EventDelivery] = []
                for row in trigger_rows:
                    definition = EventTriggerDefinition.from_json(row["definition_json"])
                    if not definition.matches(
                        event_type=event.event_type,
                        source_ref=event.source_ref,
                        subject_ref=event.subject_ref,
                    ):
                        continue
                    cursor.execute(
                        "INSERT INTO ronin_scheduler_event_deliveries"
                        "(workspace_id,event_id,event_trigger_id,workflow_id,"
                        "trigger_snapshot_json,workflow_run_id,state,created_at,updated_at) "
                        "VALUES (%s,%s,%s,%s,%s,NULL,'pending',%s,%s)",
                        (
                            str(event.workspace_id),
                            str(event.id),
                            str(definition.id),
                            str(definition.workflow_id),
                            definition.to_json(),
                            str(event.received_at),
                            str(event.received_at),
                        ),
                    )
                    deliveries.append(EventDelivery(event.workspace_id, event.id, definition))
            if owns_connection:
                connection.commit()
            return tuple(deliveries)
        except Exception:
            connection.rollback()
            raise
        finally:
            if owns_connection:
                # Direct event ingestion is the path used by the streaming
                # adapter.  It does not enter event_batch(), so do not let a
                # trigger snapshot leak into a later independently committed
                # batch (for example after a broker recovery).
                self._event_state.batch_workspaces = set()
                self._event_state.batch_triggers = {}
                connection.close()

    def ingest_events(
        self, events: tuple[SchedulerEventRecord, ...]
    ) -> tuple[tuple[EventDelivery, ...], ...]:
        """Persist a fresh stream micro-batch with grouped PostgreSQL writes."""
        if not events:
            return ()
        workspace_ids = {str(event.workspace_id) for event in events}
        if len(workspace_ids) != 1:
            raise ValueError("bulk scheduler event ingestion requires one workspace")
        workspace_id = events[0].workspace_id
        batch_connection = getattr(self._event_state, "batch_connection", None)
        connection = batch_connection or self._connect()
        owns_connection = batch_connection is None
        try:
            event_ids = [str(event.id) for event in events]
            with connection.cursor() as probe:
                probe.execute(
                    "SELECT event_id FROM ronin_scheduler_events "
                    "WHERE workspace_id=%s AND event_id = ANY(%s::text[])",
                    (str(workspace_id), event_ids),
                )
                has_replay = bool(probe.fetchall())
            if has_replay:
                if owns_connection:
                    connection.rollback()
                return tuple(self.ingest_event(event) for event in events)
            with connection.cursor() as cursor:
                workspace_key = str(workspace_id)
                batch_workspaces: set[str] = cast(
                    set[str], getattr(self._event_state, "batch_workspaces", set())
                )
                if not owns_connection and workspace_key not in batch_workspaces:
                    self._require_active_workspace(cursor, workspace_id)
                    self._lock_event_workspace(cursor, workspace_id)
                    batch_workspaces.add(workspace_key)
                elif owns_connection:
                    self._require_active_workspace(cursor, workspace_id)
                    self._lock_event_workspace(cursor, workspace_id)
                cursor.executemany(
                    "INSERT INTO ronin_scheduler_events"
                    "(workspace_id,event_id,event_type,source_ref,subject_ref,payload_digest,"
                    "occurred_at,received_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    [
                        (
                            workspace_key,
                            str(event.id),
                            event.event_type,
                            event.source_ref,
                            event.subject_ref,
                            event.payload_digest,
                            str(event.occurred_at),
                            str(event.received_at),
                        )
                        for event in events
                    ],
                )
                batch_triggers = getattr(self._event_state, "batch_triggers", {})
                trigger_rows = batch_triggers.get(workspace_key)
                if trigger_rows is None:
                    cursor.execute(
                        "SELECT definition_json FROM ronin_event_triggers "
                        "WHERE workspace_id=%s ORDER BY event_trigger_id",
                        (workspace_key,),
                    )
                    trigger_rows = tuple(cursor.fetchall())
                    batch_triggers[workspace_key] = trigger_rows
                deliveries: list[list[EventDelivery]] = [[] for _event in events]
                delivery_rows: list[tuple[object, ...]] = []
                for index, event in enumerate(events):
                    for row in trigger_rows:
                        definition = EventTriggerDefinition.from_json(row["definition_json"])
                        if not definition.matches(
                            event_type=event.event_type,
                            source_ref=event.source_ref,
                            subject_ref=event.subject_ref,
                        ):
                            continue
                        delivery_rows.append(
                            (
                                workspace_key,
                                str(event.id),
                                str(definition.id),
                                str(definition.workflow_id),
                                definition.to_json(),
                                str(event.received_at),
                                str(event.received_at),
                            )
                        )
                        deliveries[index].append(EventDelivery(workspace_id, event.id, definition))
                if delivery_rows:
                    cursor.executemany(
                        "INSERT INTO ronin_scheduler_event_deliveries"
                        "(workspace_id,event_id,event_trigger_id,workflow_id,"
                        "trigger_snapshot_json,workflow_run_id,state,created_at,updated_at) "
                        "VALUES (%s,%s,%s,%s,%s,NULL,'pending',%s,%s)",
                        delivery_rows,
                    )
            if owns_connection:
                connection.commit()
            return tuple(tuple(item) for item in deliveries)
        except Exception:
            connection.rollback()
            raise
        finally:
            if owns_connection:
                # ingest_events() is also callable without event_batch().
                # Its trigger snapshot is valid only for this transaction.
                self._event_state.batch_workspaces = set()
                self._event_state.batch_triggers = {}
                connection.close()

    def get_event(
        self, workspace_id: WorkspaceId, event_id: SchedulerEventId
    ) -> SchedulerEventRecord | None:
        batch_connection = getattr(self._event_state, "batch_connection", None)
        connection = batch_connection or self._connect()
        owns_connection = batch_connection is None
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM ronin_scheduler_events WHERE workspace_id=%s AND event_id=%s",
                    (str(workspace_id), str(event_id)),
                )
                row = cursor.fetchone()
            if owns_connection:
                connection.commit()
            return None if row is None else _event_from_row(row)
        finally:
            if owns_connection:
                connection.close()

    def list_pending_deliveries(
        self, workspace_id: WorkspaceId, *, limit: int = 100
    ) -> tuple[EventDelivery, ...]:
        if not 1 <= limit <= 1000:
            raise ValueError("event delivery limit must be between 1 and 1000")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM ronin_scheduler_event_deliveries "
                    "WHERE workspace_id=%s AND state='pending' "
                    "ORDER BY created_at,event_id,event_trigger_id LIMIT %s",
                    (str(workspace_id), limit),
                )
                rows = cursor.fetchall()
            connection.commit()
            return tuple(_delivery_from_row(row) for row in rows)
        finally:
            connection.close()

    def list_event_deliveries(
        self, workspace_id: WorkspaceId, *, limit: int = 100
    ) -> tuple[EventDelivery, ...]:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError("event delivery limit must be between 1 and 1000")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM ronin_scheduler_event_deliveries "
                    "WHERE workspace_id=%s "
                    "ORDER BY created_at,event_id,event_trigger_id LIMIT %s",
                    (str(workspace_id), limit),
                )
                rows = cursor.fetchall()
            connection.commit()
            return tuple(_delivery_from_row(row) for row in rows)
        finally:
            connection.close()

    def deliver_event(self, delivery: EventDelivery, *, now: Instant | str) -> EventDelivery:
        if delivery.state != "pending" or delivery.workflow_run_id is not None:
            raise ValueError("only pending event deliveries can be delivered")
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM ronin_scheduler_event_deliveries "
                    "WHERE workspace_id=%s AND event_id=%s AND event_trigger_id=%s",
                    (
                        str(delivery.workspace_id),
                        str(delivery.event_id),
                        str(delivery.trigger.id),
                    ),
                )
                row = cursor.fetchone()
            connection.commit()
        finally:
            connection.close()
        if row is None:
            raise KeyError(str(delivery.trigger.id))
        stored = _delivery_from_row(row)
        if stored.trigger != delivery.trigger:
            raise SchedulerEventConflict("event delivery trigger differs from frozen snapshot")
        if stored.state == "delivered":
            return stored
        event = self.get_event(delivery.workspace_id, delivery.event_id)
        if event is None:
            raise KeyError(str(delivery.event_id))
        trigger = Trigger(
            "event",
            f"event:{delivery.event_id}:{stored.trigger.id}",
            source_ref=event.source_ref or f"event-type:{event.event_type}",
        )
        run = self.create_run(
            delivery.workspace_id,
            _event_run_id(delivery.workspace_id, delivery.event_id, stored.trigger.id),
            stored.trigger.workflow_id,
            trigger,
            now=now,
        )
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._lock_event_workspace(cursor, delivery.workspace_id)
                cursor.execute(
                    "SELECT * FROM ronin_scheduler_event_deliveries "
                    "WHERE workspace_id=%s AND event_id=%s AND event_trigger_id=%s "
                    "FOR UPDATE",
                    (
                        str(delivery.workspace_id),
                        str(delivery.event_id),
                        str(delivery.trigger.id),
                    ),
                )
                row = cursor.fetchone()
                if row is None:
                    raise KeyError(str(stored.trigger.id))
                if row["state"] == "delivered":
                    existing = _delivery_from_row(row)
                    if existing.trigger != stored.trigger:
                        raise SchedulerEventConflict(
                            "event delivery trigger differs from frozen snapshot"
                        )
                    if existing.workflow_run_id != run.id:
                        raise SchedulerEventConflict(
                            "event delivery maps to conflicting workflow run"
                        )
                    connection.commit()
                    return existing
                cursor.execute(
                    "UPDATE ronin_scheduler_event_deliveries SET state='delivered',"
                    "workflow_run_id=%s,updated_at=%s WHERE workspace_id=%s AND event_id=%s "
                    "AND event_trigger_id=%s",
                    (
                        str(run.id),
                        str(Instant(now)),
                        str(delivery.workspace_id),
                        str(delivery.event_id),
                        str(stored.trigger.id),
                    ),
                )
            connection.commit()
            return EventDelivery(
                delivery.workspace_id,
                delivery.event_id,
                stored.trigger,
                run.id,
                "delivered",
            )
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def create_run(
        self,
        workspace_id: WorkspaceId,
        run_id: WorkflowRunId,
        workflow_id: WorkflowId,
        trigger: Trigger,
        *,
        now: Instant | str,
    ) -> WorkflowRun:
        current = Instant(now)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                self._require_active_workspace(cursor, workspace_id)
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s),hashtext(%s))",
                    (str(workspace_id), str(run_id)),
                )
                cursor.execute(
                    "SELECT definition_json FROM ronin_workflows "
                    "WHERE workspace_id=%s AND workflow_id=%s FOR UPDATE",
                    (str(workspace_id), str(workflow_id)),
                )
                workflow_row = cursor.fetchone()
                if workflow_row is None:
                    raise WorkflowNotFound(str(workflow_id))
                workflow = WorkflowDefinition.from_json(workflow_row["definition_json"])
                cursor.execute(
                    "SELECT run_json FROM ronin_workflow_runs "
                    "WHERE workspace_id=%s AND workflow_id=%s AND trigger_key=%s FOR UPDATE",
                    (str(workspace_id), str(workflow_id), trigger.key),
                )
                existing_trigger = cursor.fetchone()
                if existing_trigger is not None:
                    existing = WorkflowRun.from_json(existing_trigger["run_json"])
                    if existing.trigger != trigger:
                        raise WorkflowRunConflict(
                            "trigger key already exists with different trigger content"
                        )
                    connection.commit()
                    return existing

                cursor.execute(
                    "SELECT 1 FROM ronin_workflow_runs "
                    "WHERE workspace_id=%s AND workflow_run_id=%s",
                    (str(workspace_id), str(run_id)),
                )
                if cursor.fetchone() is not None:
                    raise WorkflowRunConflict(f"workflow run id already exists: {run_id}")

                run = WorkflowRun(run_id, workflow_id, workflow, trigger)
                cursor.execute(
                    "INSERT INTO ronin_workflow_runs "
                    "(workspace_id,workflow_run_id,workflow_id,trigger_key,state,run_json,"
                    "created_at,updated_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                    (
                        str(workspace_id),
                        str(run_id),
                        str(workflow_id),
                        trigger.key,
                        run.state,
                        run.to_json(),
                        str(current),
                        str(current),
                    ),
                )
                for node in workflow.pipeline.nodes:
                    task_id = _task_run_id(run_id, node.id.value)
                    cursor.execute(
                        "INSERT INTO ronin_task_runs "
                        "(workspace_id,task_run_id,workflow_run_id,node_id,state,attempt_count,"
                        "created_at,updated_at) VALUES (%s,%s,%s,%s,'pending',0,%s,%s)",
                        (
                            str(workspace_id),
                            str(task_id),
                            str(run_id),
                            node.id.value,
                            str(current),
                            str(current),
                        ),
                    )
            connection.commit()
            return run
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_run(self, workspace_id: WorkspaceId, run_id: WorkflowRunId) -> WorkflowRun | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT run_json FROM ronin_workflow_runs "
                    "WHERE workspace_id=%s AND workflow_run_id=%s",
                    (str(workspace_id), str(run_id)),
                )
                row = cursor.fetchone()
            return None if row is None else WorkflowRun.from_json(row["run_json"])
        finally:
            connection.close()

    def list_task_runs(
        self,
        workspace_id: WorkspaceId,
        run_id: WorkflowRunId,
    ) -> tuple[TaskRun, ...]:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT task_run_id,workflow_run_id,node_id,state,attempt_count "
                    "FROM ronin_task_runs WHERE workspace_id=%s AND workflow_run_id=%s "
                    "ORDER BY node_id",
                    (str(workspace_id), str(run_id)),
                )
                rows = cursor.fetchall()
            return tuple(
                TaskRun(
                    id=TaskRunId(row["task_run_id"]),
                    workflow_run_id=WorkflowRunId(row["workflow_run_id"]),
                    node_id=NodeId(row["node_id"]),
                    state=cast(TaskRunState, row["state"]),
                    attempt_count=int(row["attempt_count"]),
                )
                for row in rows
            )
        finally:
            connection.close()

    def apply_branch_decision(
        self,
        workspace_id: WorkspaceId,
        run_id: WorkflowRunId,
        node_id: NodeId,
        expression: object,
        context: Mapping[str, object],
        *,
        now: Instant | str,
    ) -> BranchDecision:
        """Persist one replay-safe branch decision for a task run."""
        current = Instant(now)
        decision = evaluate_branch(expression, cast(Mapping[str, Scalar], context))
        task_id = _task_run_id(run_id, node_id.value)
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT state,branch_decision_json FROM ronin_task_runs "
                    "WHERE workspace_id=%s AND workflow_run_id=%s AND node_id=%s FOR UPDATE",
                    (str(workspace_id), str(run_id), node_id.value),
                )
                row = cursor.fetchone()
                if row is None:
                    raise WorkflowNotFound(f"task run for node {node_id} does not exist")
                payload = decision.to_json()
                if (
                    row["branch_decision_json"] is not None
                    and row["branch_decision_json"] != payload
                ):
                    raise WorkflowRunConflict(
                        "branch decision already persisted with different content"
                    )
                if row["branch_decision_json"] is None:
                    if row["state"] != "pending":
                        raise WorkflowRunConflict(
                            "branch decision cannot be added after task execution has started"
                        )
                    cursor.execute(
                        "UPDATE ronin_task_runs SET state=%s,branch_decision_json=%s,"
                        "updated_at=%s,row_version=row_version+1 "
                        "WHERE workspace_id=%s AND task_run_id=%s",
                        (
                            "pending" if decision.should_run else "blocked",
                            payload,
                            str(current),
                            str(workspace_id),
                            str(task_id),
                        ),
                    )
                if not decision.should_run:
                    self._finish_workflow_if_all_tasks_terminal_success(
                        cursor,
                        workspace_id,
                        run_id,
                        now=current,
                    )
            connection.commit()
            return decision
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def get_branch_decision(
        self,
        workspace_id: WorkspaceId,
        run_id: WorkflowRunId,
        node_id: NodeId,
    ) -> BranchDecision | None:
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT branch_decision_json FROM ronin_task_runs "
                    "WHERE workspace_id=%s AND workflow_run_id=%s AND node_id=%s",
                    (str(workspace_id), str(run_id), node_id.value),
                )
                row = cursor.fetchone()
            if row is None or row["branch_decision_json"] is None:
                return None
            return BranchDecision.from_json(row["branch_decision_json"])
        finally:
            connection.close()


__all__ = ("PostgresSchedulerSnapshotStore",)
