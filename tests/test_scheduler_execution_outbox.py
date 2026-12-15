from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

from studio_core import (
    ExecutionProfile,
    Node,
    OperatorRef,
    Pipeline,
    Project,
    ProjectId,
    ProjectManifest,
    RepositoryBinding,
    RuntimeProfileRef,
    Trigger,
    WorkflowDefinition,
    WorkflowId,
    WorkflowRunId,
    Workspace,
    WorkspaceId,
)
from studio_execution import DurableExecutionService
from studio_execution.scheduler_bridge import plan_scheduler_execution
from studio_execution.scheduler_dispatch import dispatch_execution_intent
from studio_orchestrator import Instant, JobState, LeaseToken
from studio_storage import InMemoryJobStore, SqliteJobStore
from studio_storage.scheduler_execution import SchedulerExecutionLinkStore
from studio_storage.scheduler_fencing import TaskAttemptId
from studio_storage.workspaces import SqliteWorkspaceStore

from tools.artifact_qualification import _qualification_subprocess_environment

NOW = "2026-09-12T20:00:00.000000Z"
LATER = "2026-09-12T20:02:00.000000Z"


def _manifest() -> ProjectManifest:
    return ProjectManifest.from_project(
        Project(
            ProjectId("project-1"),
            "Project",
            (RepositoryBinding("code", "https://git.example.test/repo.git", role="primary"),),
            ExecutionProfile(runtime=RuntimeProfileRef("python", "3.11")),
        )
    )


def _setup(tmp_path: Path):
    database = tmp_path / "ronin.db"
    workspace_id = WorkspaceId("workspace-1")
    workspace_store = SqliteWorkspaceStore(database, migration_now=NOW)
    workspace_store.create_workspace(Workspace(workspace_id, "Workspace"), now=NOW)
    workspace_store.register_project(workspace_id, _manifest(), now=NOW)

    node = Node.create(
        operator=OperatorRef("notebook.run"),
        instance_key="notebook-task",
        params={"target": "notebooks/demo.ronin.json", "parameters": {"limit": 5}},
    )
    workflow = WorkflowDefinition(WorkflowId("workflow-1"), "Workflow", Pipeline((node,)))
    store = SchedulerExecutionLinkStore(database, migration_now=NOW)
    store.put_workflow(workspace_id, workflow, now=NOW)
    run = store.create_run(
        workspace_id,
        WorkflowRunId("workflow-run-1"),
        workflow.id,
        Trigger("manual", "trigger-1"),
        now=NOW,
    )
    claim = store.claim_next_task(
        owner="controller-1",
        lease_token=LeaseToken("lease-1"),
        attempt_id=TaskAttemptId("attempt-1"),
        lease_seconds=30,
        now=NOW,
        workspace_id=workspace_id,
    )
    assert claim is not None
    plan = plan_scheduler_execution(claim, run, "project-1", now=NOW)
    intent = store.put_execution_intent(
        workspace_id,
        claim.attempt_id,
        job=plan.job,
        run=plan.run,
        owner=claim.lease_owner,
        lease_token=claim.lease_token,
        now=NOW,
    )
    return store, workspace_id, run, claim, intent


def test_execution_intent_survives_controller_lease_expiry_without_duplicate_reclaim(
    tmp_path: Path,
) -> None:
    store, workspace_id, _run, _claim, intent = _setup(tmp_path)

    assert store.reclaim_expired(now=LATER) == 0
    assert store.get_execution_intent(workspace_id, intent.task_attempt_id) == intent
    assert (
        store.claim_next_task(
            owner="controller-2",
            lease_token=LeaseToken("lease-2"),
            attempt_id=TaskAttemptId("attempt-2"),
            lease_seconds=30,
            now=LATER,
            workspace_id=workspace_id,
        )
        is None
    )


def test_execution_outbox_recovers_after_dispatcher_process_termination(tmp_path: Path) -> None:
    _store, workspace_id, run, claim, intent = _setup(tmp_path)
    database = tmp_path / "ronin.db"
    ready = tmp_path / "dispatcher-ready"
    child_script = """
import asyncio
import sys
import time
from pathlib import Path
from studio_core import WorkspaceId
from studio_execution import DurableExecutionService
from studio_execution.scheduler_dispatch import dispatch_execution_intent
from studio_storage import SqliteJobStore
from studio_storage.scheduler_execution import SchedulerExecutionLinkStore
from studio_storage.scheduler_fencing import TaskAttemptId

database = Path(sys.argv[1])
ready = Path(sys.argv[2])
workspace_id = WorkspaceId(sys.argv[3])
attempt_id = TaskAttemptId(sys.argv[4])

async def dispatch_once():
    scheduler = SchedulerExecutionLinkStore(database, migration_now="2026-09-12T20:02:00.000000Z")
    intent = scheduler.get_execution_intent(workspace_id, attempt_id)
    assert intent is not None
    service = DurableExecutionService(
        SqliteJobStore(database, migration_now="2026-09-12T20:02:00.000000Z")
    )
    try:
        submitted = await dispatch_execution_intent(intent, service)
        assert submitted.id == intent.job.id
        assert submitted.request_digest == intent.job.request_digest
    finally:
        await service.aclose()

asyncio.run(dispatch_once())
ready.write_text("durable submit complete", encoding="utf-8")
while True:
    time.sleep(1)
"""
    # Kill a separate dispatcher after its durable submit, before it can exit
    # normally; this exercises recovery across an actual process boundary.
    child_environment = _qualification_subprocess_environment()
    child_environment["PYTHONPATH"] = os.pathsep.join(
        [
            str(Path(__file__).resolve().parents[1] / "python"),
            *([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else []),
        ]
    )
    process = subprocess.Popen(  # noqa: S603 - explicit Python executable and argument list
        [
            sys.executable,
            "-c",
            child_script,
            str(database),
            str(ready),
            str(workspace_id),
            str(claim.attempt_id),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env=child_environment,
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
                f"dispatcher did not commit its job before exit; stdout={stdout!r}, "
                f"stderr={stderr!r}"
            )
        process.kill()
        process.wait(timeout=5)
    finally:
        if process.poll() is None:
            process.kill()
        try:
            process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=5)

    # Reopen both stores after forced termination. The persisted intent blocks
    # reclaim, and a replay resolves to the existing durable Job.
    restarted_store = SchedulerExecutionLinkStore(database, migration_now=LATER)
    recovered = restarted_store.get_execution_intent(workspace_id, claim.attempt_id)
    assert recovered == intent
    assert restarted_store.list_execution_intents() == (intent,)
    assert restarted_store.list_active_execution_intents() == (intent,)
    assert restarted_store.reclaim_expired(now=LATER) == 0

    async def scenario() -> None:
        restarted_service = DurableExecutionService(SqliteJobStore(database, migration_now=LATER))
        try:
            replayed = await dispatch_execution_intent(recovered, restarted_service)
            assert replayed.id == intent.job.id
            assert replayed.request_digest == intent.job.request_digest
            assert await restarted_service.status(intent.job.id) == replayed
        finally:
            await restarted_service.aclose()

    asyncio.run(scenario())

    terminal = replace(intent.job, state=JobState.SUCCEEDED, updated_at=Instant(LATER))
    assert restarted_store.reconcile_execution(
        workspace_id,
        claim.attempt_id,
        terminal,
        now=LATER,
    )
    task_runs = restarted_store.list_task_runs(workspace_id, run.id)
    assert len(task_runs) == 1
    assert task_runs[0].state == "succeeded"
    stored_run = restarted_store.get_run(workspace_id, run.id)
    assert stored_run is not None
    assert stored_run.state == "succeeded"
    assert restarted_store.list_active_execution_intents() == ()


def test_outbox_dispatch_is_idempotent_against_existing_job_store(tmp_path: Path) -> None:
    _store, _workspace_id, _run, _claim, intent = _setup(tmp_path)

    async def scenario() -> None:
        service = DurableExecutionService(InMemoryJobStore())
        try:
            first = await dispatch_execution_intent(intent, service)
            second = await dispatch_execution_intent(intent, service)
            assert first.id == intent.job.id
            assert second == first
            assert await service.status(intent.job.id) == first
        finally:
            await service.aclose()

    asyncio.run(scenario())


def test_terminal_success_reconciles_task_and_workflow_after_controller_loss(
    tmp_path: Path,
) -> None:
    store, workspace_id, run, claim, intent = _setup(tmp_path)
    terminal = replace(
        intent.job,
        state=JobState.SUCCEEDED,
        updated_at=Instant(LATER),
    )

    assert store.reconcile_execution(workspace_id, claim.attempt_id, terminal, now=LATER)
    task_runs = store.list_task_runs(workspace_id, run.id)
    assert len(task_runs) == 1
    assert task_runs[0].state == "succeeded"
    stored_run = store.get_run(workspace_id, run.id)
    assert stored_run is not None
    assert stored_run.state == "succeeded"

    second_run = store.create_run(
        workspace_id,
        WorkflowRunId("workflow-run-2"),
        run.workflow_id,
        Trigger("manual", "trigger-2"),
        now=LATER,
    )
    second_claim = store.claim_next_task(
        owner="controller-2",
        lease_token=LeaseToken("lease-2"),
        attempt_id=TaskAttemptId("attempt-2"),
        lease_seconds=30,
        now=LATER,
        workspace_id=workspace_id,
    )
    assert second_claim is not None
    second_plan = plan_scheduler_execution(second_claim, second_run, "project-1", now=LATER)
    second_intent = store.put_execution_intent(
        workspace_id,
        second_claim.attempt_id,
        job=second_plan.job,
        run=second_plan.run,
        owner=second_claim.lease_owner,
        lease_token=second_claim.lease_token,
        now=LATER,
    )
    assert store.list_active_execution_intents(limit=1) == (second_intent,)
