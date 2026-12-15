from __future__ import annotations

import asyncio
import http.client
import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Thread
from uuid import uuid4

import pytest
from studio_core import (
    EnvironmentDefinition,
    EnvironmentId,
    ExecutionProfile,
    Node,
    NodeId,
    OperatorRef,
    Pipeline,
    Project,
    ProjectId,
    ProjectManifest,
    RepositoryBinding,
    ResourcePoolDefinition,
    RetryPolicy,
    RuntimeProfileRef,
    Schedule,
    ScheduleId,
    TaskPolicy,
    Trigger,
    WorkflowDefinition,
    WorkflowId,
    WorkflowRunId,
    Workspace,
    WorkspaceId,
)
from studio_core.scheduler_deployment import WorkflowDeploymentBinding
from studio_core.scheduler_events import (
    EventTriggerDefinition,
    EventTriggerId,
    SchedulerEventId,
)
from studio_execution import (
    DurableExecutionService,
    ProjectService,
    WorkflowCancellationHTTPAdapter,
    WorkspaceService,
)
from studio_execution.scheduler_backfill import BackfillTickResult, SchedulerBackfillService
from studio_execution.scheduler_bridge import plan_scheduler_execution
from studio_execution.scheduler_cancellation import cancel_workflow_run
from studio_execution.scheduler_daemon import SchedulerDaemon, SchedulerDaemonWork
from studio_execution.scheduler_dispatch import (
    dispatch_execution_intent,
    reconcile_execution_intent,
)
from studio_execution.scheduler_http import PostgresWorkflowHTTPAdapter
from studio_execution.scheduler_schedule_service import SchedulerScheduleService
from studio_orchestrator import (
    AttemptId,
    AttemptState,
    Instant,
    JobState,
    LeaseToken,
    StoredEvidenceRef,
)
from studio_server import (
    StaticControlPlaneAuthenticator,
    StaticControlPlaneAuthorizer,
    WorkspaceProjectHTTPServer,
)
from studio_storage import (
    InMemoryJobStore,
    PostgresJobReadPort,
    PostgresMetadataStore,
    PostgresSchedulerLeadershipStore,
    PostgresSchedulerSnapshotStore,
    PostgresWorkflowBundleImportStore,
)
from studio_storage.bundle_workflow_import_port import WorkflowBundleImportConflict
from studio_storage.environments import EnvironmentConflict
from studio_storage.scheduler import WorkflowNotFound, WorkflowRunConflict
from studio_storage.scheduler_backfill import (
    BackfillConflict,
    BackfillId,
    BackfillRequest,
    BackfillRun,
)
from studio_storage.scheduler_backfill_runtime import BackfillCapacityExhausted
from studio_storage.scheduler_cancellation import (
    execution_intent_dispatch_allowed,
    request_workflow_cancellation,
)
from studio_storage.scheduler_events import (
    EventDelivery,
    SchedulerEventConflict,
    SchedulerEventRecord,
)
from studio_storage.scheduler_fencing import TaskAttemptId
from studio_storage.scheduler_leadership import SchedulerLeadershipLost
from studio_storage.scheduler_schedule import ScheduleFireConflict
from studio_storage.scheduler_timeout import (
    finalize_timed_out_attempt,
    list_timeout_requests,
    request_overdue_timeouts,
    timeout_requested,
)

from tools.artifact_qualification import _qualification_subprocess_environment

pytestmark = pytest.mark.skipif(
    not os.environ.get("RONIN_POSTGRES_TEST_DSN"),
    reason="real PostgreSQL qualification requires RONIN_POSTGRES_TEST_DSN",
)

NOW = Instant("2026-10-15T00:00:00.000000Z")


def _workflow(identifier: str, name: str | None = None) -> WorkflowDefinition:
    node = Node.create(operator=OperatorRef("notebook.run"), instance_key=f"task-{identifier}")
    return WorkflowDefinition(WorkflowId(identifier), name or identifier, Pipeline((node,)))


def test_postgres_scheduler_deployment_binding_is_workspace_scoped_and_runnable() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(dsn, application_name="ronin-scheduler-deployment")
    workspace_id = WorkspaceId(f"deployment-ws-{uuid4().hex}")
    metadata = PostgresMetadataStore(dsn, application_name="ronin-scheduler-deployment")
    metadata.create_workspace(Workspace(workspace_id, "Deployment qualification"), now=NOW)
    project_id = ProjectId(f"project-{uuid4().hex}")
    metadata.register_project(
        workspace_id,
        ProjectManifest.from_project(
            Project(
                project_id,
                "Deployment project",
                (RepositoryBinding("source", "https://example.test/source.git", role="primary"),),
                ExecutionProfile(runtime=RuntimeProfileRef("python", "3.11")),
            )
        ),
        now=NOW,
    )
    workflow = _workflow(f"workflow-{uuid4().hex}")
    store.put_workflow(workspace_id, workflow, now=NOW)
    binding = WorkflowDeploymentBinding(workflow.id, project_id)

    assert store.put_workflow_deployment(workspace_id, binding, now=NOW) == binding
    assert store.get_workflow_deployment(workspace_id, workflow.id) == binding
    assert store.get_workflow_deployment(WorkspaceId("another-workspace"), workflow.id) is None
    assert store.get_runnable_workflow_deployment(workspace_id, workflow.id) == binding

    disabled_id = EnvironmentId(f"disabled-{uuid4().hex}")
    metadata.put_environment(
        workspace_id,
        EnvironmentDefinition(disabled_id, "Initially active"),
        now=NOW,
    )
    environment_binding = WorkflowDeploymentBinding(workflow.id, project_id, disabled_id)
    assert store.put_workflow_deployment(workspace_id, environment_binding, now=NOW)
    assert store.get_runnable_workflow_deployment(workspace_id, workflow.id) == environment_binding
    metadata.put_environment(
        workspace_id,
        EnvironmentDefinition(disabled_id, "Disabled", state="disabled"),
        now=NOW,
    )
    assert store.get_runnable_workflow_deployment(workspace_id, workflow.id) is None
    with pytest.raises(EnvironmentConflict, match="disabled environment"):
        store.put_workflow_deployment(
            workspace_id,
            WorkflowDeploymentBinding(workflow.id, project_id, disabled_id),
            now=NOW,
        )
    assert metadata.archive_project(workspace_id, project_id, now=NOW)
    assert store.get_runnable_workflow_deployment(workspace_id, workflow.id) is None


def test_postgres_scheduler_migrates_schema_six_to_ten(
    request: pytest.FixtureRequest,
) -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    from studio_storage.postgres_core import _psycopg

    psycopg, _ = _psycopg()
    schema = f"scheduler_deployment_migration_{uuid4().hex}"
    connection = psycopg.connect(dsn)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE SCHEMA {schema}")
        connection.commit()
    finally:
        connection.close()
    schema_dsn = psycopg.conninfo.make_conninfo(dsn, options=f"-c search_path={schema},public")

    def drop_schema() -> None:
        cleanup = psycopg.connect(dsn)
        try:
            with cleanup.cursor() as cursor:
                cursor.execute(f"DROP SCHEMA {schema} CASCADE")
            cleanup.commit()
        finally:
            cleanup.close()

    request.addfinalizer(drop_schema)
    PostgresSchedulerSnapshotStore(schema_dsn, application_name="ronin-deployment-migration")
    connection = psycopg.connect(schema_dsn)
    try:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE ronin_scheduler_schedule_fires")
            cursor.execute("DROP TABLE ronin_scheduler_schedule_cursors")
            cursor.execute("DROP TABLE ronin_task_timeout_requests")
            cursor.execute("DROP TABLE ronin_workflow_deployments")
            cursor.execute("DELETE FROM ronin_scheduler_schema_migrations WHERE version>=7")
        connection.commit()
    finally:
        connection.close()

    PostgresSchedulerSnapshotStore(schema_dsn, application_name="ronin-deployment-migration")
    connection = psycopg.connect(schema_dsn)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT MAX(version) FROM ronin_scheduler_schema_migrations")
            assert cursor.fetchone()[0] == 10
            cursor.execute("SELECT to_regclass('ronin_workflow_deployments') AS table_name")
            assert cursor.fetchone()[0] == "ronin_workflow_deployments"
            cursor.execute("SELECT to_regclass('ronin_task_timeout_requests') AS table_name")
            assert cursor.fetchone()[0] == "ronin_task_timeout_requests"
            cursor.execute("SELECT to_regclass('ronin_scheduler_schedule_cursors')")
            assert cursor.fetchone()[0] == "ronin_scheduler_schedule_cursors"
            cursor.execute("SELECT to_regclass('ronin_scheduler_schedule_fires')")
            assert cursor.fetchone()[0] == "ronin_scheduler_schedule_fires"
    finally:
        connection.close()


def test_postgres_scheduler_timeout_requests_and_dispatch_authority_are_durable() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(dsn, application_name="ronin-scheduler-timeouts")
    workspace_id = WorkspaceId(f"timeout-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Timeout qualification"), now=NOW)
    node = Node.create(
        operator=OperatorRef("notebook.run"),
        instance_key=f"timeout-task-{uuid4().hex}",
        params={"target": "notebooks/demo.ronin.json", "parameters": {}},
    )
    workflow = WorkflowDefinition(
        WorkflowId(f"timeout-workflow-{uuid4().hex}"),
        "Timeout qualification",
        Pipeline((node,)),
        (TaskPolicy(node.id, timeout_seconds=5),),
    )
    store.put_workflow(workspace_id, workflow, now=NOW)
    workflow_run_id = WorkflowRunId(f"timeout-run-{uuid4().hex}")
    store.create_run(
        workspace_id,
        workflow_run_id,
        workflow.id,
        Trigger("manual", f"timeout-{uuid4().hex}"),
        now=NOW,
    )
    claim = store.claim_next_task(
        owner="timeout-worker",
        lease_token=LeaseToken(f"lease-{uuid4().hex}"),
        attempt_id=TaskAttemptId(f"attempt-{uuid4().hex}"),
        lease_seconds=30,
        now=NOW,
        workspace_id=workspace_id,
    )
    assert claim is not None
    run = store.get_run(workspace_id, workflow_run_id)
    assert run is not None
    plan = plan_scheduler_execution(claim, run, "timeout-project", now=NOW)
    intent = store.put_execution_intent(
        workspace_id,
        claim.attempt_id,
        job=plan.job,
        run=plan.run,
        owner=claim.lease_owner,
        lease_token=claim.lease_token,
        now=NOW,
    )

    assert execution_intent_dispatch_allowed(store, intent)
    assert not timeout_requested(store, workspace_id, claim.attempt_id)
    timeout_at = Instant("2026-10-15T00:00:06.000000Z")
    requests = request_overdue_timeouts(store, now=timeout_at)
    assert len(requests) == 1
    assert requests[0].job_id == intent.job.id
    assert request_overdue_timeouts(store, now=timeout_at) == ()
    assert list_timeout_requests(store) == requests
    assert timeout_requested(store, workspace_id, claim.attempt_id)

    assert finalize_timed_out_attempt(store, requests[0], now=timeout_at)
    assert not finalize_timed_out_attempt(store, requests[0], now=timeout_at)
    assert not timeout_requested(store, workspace_id, claim.attempt_id)
    assert list_timeout_requests(store) == ()
    assert store.get_execution_intent(workspace_id, claim.attempt_id) is None
    assert not execution_intent_dispatch_allowed(store, intent)

    cancelled_node = Node.create(
        operator=OperatorRef("notebook.run"),
        instance_key=f"cancelled-timeout-task-{uuid4().hex}",
        params={"target": "notebooks/demo.ronin.json", "parameters": {}},
    )
    cancelled_workflow = WorkflowDefinition(
        WorkflowId(f"cancelled-timeout-workflow-{uuid4().hex}"),
        "Cancelled timeout qualification",
        Pipeline((cancelled_node,)),
        (TaskPolicy(cancelled_node.id, timeout_seconds=5),),
    )
    store.put_workflow(workspace_id, cancelled_workflow, now=NOW)
    cancelled_run_id = WorkflowRunId(f"cancelled-timeout-run-{uuid4().hex}")
    store.create_run(
        workspace_id,
        cancelled_run_id,
        cancelled_workflow.id,
        Trigger("manual", f"cancelled-timeout-{uuid4().hex}"),
        now=NOW,
    )
    cancelled_claim = store.claim_next_task(
        owner="cancelled-timeout-worker",
        lease_token=LeaseToken(f"lease-{uuid4().hex}"),
        attempt_id=TaskAttemptId(f"attempt-{uuid4().hex}"),
        lease_seconds=30,
        now=NOW,
        workspace_id=workspace_id,
    )
    assert cancelled_claim is not None
    cancelled_run = store.get_run(workspace_id, cancelled_run_id)
    assert cancelled_run is not None
    cancelled_plan = plan_scheduler_execution(
        cancelled_claim, cancelled_run, "timeout-project", now=NOW
    )
    cancelled_intent = store.put_execution_intent(
        workspace_id,
        cancelled_claim.attempt_id,
        job=cancelled_plan.job,
        run=cancelled_plan.run,
        owner=cancelled_claim.lease_owner,
        lease_token=cancelled_claim.lease_token,
        now=NOW,
    )
    cancelled_request = request_overdue_timeouts(store, now=timeout_at)[0]
    connection = store._connect()
    try:
        with connection.cursor() as cursor:
            current_run = store._workflow_state(cursor, workspace_id, cancelled_run_id)
            store._write_workflow_state(cursor, workspace_id, current_run, "cancelling", timeout_at)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    assert not execution_intent_dispatch_allowed(store, cancelled_intent)
    assert finalize_timed_out_attempt(store, cancelled_request, now=timeout_at)
    assert store.get_run(workspace_id, cancelled_run_id).state == "cancelled"  # type: ignore[union-attr]
    assert store.list_task_runs(workspace_id, cancelled_run_id)[0].state == "cancelled"


def test_postgres_workflow_cancellation_reconciles_durable_job_and_outbox() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(dsn, application_name="ronin-scheduler-cancellation")
    workspace_id = WorkspaceId(f"cancel-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Cancellation qualification"), now=NOW)
    node = Node.create(
        operator=OperatorRef("notebook.run"),
        instance_key=f"cancel-task-{uuid4().hex}",
        params={"target": "notebooks/demo.ronin.json", "parameters": {}},
    )
    workflow = WorkflowDefinition(
        WorkflowId(f"cancel-workflow-{uuid4().hex}"),
        "Cancellation qualification",
        Pipeline((node,)),
    )
    store.put_workflow(workspace_id, workflow, now=NOW)
    workflow_run_id = WorkflowRunId(f"cancel-run-{uuid4().hex}")
    store.create_run(
        workspace_id,
        workflow_run_id,
        workflow.id,
        Trigger("manual", f"cancel-{uuid4().hex}"),
        now=NOW,
    )
    claim = store.claim_next_task(
        owner="cancel-worker",
        lease_token=LeaseToken(f"lease-{uuid4().hex}"),
        attempt_id=TaskAttemptId(f"attempt-{uuid4().hex}"),
        lease_seconds=30,
        now=NOW,
        workspace_id=workspace_id,
    )
    assert claim is not None
    workflow_run = store.get_run(workspace_id, workflow_run_id)
    assert workflow_run is not None
    plan = plan_scheduler_execution(claim, workflow_run, "cancel-project", now=NOW)
    intent = store.put_execution_intent(
        workspace_id,
        claim.attempt_id,
        job=plan.job,
        run=plan.run,
        owner=claim.lease_owner,
        lease_token=claim.lease_token,
        now=NOW,
    )

    async def scenario() -> None:
        service = DurableExecutionService(InMemoryJobStore())
        try:
            await dispatch_execution_intent(intent, service)
            assert (
                await cancel_workflow_run(store, service, workspace_id, workflow_run_id, now=NOW)
                == 1
            )
            cancelled_job = await service.status(intent.job.id)
            assert cancelled_job is not None
            assert cancelled_job.state is JobState.CANCELLED
            assert await reconcile_execution_intent(intent, service, store, now=NOW)
        finally:
            await service.aclose()

    asyncio.run(scenario())
    assert store.get_run(workspace_id, workflow_run_id).state == "cancelled"  # type: ignore[union-attr]
    assert store.list_task_runs(workspace_id, workflow_run_id)[0].state == "cancelled"


def test_postgres_workflow_cancellation_retires_unsubmitted_outbox() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(dsn, application_name="ronin-scheduler-cancel-outbox")
    workspace_id = WorkspaceId(f"cancel-outbox-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Cancellation outbox qualification"), now=NOW)
    node = Node.create(
        operator=OperatorRef("notebook.run"),
        instance_key=f"cancel-outbox-task-{uuid4().hex}",
        params={"target": "notebooks/demo.ronin.json", "parameters": {}},
    )
    workflow = WorkflowDefinition(
        WorkflowId(f"cancel-outbox-workflow-{uuid4().hex}"),
        "Cancellation outbox qualification",
        Pipeline((node,)),
    )
    store.put_workflow(workspace_id, workflow, now=NOW)
    workflow_run_id = WorkflowRunId(f"cancel-outbox-run-{uuid4().hex}")
    store.create_run(
        workspace_id,
        workflow_run_id,
        workflow.id,
        Trigger("manual", f"cancel-outbox-{uuid4().hex}"),
        now=NOW,
    )
    claim = store.claim_next_task(
        owner="cancel-outbox-worker",
        lease_token=LeaseToken(f"lease-{uuid4().hex}"),
        attempt_id=TaskAttemptId(f"attempt-{uuid4().hex}"),
        lease_seconds=30,
        now=NOW,
        workspace_id=workspace_id,
    )
    assert claim is not None
    workflow_run = store.get_run(workspace_id, workflow_run_id)
    assert workflow_run is not None
    plan = plan_scheduler_execution(claim, workflow_run, "cancel-project", now=NOW)
    store.put_execution_intent(
        workspace_id,
        claim.attempt_id,
        job=plan.job,
        run=plan.run,
        owner=claim.lease_owner,
        lease_token=claim.lease_token,
        now=NOW,
    )

    async def scenario() -> None:
        service = DurableExecutionService(InMemoryJobStore())
        try:
            assert (
                await cancel_workflow_run(store, service, workspace_id, workflow_run_id, now=NOW)
                == 0
            )
        finally:
            await service.aclose()

    asyncio.run(scenario())
    assert store.get_execution_intent(workspace_id, claim.attempt_id) is None
    assert store.get_run(workspace_id, workflow_run_id).state == "cancelled"  # type: ignore[union-attr]
    assert store.list_task_runs(workspace_id, workflow_run_id)[0].state == "cancelled"


def test_postgres_workflow_cancellation_fences_claim_before_intent() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(dsn, application_name="ronin-scheduler-cancel-claim")
    workspace_id = WorkspaceId(f"cancel-claim-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Cancellation claim qualification"), now=NOW)
    node = Node.create(
        operator=OperatorRef("notebook.run"),
        instance_key=f"cancel-claim-task-{uuid4().hex}",
        params={"target": "notebooks/demo.ronin.json", "parameters": {}},
    )
    workflow = WorkflowDefinition(
        WorkflowId(f"cancel-claim-workflow-{uuid4().hex}"),
        "Cancellation claim qualification",
        Pipeline((node,)),
    )
    store.put_workflow(workspace_id, workflow, now=NOW)
    workflow_run_id = WorkflowRunId(f"cancel-claim-run-{uuid4().hex}")
    store.create_run(
        workspace_id,
        workflow_run_id,
        workflow.id,
        Trigger("manual", f"cancel-claim-{uuid4().hex}"),
        now=NOW,
    )
    claim = store.claim_next_task(
        owner="cancel-claim-worker",
        lease_token=LeaseToken(f"lease-{uuid4().hex}"),
        attempt_id=TaskAttemptId(f"attempt-{uuid4().hex}"),
        lease_seconds=30,
        now=NOW,
        workspace_id=workspace_id,
    )
    assert claim is not None
    workflow_run = store.get_run(workspace_id, workflow_run_id)
    assert workflow_run is not None
    plan = plan_scheduler_execution(claim, workflow_run, "cancel-project", now=NOW)

    assert request_workflow_cancellation(store, workspace_id, workflow_run_id, now=NOW) == ()
    with pytest.raises(ValueError, match="lease ownership lost"):
        store.put_execution_intent(
            workspace_id,
            claim.attempt_id,
            job=plan.job,
            run=plan.run,
            owner=claim.lease_owner,
            lease_token=claim.lease_token,
            now=NOW,
        )
    assert store.get_run(workspace_id, workflow_run_id).state == "cancelled"  # type: ignore[union-attr]
    assert store.list_task_runs(workspace_id, workflow_run_id)[0].state == "cancelled"


def test_postgres_workflow_cancellation_persists_authority_before_waiting_on_tasks() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(dsn, application_name="ronin-cancel-lock-order")
    workspace_id = WorkspaceId(f"cancel-lock-ws-{uuid4().hex}")
    store.create_workspace(
        Workspace(workspace_id, "Cancellation lock-order qualification"), now=NOW
    )
    node = Node.create(
        operator=OperatorRef("notebook.run"),
        instance_key=f"cancel-lock-task-{uuid4().hex}",
        params={"target": "notebooks/demo.ronin.json", "parameters": {}},
    )
    workflow = WorkflowDefinition(
        WorkflowId(f"cancel-lock-workflow-{uuid4().hex}"),
        "Cancellation lock-order qualification",
        Pipeline((node,)),
    )
    store.put_workflow(workspace_id, workflow, now=NOW)
    workflow_run_id = WorkflowRunId(f"cancel-lock-run-{uuid4().hex}")
    store.create_run(
        workspace_id,
        workflow_run_id,
        workflow.id,
        Trigger("manual", f"cancel-lock-{uuid4().hex}"),
        now=NOW,
    )
    task_run = store.list_task_runs(workspace_id, workflow_run_id)[0]

    lock_connection = store._connect()
    with lock_connection.cursor() as cursor:
        cursor.execute(
            "SELECT task_run_id FROM ronin_task_runs "
            "WHERE workspace_id=%s AND task_run_id=%s FOR UPDATE",
            (str(workspace_id), str(task_run.id)),
        )
        assert cursor.fetchone() is not None
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(
            request_workflow_cancellation,
            store,
            workspace_id,
            workflow_run_id,
            now=NOW,
        )
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                workflow_run = store.get_run(workspace_id, workflow_run_id)
                if workflow_run is not None and workflow_run.state == "cancelling":
                    break
                time.sleep(0.01)
            else:
                raise AssertionError(
                    "workflow cancellation waited for a task lock before persisting authority loss"
                )
        finally:
            lock_connection.rollback()
            lock_connection.close()

        assert future.result(timeout=5) == ()
    assert store.get_run(workspace_id, workflow_run_id).state == "cancelled"  # type: ignore[union-attr]


def test_postgres_workflow_and_schedule_bundle_import_is_atomic_and_idempotent() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresWorkflowBundleImportStore(dsn, application_name="ronin-workflow-qualification")
    store.migrate()
    workspace_id = WorkspaceId(f"workflow-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Workflow qualification"), now=NOW)

    workflow = _workflow(f"workflow-{uuid4().hex}")
    schedule = Schedule(ScheduleId(f"schedule-{uuid4().hex}"), workflow.id, "0 * * * *")
    assert store.put_workflow(workspace_id, workflow, now=NOW) == workflow
    assert store.get_workflow(workspace_id, workflow.id) == workflow
    assert store.list_workflows(workspace_id) == (workflow,)
    assert store.get_workflow(workspace_id, WorkflowId("missing")) is None
    assert store.get_schedule(workspace_id, schedule.id) is None
    assert store.list_schedules(workspace_id) == ()

    first = store.commit_workflow_import(workspace_id, (workflow,), (schedule,), now=NOW)
    second = store.commit_workflow_import(workspace_id, (workflow,), (schedule,), now=NOW)
    assert (first.workflows_created, first.schedules_created) == (0, 1)
    assert (second.workflows_created, second.schedules_created) == (0, 0)
    assert store.get_schedule(workspace_id, schedule.id) == schedule
    assert store.list_schedules(workspace_id) == (schedule,)

    with pytest.raises(WorkflowBundleImportConflict, match="different portable definition"):
        store.commit_workflow_import(
            workspace_id, (_workflow(workflow.id.value, "conflict"),), (), now=NOW
        )
    with pytest.raises(WorkflowBundleImportConflict, match="different portable definition"):
        store.commit_workflow_import(
            workspace_id, (workflow,), (Schedule(schedule.id, workflow.id, "5 * * * *"),), now=NOW
        )
    with pytest.raises(ValueError, match="unique ids"):
        store.commit_workflow_import(workspace_id, (workflow,), (schedule, schedule), now=NOW)
    with pytest.raises(ValueError, match="must reference"):
        store.commit_workflow_import(
            workspace_id,
            (workflow,),
            (Schedule(ScheduleId("orphan"), WorkflowId("missing"), "0 * * * *"),),
            now=NOW,
        )


def test_postgres_scheduler_schedule_cursor_fire_and_http_adapter() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(
        dsn,
        application_name="ronin-scheduler-calendar-qualification",
    )
    workspace_id = WorkspaceId(f"scheduler-calendar-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Scheduler calendar qualification"), now=NOW)
    workflow = _workflow(f"scheduler-calendar-workflow-{uuid4().hex}")
    store.put_workflow(workspace_id, workflow, now=NOW)
    schedule = Schedule(ScheduleId(f"schedule-{uuid4().hex}"), workflow.id, "* * * * *")
    store.put_schedule(workspace_id, schedule, now=NOW)
    adapter = PostgresWorkflowHTTPAdapter(store, now=NOW)

    assert adapter.list_workflows(workspace_id) == (workflow,)
    assert adapter.list_schedules(workspace_id) == (schedule,)
    assert adapter.get_schedule(workspace_id, schedule.id) == schedule
    assert store.get_schedule_cursor(workspace_id, schedule.id) is None
    assert adapter.preview_schedule_next_runs(workspace_id, schedule.id, after=NOW, count=2) == (
        Instant("2026-10-15T00:01:00.000000Z"),
        Instant("2026-10-15T00:02:00.000000Z"),
    )
    assert SchedulerScheduleService.preview_next_runs(schedule, after=NOW, count=1) == (
        Instant("2026-10-15T00:01:00.000000Z"),
    )

    first = store.fire_schedule(
        workspace_id,
        schedule.id,
        scheduled_for="2026-10-15T00:01:00.000000Z",
        now=NOW,
    )
    replay = store.fire_schedule(
        workspace_id,
        schedule.id,
        scheduled_for="2026-10-15T00:01:00.000000Z",
        now=NOW,
    )
    assert replay == first
    assert adapter.list_schedule_fires(workspace_id, schedule.id) == (first,)
    assert adapter.get_run(workspace_id, first.workflow_run_id) is not None
    assert len(adapter.list_task_runs(workspace_id, first.workflow_run_id)) == 1

    assert store.advance_schedule_cursor(
        workspace_id,
        schedule.id,
        through="2026-10-15T00:01:00.000000Z",
        now=NOW,
    ) == Instant("2026-10-15T00:01:00.000000Z")
    with pytest.raises(ValueError, match="must not move backwards"):
        store.advance_schedule_cursor(
            workspace_id,
            schedule.id,
            through=NOW,
            now=NOW,
        )
    with pytest.raises(ValueError, match="aligned to a UTC minute"):
        store.advance_schedule_cursor(
            workspace_id,
            schedule.id,
            through="2026-10-15T00:01:30.000000Z",
            now=NOW,
        )
    with pytest.raises(KeyError, match="missing"):
        store.advance_schedule_cursor(
            workspace_id,
            ScheduleId("missing"),
            through=NOW,
            now=NOW,
        )
    with pytest.raises(KeyError, match="missing"):
        store.fire_schedule(
            workspace_id,
            ScheduleId("missing"),
            scheduled_for="2026-10-15T00:01:00.000000Z",
            now=NOW,
        )
    with pytest.raises(ValueError, match="aligned to a UTC minute"):
        store.fire_schedule(
            workspace_id,
            schedule.id,
            scheduled_for="2026-10-15T00:01:30.000000Z",
            now=NOW,
        )
    disabled = Schedule(schedule.id, workflow.id, schedule.cron, enabled=False)
    store.put_schedule(workspace_id, disabled, now=NOW)
    with pytest.raises(ScheduleFireConflict, match="disabled"):
        store.fire_schedule(
            workspace_id,
            schedule.id,
            scheduled_for="2026-10-15T00:02:00.000000Z",
            now=NOW,
        )
    store.put_schedule(workspace_id, schedule, now=NOW)
    with pytest.raises(WorkflowNotFound):
        store.put_schedule(
            workspace_id,
            Schedule(ScheduleId("orphan-schedule"), WorkflowId("missing"), "* * * * *"),
            now=NOW,
        )

    conflict_run = store.create_run(
        workspace_id,
        WorkflowRunId(f"schedule-conflict-{uuid4().hex}"),
        workflow.id,
        Trigger("manual", f"schedule-conflict-trigger-{uuid4().hex}"),
        now=NOW,
    )
    connection = store._connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE ronin_scheduler_schedule_fires SET workflow_run_id=%s "
                "WHERE workspace_id=%s AND schedule_id=%s AND scheduled_for=%s",
                (
                    str(conflict_run.id),
                    str(workspace_id),
                    str(schedule.id),
                    "2026-10-15T00:01:00.000000Z",
                ),
            )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(ScheduleFireConflict, match="conflicting workflow run"):
        store.fire_schedule(
            workspace_id,
            schedule.id,
            scheduled_for="2026-10-15T00:01:00.000000Z",
            now=NOW,
        )


def test_postgres_scheduler_daemon_reacquires_after_expired_lease_without_duplicate_fire(
    request: pytest.FixtureRequest,
) -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    from studio_storage.postgres_core import _psycopg

    psycopg, _ = _psycopg()
    schema = f"scheduler_daemon_recovery_{uuid4().hex}"
    connection = psycopg.connect(dsn)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE SCHEMA {schema}")
        connection.commit()
    finally:
        connection.close()
    schema_dsn = psycopg.conninfo.make_conninfo(dsn, options=f"-c search_path={schema},public")

    def drop_schema() -> None:
        cleanup = psycopg.connect(dsn)
        try:
            with cleanup.cursor() as cursor:
                cursor.execute(f"DROP SCHEMA {schema} CASCADE")
            cleanup.commit()
        finally:
            cleanup.close()

    request.addfinalizer(drop_schema)
    store = PostgresSchedulerSnapshotStore(
        schema_dsn,
        application_name="ronin-scheduler-daemon-recovery",
    )
    leadership = PostgresSchedulerLeadershipStore(
        schema_dsn,
        application_name="ronin-scheduler-daemon-recovery",
    )
    workspace_id = WorkspaceId(f"scheduler-daemon-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Scheduler daemon recovery"), now=NOW)
    workflow = _workflow(f"scheduler-daemon-workflow-{uuid4().hex}")
    store.put_workflow(workspace_id, workflow, now=NOW)
    schedule = Schedule(ScheduleId(f"schedule-{uuid4().hex}"), workflow.id, "* * * * *")
    store.put_schedule(workspace_id, schedule, now=NOW)

    async def scenario() -> None:
        first_jobs = DurableExecutionService(InMemoryJobStore())
        first = SchedulerDaemon(
            leadership_store=leadership,
            schedule_store=store,
            event_store=store,
            backfill_store=store,
            job_service=first_jobs,
            owner="scheduler-before-restart",
            clock=lambda: NOW,
            leader_token_factory=lambda: LeaseToken("scheduler-daemon-before-restart"),
            task_attempt_factory=lambda: TaskAttemptId("scheduler-daemon-before-attempt"),
            task_lease_token_factory=lambda: LeaseToken("scheduler-daemon-before-task"),
            leader_lease_seconds=30,
            task_lease_seconds=30,
        )
        try:
            first_cycle = await first.run_once(
                SchedulerDaemonWork(schedule_workspaces=(workspace_id,))
            )
            assert first_cycle.is_leader
            assert first_cycle.leader_generation == 1
            assert first_cycle.schedule_fires == 1
            assert len(store.list_schedule_fires(workspace_id, schedule.id)) == 1
        finally:
            # Drop the first daemon without release so its durable lease must expire.
            await first_jobs.aclose()

        restart_now = Instant("2026-10-15T00:00:31.000000Z")
        second_jobs = DurableExecutionService(InMemoryJobStore())
        second = SchedulerDaemon(
            leadership_store=leadership,
            schedule_store=store,
            event_store=store,
            backfill_store=store,
            job_service=second_jobs,
            owner="scheduler-after-restart",
            clock=lambda: restart_now,
            leader_token_factory=lambda: LeaseToken("scheduler-daemon-after-restart"),
            task_attempt_factory=lambda: TaskAttemptId("scheduler-daemon-after-attempt"),
            task_lease_token_factory=lambda: LeaseToken("scheduler-daemon-after-task"),
            leader_lease_seconds=30,
            task_lease_seconds=30,
        )
        try:
            recovered = await second.run_once(
                SchedulerDaemonWork(schedule_workspaces=(workspace_id,))
            )
            assert recovered.is_leader
            assert recovered.leader_generation == 2
            assert recovered.schedule_fires == 0
            fires = store.list_schedule_fires(workspace_id, schedule.id)
            assert len(fires) == 1
            assert fires[0].scheduled_for == NOW
        finally:
            await second.release()
            await second_jobs.aclose()

    asyncio.run(scenario())


def test_postgres_scheduler_daemon_replays_job_after_process_crash_without_duplicate(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    from studio_storage.postgres_core import _psycopg

    psycopg, _ = _psycopg()
    schema = f"scheduler_daemon_dispatch_recovery_{uuid4().hex}"
    connection = psycopg.connect(dsn)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE SCHEMA {schema}")
        connection.commit()
    finally:
        connection.close()
    schema_dsn = psycopg.conninfo.make_conninfo(dsn, options=f"-c search_path={schema},public")

    def drop_schema() -> None:
        cleanup = psycopg.connect(dsn)
        try:
            with cleanup.cursor() as cursor:
                cursor.execute(f"DROP SCHEMA {schema} CASCADE")
            cleanup.commit()
        finally:
            cleanup.close()

    request.addfinalizer(drop_schema)
    store = PostgresSchedulerSnapshotStore(
        schema_dsn,
        application_name="ronin-scheduler-daemon-dispatch-recovery",
    )
    leadership = PostgresSchedulerLeadershipStore(
        schema_dsn,
        application_name="ronin-scheduler-daemon-dispatch-recovery",
    )
    workspace_id = WorkspaceId(f"scheduler-dispatch-ws-{uuid4().hex}")
    metadata = PostgresMetadataStore(
        schema_dsn,
        application_name="ronin-scheduler-daemon-dispatch-recovery",
    )
    metadata.create_workspace(Workspace(workspace_id, "Scheduler dispatch recovery"), now=NOW)
    project_id = ProjectId("demo")
    metadata.register_project(
        workspace_id,
        ProjectManifest.from_project(
            Project(
                project_id,
                "Scheduler dispatch project",
                (RepositoryBinding("source", "https://example.test/source.git", role="primary"),),
                ExecutionProfile(runtime=RuntimeProfileRef("python", "3.11")),
            )
        ),
        now=NOW,
    )
    workflow_id = WorkflowId(f"scheduler-dispatch-workflow-{uuid4().hex}")
    node = Node.create(
        operator=OperatorRef("notebook.run"),
        instance_key=f"scheduler-dispatch-task-{uuid4().hex}",
        params={"target": "notebooks/etl.ronin.json", "parameters": {}},
    )
    workflow = WorkflowDefinition(workflow_id, "Scheduler dispatch recovery", Pipeline((node,)))
    store.put_workflow(workspace_id, workflow, now=NOW)
    store.put_workflow_deployment(
        workspace_id,
        WorkflowDeploymentBinding(workflow.id, project_id),
        now=NOW,
    )
    run = store.create_run(
        workspace_id,
        WorkflowRunId(f"scheduler-dispatch-run-{uuid4().hex}"),
        workflow.id,
        Trigger("manual", f"scheduler-dispatch-trigger-{uuid4().hex}"),
        now=NOW,
    )

    ready = tmp_path / "postgres-scheduler-daemon-job-committed"
    child_script = """
import asyncio
import sys
import time
from pathlib import Path
from studio_core import WorkspaceId
from studio_execution import DurableExecutionService
from studio_execution.scheduler_daemon import SchedulerDaemon, SchedulerDaemonWork
from studio_orchestrator import Instant, LeaseToken
from studio_storage import (
    PostgresJobReadPort,
    PostgresSchedulerLeadershipStore,
    PostgresSchedulerSnapshotStore,
)
from studio_storage.scheduler_fencing import TaskAttemptId

dsn, workspace_value, ready_value = sys.argv[1:]
workspace_id = WorkspaceId(workspace_value)
ready = Path(ready_value)
now = Instant("2026-10-15T00:00:00.000000Z")
store = PostgresSchedulerSnapshotStore(dsn, application_name="ronin-daemon-crash-child")
leadership = PostgresSchedulerLeadershipStore(dsn, application_name="ronin-daemon-crash-child")
job_store = PostgresJobReadPort(dsn, application_name="ronin-daemon-crash-child")
service = DurableExecutionService(job_store)
submit = service.submit

async def submit_then_block(job, run):
    persisted = await submit(job, run)
    ready.write_text("Job committed", encoding="utf-8")
    while True:
        time.sleep(1)

service.submit = submit_then_block
daemon = SchedulerDaemon(
    leadership_store=leadership,
    schedule_store=store,
    event_store=store,
    backfill_store=store,
    job_service=service,
    owner="scheduler-before-process-crash",
    clock=lambda: now,
    leader_token_factory=lambda: LeaseToken("scheduler-before-process-crash-token"),
    task_attempt_factory=lambda: TaskAttemptId("scheduler-process-crash-attempt"),
    task_lease_token_factory=lambda: LeaseToken("scheduler-process-crash-task-token"),
    leader_lease_seconds=30,
    task_lease_seconds=30,
)
asyncio.run(daemon.run_once(SchedulerDaemonWork(controller_workspaces=(workspace_id,))))
"""
    process = subprocess.Popen(  # noqa: S603 - explicit Python executable and argument list
        [
            sys.executable,
            "-c",
            child_script,
            schema_dsn,
            str(workspace_id),
            str(ready),
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=_qualification_subprocess_environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while process.poll() is None and not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if not ready.exists():
            stdout, stderr = process.communicate(timeout=5)
            raise AssertionError(
                f"Scheduler daemon did not commit its Job before exit; "
                f"stdout={stdout!r}, stderr={stderr!r}"
            )
        process.kill()
    finally:
        if process.poll() is None:
            process.kill()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)

    intents = store.list_execution_intents()
    assert len(intents) == 1
    intent = intents[0]
    job_store = PostgresJobReadPort(
        schema_dsn,
        application_name="ronin-scheduler-daemon-dispatch-recovery",
    )
    persisted = job_store.get_job(intent.job.id)
    assert persisted is not None
    assert persisted.request_digest == intent.job.request_digest

    restart_now = Instant("2026-10-15T00:00:31.000000Z")
    example_workspace = Path(__file__).resolve().parents[2] / "examples"

    async def recover() -> None:
        clock_value = restart_now
        service = DurableExecutionService(job_store)
        daemon = SchedulerDaemon(
            leadership_store=leadership,
            schedule_store=store,
            event_store=store,
            backfill_store=store,
            job_service=service,
            owner="scheduler-after-process-crash",
            clock=lambda: clock_value,
            leader_token_factory=lambda: LeaseToken("scheduler-after-process-crash-token"),
            task_attempt_factory=lambda: TaskAttemptId("scheduler-after-crash-next-attempt"),
            task_lease_token_factory=lambda: LeaseToken("scheduler-after-crash-task-token"),
            leader_lease_seconds=30,
            task_lease_seconds=30,
        )
        try:
            cycle = await daemon.run_once(
                SchedulerDaemonWork(controller_workspaces=(workspace_id,))
            )
            assert cycle.is_leader
            assert cycle.leader_generation == 2
            assert len(cycle.controller_cycles) == 1
            assert cycle.controller_cycles[0].published is None
            assert cycle.controller_cycles[0].dispatched == 1
            assert store.list_execution_intents() == (intent,)
            replayed_job = job_store.get_job(intent.job.id)
            assert replayed_job == persisted
            connection = job_store._connect()
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT COUNT(*) AS count FROM ronin_jobs WHERE project_id=%s "
                        "AND idempotency_key=%s",
                        (intent.job.project_id, intent.job.idempotency_key),
                    )
                    assert int(cursor.fetchone()["count"]) == 1
            finally:
                connection.close()

            if os.environ.get("RONIN_REAL_DOCKER_QUALIFICATION") == "1":
                from studio_runners import ContainerExecutionLimits
                from studio_worker import LocalWorkerRuntime, LocalWorkerRuntimeConfig, WorkerPaths

                image = os.environ["RONIN_DOCKER_QUALIFICATION_IMAGE"]
                worker_config = LocalWorkerRuntimeConfig(
                    paths=WorkerPaths(
                        example_workspace,
                        tmp_path / "scheduler-recovery-worker",
                    ),
                    owner="scheduler-recovery-worker",
                    image=image,
                    postgres_dsn=schema_dsn,
                    limits=ContainerExecutionLimits(
                        cpus="0.5",
                        memory="128m",
                        pids=32,
                        timeout_seconds=10.0,
                    ),
                    heartbeat_interval_seconds=10.0,
                )
                async with LocalWorkerRuntime(
                    worker_config,
                    migration_now=clock_value,
                    now=lambda: clock_value,
                ) as worker:
                    worker_outcome = await worker.run_once(
                        attempt_id=AttemptId("scheduler-recovery-worker-attempt"),
                        lease_token=LeaseToken("scheduler-recovery-worker-lease"),
                    )
                assert worker_outcome.execution is not None
                assert worker_outcome.execution.state.value == "succeeded"
                assert len(worker_outcome.execution.executed_cell_ids) == 5
                assert len(job_store.read_cell_results(intent.run.id)) == 5
            else:
                worker_claim = job_store.claim_next_run(
                    owner="scheduler-recovery-worker",
                    lease_token=LeaseToken("scheduler-recovery-worker-lease"),
                    attempt_id=AttemptId("scheduler-recovery-worker-attempt"),
                    lease_seconds=30,
                    now=clock_value,
                )
                assert worker_claim is not None
                job_store.complete_attempt(
                    worker_claim.attempt_id,
                    state=AttemptState.SUCCEEDED,
                    failure_code=None,
                    owner="scheduler-recovery-worker",
                    lease_token=worker_claim.lease_token,
                    now=clock_value,
                )

            clock_value = Instant("2026-10-15T00:00:32.000000Z")
            terminal = await daemon.run_once(
                SchedulerDaemonWork(controller_workspaces=(workspace_id,))
            )
            assert terminal.is_leader
            assert terminal.leader_generation == 2
            assert terminal.controller_cycles[0].reconciled == 1
            completed = store.get_run(workspace_id, run.id)
            assert completed is not None
            assert completed.state == "succeeded"
            task_runs = store.list_task_runs(workspace_id, run.id)
            assert len(task_runs) == 1
            assert task_runs[0].state == "succeeded"
            completed_job = job_store.get_job(intent.job.id)
            assert completed_job is not None
            assert completed_job.state == JobState.SUCCEEDED
        finally:
            await daemon.release()
            await service.aclose()

    asyncio.run(recover())


def test_postgres_workflow_http_routes_use_durable_scheduler_adapter() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(
        dsn,
        application_name="ronin-scheduler-http-qualification",
    )
    workspace_id = WorkspaceId(f"scheduler-http-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Scheduler HTTP qualification"), now=NOW)
    workflow = _workflow(f"scheduler-http-workflow-{uuid4().hex}")
    store.put_workflow(workspace_id, workflow, now=NOW)
    schedule = Schedule(ScheduleId(f"schedule-{uuid4().hex}"), workflow.id, "* * * * *")
    store.put_schedule(workspace_id, schedule, now=NOW)
    adapter = PostgresWorkflowHTTPAdapter(store, now=NOW)
    jobs = DurableExecutionService(InMemoryJobStore())
    server = WorkspaceProjectHTTPServer(
        ("127.0.0.1", 0),
        WorkspaceService(store),
        ProjectService(store),
        authenticator=StaticControlPlaneAuthenticator("scheduler-http-token"),
        authorizer=StaticControlPlaneAuthorizer(
            workspace_id,
            frozenset({"scheduler.read", "scheduler.write"}),
        ),
        workflow_reader=adapter,
        workflow_runner=adapter,
        workflow_canceller=WorkflowCancellationHTTPAdapter(store, jobs),
    )
    thread = Thread(target=server.serve_forever, name="postgres-scheduler-http", daemon=True)
    thread.start()
    try:
        address = server.server_address

        def request(method: str, path: str, payload: object | None = None):
            connection = http.client.HTTPConnection(address[0], address[1], timeout=5)
            body = None if payload is None else json.dumps(payload).encode("utf-8")
            headers = {"Authorization": "Bearer scheduler-http-token"}
            if body is not None:
                headers["Content-Type"] = "application/json"
            try:
                connection.request(method, path, body=body, headers=headers)
                response = connection.getresponse()
                result = json.loads(response.read())
                return response.status, result
            finally:
                connection.close()

        status, payload = request("GET", f"/v1/workspaces/{workspace_id}/workflows?limit=10")
        assert status == 200
        assert payload["items"][0]["id"] == workflow.id.value

        status, created = request(
            "POST",
            f"/v1/workspaces/{workspace_id}/workflows/{workflow.id}/runs",
            {
                "trigger": {"kind": "manual", "key": "manual-1", "source_ref": None},
                "idempotency_key": "request-1",
            },
        )
        assert status == 201
        run_id = created["id"]
        status, run = request("GET", f"/v1/workspaces/{workspace_id}/workflow-runs/{run_id}")
        assert status == 200
        assert run["state"] == "pending"
        assert len(run["tasks"]) == 1

        status, cancelled = request(
            "POST", f"/v1/workspaces/{workspace_id}/workflow-runs/{run_id}/cancel"
        )
        assert status == 200
        assert cancelled == {"workflow_run_id": run_id, "cancelled_jobs": 0}
        stored = store.get_run(workspace_id, WorkflowRunId(run_id))
        assert stored is not None
        assert stored.state == "cancelled"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        asyncio.run(jobs.aclose())


def test_postgres_workflow_mutations_require_active_workspace() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresWorkflowBundleImportStore(dsn, application_name="ronin-workflow-qualification")
    store.migrate()
    workspace_id = WorkspaceId(f"archived-workflow-{uuid4().hex}")
    metadata = PostgresMetadataStore(dsn, application_name="ronin-workflow-qualification")
    workspace = Workspace(workspace_id, "Archived workflow qualification")
    metadata.create_workspace(workspace, now=NOW)
    metadata.update_workspace(Workspace(workspace_id, workspace.name, state="archived"), now=NOW)
    with pytest.raises(WorkflowBundleImportConflict, match="archived"):
        store.put_workflow(workspace_id, _workflow("blocked"), now=NOW)
    with pytest.raises(WorkflowBundleImportConflict, match="does not exist"):
        store.put_workflow(WorkspaceId("missing-workspace"), _workflow("missing"), now=NOW)


def test_postgres_scheduler_run_and_task_snapshots_are_atomic_and_idempotent() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(
        dsn,
        application_name="ronin-scheduler-snapshot-qualification",
    )
    workspace_id = WorkspaceId(f"scheduler-snapshot-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Scheduler snapshot qualification"), now=NOW)
    workflow = _workflow(f"scheduler-snapshot-workflow-{uuid4().hex}")
    store.put_workflow(workspace_id, workflow, now=NOW)
    run_id = WorkflowRunId(f"scheduler-snapshot-run-{uuid4().hex}")
    trigger = Trigger("manual", f"trigger-{uuid4().hex}")

    run = store.create_run(workspace_id, run_id, workflow.id, trigger, now=NOW)
    assert store.get_run(workspace_id, run_id) == run
    tasks = store.list_task_runs(workspace_id, run_id)
    assert len(tasks) == len(workflow.pipeline.nodes)
    assert {task.node_id for task in tasks} == {node.id for node in workflow.pipeline.nodes}
    assert all(task.state == "pending" and task.attempt_count == 0 for task in tasks)
    assert store.get_run(WorkspaceId(f"other-{workspace_id}"), run_id) is None
    assert store.list_task_runs(WorkspaceId(f"other-{workspace_id}"), run_id) == ()

    branch_node = tasks[0].node_id
    expression = {"op": "equals", "field": "environment", "value": "prod"}
    context = {"environment": "dev"}
    decision = store.apply_branch_decision(
        workspace_id,
        run_id,
        branch_node,
        expression,
        context,
        now=NOW,
    )
    assert not decision.should_run
    assert store.get_branch_decision(workspace_id, run_id, branch_node) == decision
    assert (
        store.apply_branch_decision(
            workspace_id,
            run_id,
            branch_node,
            expression,
            context,
            now=NOW,
        )
        == decision
    )
    assert (
        next(
            item
            for item in store.list_task_runs(workspace_id, run_id)
            if item.node_id == branch_node
        ).state
        == "blocked"
    )
    with pytest.raises(WorkflowRunConflict, match="different content"):
        store.apply_branch_decision(
            workspace_id,
            run_id,
            branch_node,
            expression,
            {"environment": "prod"},
            now=NOW,
        )
    with pytest.raises(WorkflowNotFound, match="does not exist"):
        store.apply_branch_decision(
            workspace_id,
            run_id,
            NodeId("missing-node"),
            expression,
            context,
            now=NOW,
        )

    updated_workflow = WorkflowDefinition(workflow.id, "Updated workflow", workflow.pipeline)
    store.put_workflow(workspace_id, updated_workflow, now=NOW)
    assert store.get_workflow(workspace_id, workflow.id) == updated_workflow
    completed_run = store.get_run(workspace_id, run_id)
    assert completed_run is not None
    assert completed_run.state == "succeeded"

    # Trigger identity is idempotent even when replay supplies a different run id.
    assert (
        store.create_run(
            workspace_id,
            WorkflowRunId(f"ignored-run-{uuid4().hex}"),
            workflow.id,
            trigger,
            now=NOW,
        )
        == completed_run
    )
    with pytest.raises(WorkflowRunConflict, match="different trigger content"):
        store.create_run(
            workspace_id,
            WorkflowRunId(f"other-run-{uuid4().hex}"),
            workflow.id,
            Trigger("api", trigger.key),
            now=NOW,
        )
    with pytest.raises(WorkflowRunConflict, match="run id already exists"):
        store.create_run(
            workspace_id,
            run_id,
            workflow.id,
            Trigger("api", f"other-trigger-{uuid4().hex}"),
            now=NOW,
        )
    with pytest.raises(WorkflowNotFound):
        store.create_run(
            workspace_id,
            WorkflowRunId(f"missing-run-{uuid4().hex}"),
            WorkflowId("missing-workflow"),
            Trigger("manual", "missing-trigger"),
            now=NOW,
        )

    concurrent_trigger = Trigger("api", f"concurrent-trigger-{uuid4().hex}")
    candidate_run_ids = tuple(WorkflowRunId(f"concurrent-run-{uuid4().hex}") for _ in range(4))
    with ThreadPoolExecutor(max_workers=len(candidate_run_ids)) as executor:
        concurrent_runs = tuple(
            executor.map(
                lambda candidate: store.create_run(
                    workspace_id,
                    candidate,
                    workflow.id,
                    concurrent_trigger,
                    now=NOW,
                ),
                candidate_run_ids,
            )
        )
    assert len({item.id for item in concurrent_runs}) == 1
    assert len(store.list_task_runs(workspace_id, concurrent_runs[0].id)) == len(
        workflow.pipeline.nodes
    )

    reopened = PostgresSchedulerSnapshotStore(
        dsn,
        application_name="ronin-scheduler-snapshot-reopen-qualification",
    )
    assert reopened.get_run(workspace_id, run_id) == completed_run
    reopened_tasks = reopened.list_task_runs(workspace_id, run_id)
    assert len(reopened_tasks) == len(tasks)
    assert next(item for item in reopened_tasks if item.node_id == branch_node).state == "blocked"
    assert reopened.get_branch_decision(workspace_id, run_id, branch_node) == decision


def test_postgres_scheduler_rejects_late_branch_decision_without_mutating_terminal_task() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(dsn)
    workspace_id = WorkspaceId(f"scheduler-late-branch-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Late branch"), now=NOW)
    workflow = _workflow(f"scheduler-late-branch-workflow-{uuid4().hex}")
    store.put_workflow(workspace_id, workflow, now=NOW)
    run_id = WorkflowRunId(f"scheduler-late-branch-run-{uuid4().hex}")
    store.create_run(workspace_id, run_id, workflow.id, Trigger("manual", "late"), now=NOW)
    node = workflow.pipeline.nodes[0]

    connection = store._connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE ronin_task_runs SET state='succeeded' "
                "WHERE workspace_id=%s AND workflow_run_id=%s",
                (str(workspace_id), str(run_id)),
            )
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    with pytest.raises(WorkflowRunConflict, match="after task execution has started"):
        store.apply_branch_decision(
            workspace_id,
            run_id,
            node.id,
            {"op": "equals", "field": "environment", "value": "prod"},
            {"environment": "dev"},
            now=NOW,
        )
    assert store.list_task_runs(workspace_id, run_id)[0].state == "succeeded"
    assert store.get_branch_decision(workspace_id, run_id, node.id) is None


def test_postgres_scheduler_attempt_leases_fence_workers_and_reclaim_expiry() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(dsn, application_name="ronin-scheduler-attempt-lease")
    workspace_id = WorkspaceId(f"scheduler-lease-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Scheduler lease"), now=NOW)
    node = Node.create(operator=OperatorRef("notebook.run"), instance_key="lease-task")
    workflow = WorkflowDefinition(
        WorkflowId(f"scheduler-lease-workflow-{uuid4().hex}"),
        "Scheduler lease",
        Pipeline((node,)),
        (
            TaskPolicy(
                node.id,
                retry=RetryPolicy(max_attempts=2),
                pool="lease-workers",
            ),
        ),
    )
    store.put_workflow(workspace_id, workflow, now=NOW)
    run_id = WorkflowRunId(f"scheduler-lease-run-{uuid4().hex}")
    store.create_run(workspace_id, run_id, workflow.id, Trigger("manual", "lease"), now=NOW)

    assert (
        store.claim_next_task(
            owner="worker-one",
            lease_token=LeaseToken(f"lease-{uuid4().hex}"),
            attempt_id=TaskAttemptId(f"attempt-{uuid4().hex}"),
            lease_seconds=30,
            now=NOW,
            workspace_id=workspace_id,
        )
        is None
    )
    pool = ResourcePoolDefinition("lease-workers", 1)
    assert store.put_resource_pool(workspace_id, pool, now=NOW) == pool
    assert store.put_resource_pool(workspace_id, pool, now=NOW) == pool
    assert store.get_resource_pool(workspace_id, pool.name) == pool
    assert store.list_resource_pools(workspace_id) == (pool,)

    first = store.claim_next_task(
        owner="worker-one",
        lease_token=LeaseToken(f"lease-{uuid4().hex}"),
        attempt_id=TaskAttemptId(f"attempt-{uuid4().hex}"),
        lease_seconds=30,
        now=NOW,
        workspace_id=workspace_id,
    )
    assert first is not None
    assert first.pool_name == pool.name
    assert store.resource_pool_usage(workspace_id, pool.name) == 1
    assert (
        store.claim_next_task(
            owner="worker-two",
            lease_token=LeaseToken(f"lease-{uuid4().hex}"),
            attempt_id=TaskAttemptId(f"attempt-{uuid4().hex}"),
            lease_seconds=30,
            now=NOW,
            workspace_id=workspace_id,
        )
        is None
    )

    with pytest.raises(ValueError, match="ownership lost"):
        store.heartbeat_task(
            workspace_id,
            first.attempt_id,
            owner="worker-two",
            lease_token=first.lease_token,
            lease_seconds=30,
            now=NOW,
        )

    expired_at = Instant("2026-10-15T00:00:31.000000Z")
    assert store.reclaim_expired(now=expired_at) == 1
    second = store.claim_next_task(
        owner="worker-two",
        lease_token=LeaseToken(f"lease-{uuid4().hex}"),
        attempt_id=TaskAttemptId(f"attempt-{uuid4().hex}"),
        lease_seconds=30,
        now=expired_at,
        workspace_id=workspace_id,
    )
    assert second is not None
    assert second.attempt_ordinal == 2
    with pytest.raises(ValueError, match="ownership lost"):
        store.complete_task(
            workspace_id,
            first.attempt_id,
            owner=first.lease_owner,
            lease_token=first.lease_token,
            succeeded=True,
            failure_code=None,
            now=expired_at,
        )

    renewed_until = store.heartbeat_task(
        workspace_id,
        second.attempt_id,
        owner=second.lease_owner,
        lease_token=second.lease_token,
        lease_seconds=60,
        now=expired_at,
    )
    assert renewed_until == Instant("2026-10-15T00:01:31.000000Z")
    store.complete_task(
        workspace_id,
        second.attempt_id,
        owner=second.lease_owner,
        lease_token=second.lease_token,
        succeeded=True,
        failure_code=None,
        now=expired_at,
    )
    assert store.get_run(workspace_id, run_id).state == "succeeded"  # type: ignore[union-attr]
    assert store.resource_pool_usage(workspace_id, pool.name) == 0


def test_postgres_scheduler_execution_outbox_survives_expiry_and_reconciles(
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    from studio_storage.postgres_core import _psycopg

    psycopg, _ = _psycopg()
    schema = f"scheduler_outbox_{uuid4().hex}"
    connection = psycopg.connect(dsn)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE SCHEMA {schema}")
        connection.commit()
    finally:
        connection.close()
    schema_dsn = psycopg.conninfo.make_conninfo(dsn, options=f"-c search_path={schema},public")

    def drop_schema() -> None:
        cleanup = psycopg.connect(dsn)
        try:
            with cleanup.cursor() as cursor:
                cursor.execute(f"DROP SCHEMA {schema} CASCADE")
            cleanup.commit()
        finally:
            cleanup.close()

    request.addfinalizer(drop_schema)
    store = PostgresSchedulerSnapshotStore(schema_dsn, application_name="ronin-scheduler-outbox")
    connection = store._connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE ronin_scheduler_schedule_fires")
            cursor.execute("DROP TABLE ronin_scheduler_schedule_cursors")
            cursor.execute("DROP TABLE ronin_task_timeout_requests")
            cursor.execute("DROP TABLE ronin_workflow_deployments")
            cursor.execute("DROP TABLE ronin_scheduler_backfill_runs")
            cursor.execute("DROP TABLE ronin_scheduler_backfill_plans")
            cursor.execute("DROP TABLE ronin_scheduler_backfills")
            cursor.execute("DROP TABLE ronin_scheduler_event_deliveries")
            cursor.execute("DROP TABLE ronin_scheduler_events")
            cursor.execute("DROP TABLE ronin_event_triggers")
            cursor.execute("DROP TABLE ronin_task_execution_intents")
            cursor.execute("DROP TABLE ronin_task_execution_links")
            cursor.execute("DELETE FROM ronin_scheduler_schema_migrations WHERE version>=4")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    # Exercise the production upgrade path from the current schema-3 main branch.
    store = PostgresSchedulerSnapshotStore(schema_dsn, application_name="ronin-scheduler-outbox")
    workspace_id = WorkspaceId(f"scheduler-outbox-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Scheduler outbox"), now=NOW)
    workflow_id = WorkflowId(f"scheduler-outbox-workflow-{uuid4().hex}")
    node = Node.create(
        operator=OperatorRef("notebook.run"),
        instance_key=f"task-{uuid4().hex}",
        params={"target": "notebooks/demo.ronin.json", "parameters": {}},
    )
    workflow = WorkflowDefinition(workflow_id, "Scheduler outbox", Pipeline((node,)))
    store.put_workflow(workspace_id, workflow, now=NOW)
    run = store.create_run(
        workspace_id,
        WorkflowRunId(f"scheduler-outbox-run-{uuid4().hex}"),
        workflow.id,
        Trigger("manual", f"outbox-{uuid4().hex}"),
        now=NOW,
    )
    claim = store.claim_next_task(
        owner="outbox-worker",
        lease_token=LeaseToken(f"lease-{uuid4().hex}"),
        attempt_id=TaskAttemptId(f"attempt-{uuid4().hex}"),
        lease_seconds=30,
        now=NOW,
        workspace_id=workspace_id,
    )
    assert claim is not None
    plan = plan_scheduler_execution(claim, run, "postgres-outbox-project", now=NOW)
    intent = store.put_execution_intent(
        workspace_id,
        claim.attempt_id,
        job=plan.job,
        run=plan.run,
        owner=claim.lease_owner,
        lease_token=claim.lease_token,
        now=NOW,
    )
    assert (
        store.put_execution_intent(
            workspace_id,
            claim.attempt_id,
            job=plan.job,
            run=plan.run,
            owner=claim.lease_owner,
            lease_token=claim.lease_token,
            now=NOW,
        )
        == intent
    )
    assert store.get_execution_link(workspace_id, claim.attempt_id) == intent.link
    assert store.get_execution_intent(workspace_id, claim.attempt_id) == intent
    assert intent in store.list_execution_intents()

    expired_at = Instant("2026-10-15T00:00:31.000000Z")
    assert store.reclaim_expired(now=expired_at) == 0
    assert (
        store.claim_next_task(
            owner="outbox-worker-restarted",
            lease_token=LeaseToken(f"lease-{uuid4().hex}"),
            attempt_id=TaskAttemptId(f"attempt-{uuid4().hex}"),
            lease_seconds=30,
            now=expired_at,
            workspace_id=workspace_id,
        )
        is None
    )

    ready = tmp_path / "postgres-dispatcher-ready"
    child_script = """
import asyncio
import sys
import time
from pathlib import Path
from studio_core import WorkspaceId
from studio_execution import DurableExecutionService
from studio_execution.scheduler_dispatch import dispatch_execution_intent
from studio_storage import PostgresJobReadPort, PostgresSchedulerSnapshotStore
from studio_storage.scheduler_fencing import TaskAttemptId

dsn, workspace_value, attempt_value, ready_value = sys.argv[1:]
workspace_id = WorkspaceId(workspace_value)
attempt_id = TaskAttemptId(attempt_value)
ready = Path(ready_value)

async def dispatch_once():
    scheduler = PostgresSchedulerSnapshotStore(
        dsn, application_name="ronin-postgres-dispatcher-child"
    )
    intent = scheduler.get_execution_intent(workspace_id, attempt_id)
    assert intent is not None
    service = DurableExecutionService(
        PostgresJobReadPort(dsn, application_name="ronin-postgres-dispatcher-child")
    )
    try:
        submitted = await dispatch_execution_intent(intent, service)
        assert submitted.id == intent.job.id
        assert submitted.request_digest == intent.job.request_digest
    finally:
        await service.aclose()

asyncio.run(dispatch_once())
ready.write_text("durable PostgreSQL submit complete", encoding="utf-8")
while True:
    time.sleep(1)
"""
    process = subprocess.Popen(  # noqa: S603 - explicit Python executable and argument list
        [
            sys.executable,
            "-c",
            child_script,
            schema_dsn,
            str(workspace_id),
            str(claim.attempt_id),
            str(ready),
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=_qualification_subprocess_environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 30
        while process.poll() is None and not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        if not ready.exists():
            stdout, stderr = process.communicate(timeout=5)
            raise AssertionError(
                f"PostgreSQL dispatcher did not commit Job before exit; stdout={stdout!r}, "
                f"stderr={stderr!r}"
            )
        process.kill()
    finally:
        if process.poll() is None:
            process.kill()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)

    store = PostgresSchedulerSnapshotStore(
        schema_dsn, application_name="ronin-postgres-dispatcher-restart"
    )
    recovered = store.get_execution_intent(workspace_id, claim.attempt_id)
    assert recovered == intent
    job_store = PostgresJobReadPort(schema_dsn, application_name="ronin-scheduler-task-evidence")
    service = DurableExecutionService(job_store)
    replayed = asyncio.run(dispatch_execution_intent(recovered, service))
    assert replayed.id == intent.job.id
    assert replayed.request_digest == intent.job.request_digest
    worker_claim = job_store.claim_next_run(
        owner="task-evidence-worker",
        lease_token=LeaseToken(f"lease-{uuid4().hex}"),
        attempt_id=AttemptId(f"attempt-{uuid4().hex}"),
        lease_seconds=30,
        now=NOW,
    )
    assert worker_claim is not None
    evidence = StoredEvidenceRef(
        plan.run.id,
        "cell-1",
        "stdout",
        "sha256",
        "a" * 64,
        "text/plain",
        2,
        "local://task-evidence",
    )
    job_store.put_evidence(
        worker_claim.attempt_id,
        evidence,
        owner="task-evidence-worker",
        lease_token=worker_claim.lease_token,
        now=NOW,
    )
    job_store.complete_attempt(
        worker_claim.attempt_id,
        state=AttemptState.SUCCEEDED,
        failure_code=None,
        owner="task-evidence-worker",
        lease_token=worker_claim.lease_token,
        now=NOW,
    )
    assert store.read_task_evidence(workspace_id, claim.attempt_id) == (evidence,)
    assert store.read_task_evidence(WorkspaceId(f"other-{workspace_id}"), claim.attempt_id) == ()
    assert store.read_task_evidence(workspace_id, TaskAttemptId(f"missing-{uuid4().hex}")) == ()

    assert asyncio.run(reconcile_execution_intent(recovered, service, store, now=NOW))
    asyncio.run(service.aclose())

    terminal = replace(
        plan.job,
        state=JobState.SUCCEEDED,
        updated_at=expired_at,
    )
    assert store.reconcile_execution(
        workspace_id,
        claim.attempt_id,
        terminal,
        now=expired_at,
    )
    assert store.get_run(workspace_id, run.id).state == "succeeded"  # type: ignore[union-attr]
    assert store.reconcile_execution(
        workspace_id,
        claim.attempt_id,
        terminal,
        now=expired_at,
    )


def test_postgres_scheduler_event_inbox_freezes_and_replays_deliveries(
    request: pytest.FixtureRequest,
) -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    from studio_storage.postgres_core import _psycopg

    psycopg, _ = _psycopg()
    schema = f"scheduler_events_{uuid4().hex}"
    connection = psycopg.connect(dsn)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE SCHEMA {schema}")
        connection.commit()
    finally:
        connection.close()
    schema_dsn = psycopg.conninfo.make_conninfo(dsn, options=f"-c search_path={schema},public")

    def drop_schema() -> None:
        cleanup = psycopg.connect(dsn)
        try:
            with cleanup.cursor() as cursor:
                cursor.execute(f"DROP SCHEMA {schema} CASCADE")
            cleanup.commit()
        finally:
            cleanup.close()

    request.addfinalizer(drop_schema)
    store = PostgresSchedulerSnapshotStore(schema_dsn, application_name="ronin-scheduler-events")
    connection = store._connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE ronin_scheduler_schedule_fires")
            cursor.execute("DROP TABLE ronin_scheduler_schedule_cursors")
            cursor.execute("DROP TABLE ronin_task_timeout_requests")
            cursor.execute("DROP TABLE ronin_workflow_deployments")
            cursor.execute("DROP TABLE ronin_scheduler_backfill_runs")
            cursor.execute("DROP TABLE ronin_scheduler_backfill_plans")
            cursor.execute("DROP TABLE ronin_scheduler_backfills")
            cursor.execute("DROP TABLE ronin_scheduler_event_deliveries")
            cursor.execute("DROP TABLE ronin_scheduler_events")
            cursor.execute("DROP TABLE ronin_event_triggers")
            cursor.execute("DELETE FROM ronin_scheduler_schema_migrations WHERE version>=5")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    # Exercise the production upgrade path from the current schema-4 main branch.
    store = PostgresSchedulerSnapshotStore(schema_dsn, application_name="ronin-scheduler-events")

    workspace_id = WorkspaceId(f"scheduler-events-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Scheduler events"), now=NOW)
    workflow = _workflow(f"scheduler-events-workflow-{uuid4().hex}")
    store.put_workflow(workspace_id, workflow, now=NOW)
    pretrigger_event = SchedulerEventRecord(
        workspace_id,
        SchedulerEventId(f"pretrigger-event-{uuid4().hex}"),
        "asset.updated",
        "catalog",
        "asset-1",
        "c" * 64,
        NOW,
        NOW,
    )
    # The streaming bridge calls ingest_events() without event_batch().  A
    # prior batch with no triggers must not poison the next batch after a
    # trigger is committed on the same store instance.
    assert store.ingest_events((pretrigger_event,)) == ((),)
    definition = EventTriggerDefinition(
        EventTriggerId(f"trigger-{uuid4().hex}"),
        workflow.id,
        "asset.updated",
        source_ref="catalog",
        subject_ref="asset-1",
    )
    assert store.put_event_trigger(workspace_id, definition, now=NOW) == definition
    assert store.put_event_trigger(workspace_id, definition, now=NOW) == definition
    assert store.list_event_triggers(workspace_id) == (definition,)

    posttrigger_event = replace(
        pretrigger_event,
        id=SchedulerEventId(f"posttrigger-event-{uuid4().hex}"),
    )
    posttrigger_delivery = EventDelivery(workspace_id, posttrigger_event.id, definition)
    assert store.ingest_events((posttrigger_event,)) == ((posttrigger_delivery,),)
    assert store.deliver_event(posttrigger_delivery, now=NOW).state == "delivered"

    event = SchedulerEventRecord(
        workspace_id,
        SchedulerEventId(f"event-{uuid4().hex}"),
        "asset.updated",
        "catalog",
        "asset-1",
        "a" * 64,
        NOW,
        NOW,
    )
    deliveries = store.ingest_event(event)
    assert deliveries == (EventDelivery(workspace_id, event.id, definition),)
    assert store.get_event(workspace_id, event.id) == event
    with ThreadPoolExecutor(max_workers=2) as executor:
        replayed = tuple(executor.map(lambda _index: store.ingest_event(event), range(2)))
    assert replayed == (deliveries, deliveries)
    with pytest.raises(SchedulerEventConflict, match="conflicting content"):
        store.ingest_event(replace(event, payload_digest="b" * 64))

    updated = replace(definition, event_type="asset.deleted")
    store.put_event_trigger(workspace_id, updated, now=NOW)
    assert store.ingest_event(event) == deliveries
    assert store.list_pending_deliveries(workspace_id) == deliveries
    alternate_workflow = _workflow(f"scheduler-events-alternate-{uuid4().hex}")
    store.put_workflow(workspace_id, alternate_workflow, now=NOW)
    forged = replace(
        deliveries[0],
        trigger=replace(definition, workflow_id=alternate_workflow.id),
    )
    with pytest.raises(SchedulerEventConflict, match="frozen snapshot"):
        store.deliver_event(forged, now=NOW)
    assert store.list_pending_deliveries(workspace_id) == deliveries

    with ThreadPoolExecutor(max_workers=2) as executor:
        delivered_results = tuple(
            executor.map(
                lambda _index: store.deliver_event(deliveries[0], now=NOW),
                range(2),
            )
        )
    delivered = delivered_results[0]
    assert delivered.state == "delivered"
    assert delivered.workflow_run_id is not None
    assert delivered_results == (delivered, delivered)
    assert store.deliver_event(deliveries[0], now=NOW) == delivered
    assert store.list_pending_deliveries(workspace_id) == ()
    assert tuple(
        item
        for item in store.list_event_deliveries(workspace_id)
        if item.event_id == delivered.event_id
    ) == (delivered,)
    assert store.get_run(workspace_id, delivered.workflow_run_id) is not None

    unmatched = replace(
        event,
        id=SchedulerEventId(f"event-{uuid4().hex}"),
        event_type="asset.updated",
        subject_ref="asset-2",
    )
    assert store.ingest_event(unmatched) == ()


def test_postgres_scheduler_leadership_is_generation_fenced_and_persistent() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerLeadershipStore(dsn)
    # Docker qualification runs this suite more than once against one database.
    connection = store._connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM ronin_scheduler_leader_lease WHERE scope='scheduler'")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    assert store.get_scheduler_leader() is None
    first_token = LeaseToken(f"leader-token-{uuid4().hex}")
    first = store.acquire_scheduler_leadership(
        owner="leader-one",
        lease_token=first_token,
        lease_seconds=10,
        now=NOW,
    )
    assert first is not None
    assert first.generation == 1
    assert store.get_scheduler_leader() == first
    assert (
        store.acquire_scheduler_leadership(
            owner="leader-one",
            lease_token=first_token,
            lease_seconds=10,
            now=NOW,
        )
        == first
    )
    assert (
        store.acquire_scheduler_leadership(
            owner="leader-two",
            lease_token=LeaseToken(f"leader-token-{uuid4().hex}"),
            lease_seconds=10,
            now=NOW,
        )
        is None
    )
    assert (
        store.assert_scheduler_leadership(first, now=Instant("2026-10-15T00:00:05.000000Z"))
        == first
    )
    renewed = store.heartbeat_scheduler_leadership(
        first,
        lease_seconds=10,
        now=Instant("2026-10-15T00:00:05.000000Z"),
    )
    assert renewed.generation == first.generation
    assert renewed.lease_expires_at == Instant("2026-10-15T00:00:15.000000Z")

    replacement = store.acquire_scheduler_leadership(
        owner="leader-two",
        lease_token=LeaseToken(f"leader-token-{uuid4().hex}"),
        lease_seconds=10,
        now=Instant("2026-10-15T00:00:15.000000Z"),
    )
    assert replacement is not None
    assert replacement.generation == 2
    with pytest.raises(SchedulerLeadershipLost, match="lost"):
        store.assert_scheduler_leadership(renewed, now=Instant("2026-10-15T00:00:16.000000Z"))
    with pytest.raises(SchedulerLeadershipLost, match="lost"):
        store.heartbeat_scheduler_leadership(
            renewed,
            lease_seconds=10,
            now=Instant("2026-10-15T00:00:16.000000Z"),
        )
    with pytest.raises(SchedulerLeadershipLost, match="lost"):
        store.release_scheduler_leadership(renewed, now=Instant("2026-10-15T00:00:16.000000Z"))

    reopened = PostgresSchedulerLeadershipStore(dsn)
    assert reopened.get_scheduler_leader() == replacement
    reopened.release_scheduler_leadership(
        replacement,
        now=Instant("2026-10-15T00:00:16.000000Z"),
    )
    with pytest.raises(SchedulerLeadershipLost, match="lost"):
        reopened.assert_scheduler_leadership(
            replacement,
            now=Instant("2026-10-15T00:00:16.000000Z"),
        )
    contenders = (
        ("concurrent-one", LeaseToken(f"leader-token-{uuid4().hex}")),
        ("concurrent-two", LeaseToken(f"leader-token-{uuid4().hex}")),
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        acquired = tuple(
            executor.map(
                lambda contender: reopened.acquire_scheduler_leadership(
                    owner=contender[0],
                    lease_token=contender[1],
                    lease_seconds=10,
                    now=Instant("2026-10-15T00:00:16.000000Z"),
                ),
                contenders,
            )
        )
    winners = tuple(item for item in acquired if item is not None)
    assert len(winners) == 1
    assert winners[0].generation == replacement.generation + 1


def test_postgres_scheduler_backfill_runs_through_the_service_and_survives_reopen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    store = PostgresSchedulerSnapshotStore(dsn, application_name="ronin-scheduler-backfill")
    workspace_id = WorkspaceId(f"scheduler-backfill-ws-{uuid4().hex}")
    store.create_workspace(Workspace(workspace_id, "Scheduler backfill"), now=NOW)
    workflow = _workflow(f"scheduler-backfill-workflow-{uuid4().hex}")
    schedule = Schedule(
        ScheduleId(f"scheduler-backfill-schedule-{uuid4().hex}"), workflow.id, "* * * * *"
    )
    store.commit_workflow_import(workspace_id, (workflow,), (schedule,), now=NOW)
    start = Instant("2026-10-15T00:01:00.000000Z")
    end = Instant("2026-10-15T00:02:00.000000Z")
    backfill = BackfillRequest(
        BackfillId(f"scheduler-backfill-{uuid4().hex}"), schedule.id, start, end
    )
    plan = store.create_backfill_plan(workspace_id, backfill, max_concurrency=1, now=NOW)
    assert store.create_backfill_plan(workspace_id, backfill, max_concurrency=1, now=NOW) == plan
    assert store.list_active_backfills(workspace_id) == (backfill.id,)
    with pytest.raises(BackfillConflict, match="generation is not complete"):
        store.complete_backfill(workspace_id, backfill.id, now=NOW)
    with pytest.raises(BackfillConflict, match="different content"):
        store.create_backfill_plan(workspace_id, backfill, max_concurrency=2, now=NOW)
    with pytest.raises(ValueError, match="max_concurrency must be positive"):
        store.create_backfill_plan(workspace_id, backfill, max_concurrency=0, now=NOW)

    standalone = BackfillRequest(
        BackfillId(f"scheduler-backfill-standalone-{uuid4().hex}"), schedule.id, start, end
    )
    assert store.create_backfill(workspace_id, standalone, now=NOW) == standalone
    assert store.create_backfill(workspace_id, standalone, now=NOW) == standalone
    assert store.get_backfill(workspace_id, standalone.id) == standalone
    assert store.get_backfill(workspace_id, BackfillId("missing-backfill")) is None
    with pytest.raises(BackfillConflict, match="different content"):
        store.create_backfill(
            workspace_id,
            replace(standalone, end_at=Instant("2026-10-15T00:03:00.000000Z")),
            now=NOW,
        )
    with pytest.raises(ValueError, match="start pending"):
        store.create_backfill(workspace_id, replace(standalone, state="running"), now=NOW)
    with pytest.raises(BackfillConflict, match="schedule does not exist"):
        store.create_backfill(
            workspace_id,
            replace(
                standalone,
                id=BackfillId(f"missing-schedule-{uuid4().hex}"),
                schedule_id=ScheduleId("missing"),
            ),
            now=NOW,
        )

    # Workflow edits after plan creation must not alter the historical snapshot.
    updated_workflow = WorkflowDefinition(workflow.id, "Updated", workflow.pipeline)
    store.put_workflow(workspace_id, updated_workflow, now=NOW)
    service = SchedulerBackfillService(store)
    reservation = store._reserve_snapshot_backfill_run(workspace_id, backfill.id, start, now=NOW)
    assert reservation.state == "reserved"

    async def generate_first_fire() -> tuple[BackfillTickResult, BackfillTickResult]:
        return await asyncio.gather(
            service.tick(workspace_id, backfill.id, now=NOW, max_new_runs=1),
            service.tick(workspace_id, backfill.id, now=NOW, max_new_runs=1),
        )

    first_results = asyncio.run(generate_first_fire())
    assert all(result.active_runs == 1 for result in first_results)
    first_runs = store.list_backfill_runs(workspace_id, backfill.id)
    assert len(first_runs) == 1
    assert first_runs[0].state == "created"
    first_id = first_runs[0].workflow_run_id
    stored_first = store.get_run(workspace_id, first_id)
    assert stored_first is not None
    assert stored_first.workflow_snapshot.name == workflow.name
    assert store.count_active_backfill_runs(workspace_id, backfill.id) == 1
    assert len(store.list_task_runs(workspace_id, first_id)) == len(workflow.pipeline.nodes)

    # A new logical slot is throttled until the previous workflow is terminal.
    with pytest.raises(BackfillCapacityExhausted):
        store.create_snapshot_backfill_run(workspace_id, backfill.id, logical_time=end, now=NOW)
    connection = store._connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE ronin_workflow_runs SET state='succeeded' "
                "WHERE workspace_id=%s AND workflow_run_id=%s",
                (str(workspace_id), str(first_id)),
            )
        connection.commit()
    finally:
        connection.close()
    assert store.count_active_backfill_runs(workspace_id, backfill.id) == 0

    second_result = asyncio.run(service.tick(workspace_id, backfill.id, now=NOW))
    assert len(second_result.fires) == 1
    assert second_result.fires[0].logical_time == end
    assert second_result.generation_complete
    assert len(store.list_backfill_runs(workspace_id, backfill.id)) == 2
    with pytest.raises(BackfillConflict, match="still has active runs"):
        store.complete_backfill(workspace_id, backfill.id, now=NOW)
    with pytest.raises(BackfillConflict, match="cannot be reopened"):
        store.advance_backfill_cursor(
            workspace_id,
            backfill.id,
            through=end,
            generation_complete=False,
            now=NOW,
        )
    with pytest.raises(ValueError, match="must not move backwards"):
        store.advance_backfill_cursor(
            workspace_id,
            backfill.id,
            through=start,
            generation_complete=False,
            now=NOW,
        )

    second_id = second_result.fires[0].workflow_run_id
    connection = store._connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE ronin_workflow_runs SET state='succeeded' "
                "WHERE workspace_id=%s AND workflow_run_id=%s",
                (str(workspace_id), str(second_id)),
            )
        connection.commit()
    finally:
        connection.close()
    final_result = asyncio.run(service.tick(workspace_id, backfill.id, now=NOW))
    assert final_result.generation_complete
    assert store.get_backfill(workspace_id, backfill.id) == replace(backfill, state="completed")
    with pytest.raises(BackfillConflict, match="completed backfill cannot be cancelled"):
        store.cancel_backfill(workspace_id, backfill.id, now=NOW)

    cancelled = BackfillRequest(
        BackfillId(f"scheduler-backfill-cancelled-{uuid4().hex}"), schedule.id, start, end
    )
    store.create_backfill_plan(workspace_id, cancelled, max_concurrency=1, now=NOW)
    assert store.cancel_backfill(workspace_id, cancelled.id, now=NOW) == replace(
        cancelled, state="cancelled"
    )
    assert store.cancel_backfill(workspace_id, cancelled.id, now=NOW) == replace(
        cancelled, state="cancelled"
    )
    with pytest.raises(KeyError, match="missing-backfill"):
        store.cancel_backfill(workspace_id, BackfillId("missing-backfill"), now=NOW)
    with pytest.raises(BackfillConflict, match="cannot reserve run for cancelled backfill"):
        store.create_snapshot_backfill_run(workspace_id, cancelled.id, logical_time=start, now=NOW)
    with pytest.raises(BackfillConflict, match="cancelled backfill cannot be completed"):
        store.complete_backfill(workspace_id, cancelled.id, now=NOW)
    reopened = PostgresSchedulerSnapshotStore(dsn, application_name="ronin-scheduler-backfill")
    assert reopened.list_backfill_runs(workspace_id, backfill.id) == store.list_backfill_runs(
        workspace_id, backfill.id
    )

    racing_cancel = BackfillRequest(
        BackfillId(f"scheduler-backfill-racing-cancel-{uuid4().hex}"), schedule.id, start, end
    )
    store.create_backfill_plan(workspace_id, racing_cancel, max_concurrency=1, now=NOW)
    reserve = store._reserve_snapshot_backfill_run

    def reserve_then_cancel(
        target_workspace: WorkspaceId,
        target_backfill: BackfillId,
        logical_time: Instant,
        *,
        now: Instant,
    ) -> BackfillRun:
        reserved = reserve(target_workspace, target_backfill, logical_time, now=now)
        store.cancel_backfill(target_workspace, target_backfill, now=now)
        return reserved

    with monkeypatch.context() as patch:
        patch.setattr(store, "_reserve_snapshot_backfill_run", reserve_then_cancel)
        with pytest.raises(BackfillConflict, match="cancelled backfill cannot create"):
            store.create_snapshot_backfill_run(
                workspace_id, racing_cancel.id, logical_time=start, now=NOW
            )
    racing_runs = store.list_backfill_runs(workspace_id, racing_cancel.id)
    assert len(racing_runs) == 1
    assert racing_runs[0].state == "reserved"
    assert store.get_run(workspace_id, racing_runs[0].workflow_run_id) is None


def test_postgres_scheduler_backfill_migrates_schema_five_to_six(
    request: pytest.FixtureRequest,
) -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    from studio_storage.postgres_core import _psycopg

    psycopg, _ = _psycopg()
    schema = f"scheduler_backfill_migration_{uuid4().hex}"
    connection = psycopg.connect(dsn)
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"CREATE SCHEMA {schema}")
        connection.commit()
    finally:
        connection.close()
    schema_dsn = psycopg.conninfo.make_conninfo(dsn, options=f"-c search_path={schema},public")

    def drop_schema() -> None:
        cleanup = psycopg.connect(dsn)
        try:
            with cleanup.cursor() as cursor:
                cursor.execute(f"DROP SCHEMA {schema} CASCADE")
            cleanup.commit()
        finally:
            cleanup.close()

    request.addfinalizer(drop_schema)
    store = PostgresSchedulerSnapshotStore(schema_dsn, application_name="ronin-backfill-migration")
    connection = store._connect()
    try:
        with connection.cursor() as cursor:
            cursor.execute("DROP TABLE ronin_scheduler_schedule_fires")
            cursor.execute("DROP TABLE ronin_scheduler_schedule_cursors")
            cursor.execute("DROP TABLE ronin_task_timeout_requests")
            cursor.execute("DROP TABLE ronin_workflow_deployments")
            cursor.execute("DROP TABLE ronin_scheduler_backfill_runs")
            cursor.execute("DROP TABLE ronin_scheduler_backfill_plans")
            cursor.execute("DROP TABLE ronin_scheduler_backfills")
            cursor.execute("DELETE FROM ronin_scheduler_schema_migrations WHERE version>=6")
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()

    PostgresSchedulerSnapshotStore(schema_dsn, application_name="ronin-backfill-migration")
    connection = psycopg.connect(schema_dsn)
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT version FROM ronin_scheduler_schema_migrations ORDER BY version")
            assert [int(row[0]) for row in cursor.fetchall()] == [
                1,
                2,
                3,
                4,
                5,
                6,
                7,
                8,
                9,
                10,
            ]
            for table in (
                "ronin_scheduler_backfills",
                "ronin_scheduler_backfill_plans",
                "ronin_scheduler_backfill_runs",
                "ronin_workflow_deployments",
                "ronin_task_timeout_requests",
                "ronin_scheduler_schedule_cursors",
                "ronin_scheduler_schedule_fires",
            ):
                cursor.execute("SELECT to_regclass(%s) AS table_name", (table,))
                assert cursor.fetchone()[0] == table
    finally:
        connection.close()
