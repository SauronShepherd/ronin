from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from studio_connectors import IngestionSyncCancelled
from studio_core import ConnectionDefinition, ConnectionId, Workspace, WorkspaceId
from studio_execution import build_connector_sync_dependencies
from studio_kernel import CancellationSignal
from studio_orchestrator import (
    AttemptId,
    AttemptLimitExceeded,
    AttemptState,
    Instant,
    Job,
    JobId,
    JobState,
    LeaseToken,
    Run,
    RunId,
    RunState,
)
from studio_runners import BrokerExecutorConfig, CommandOutcome
from studio_server import WorkerPollResult
from studio_storage import (
    LocalArtifactStore,
    SqliteConnectionStore,
    SqliteJobStore,
    SqliteWorkspaceStore,
)
from studio_worker import (
    BrokerWorkerRuntime,
    LocalWorkerRuntime,
    LocalWorkerRuntimeConfig,
    WorkerPaths,
    artifact_store_from_environment,
    runtime_catalog_for_image,
)

START = Instant("2026-09-06T18:30:00.000000Z")
AFTER_EXPIRY = Instant("2026-09-06T18:30:31.000000Z")
IMAGE = "sha256:" + "1" * 64


def _job() -> Job:
    return Job(
        id=JobId("job-runtime"),
        project_id="examples/demo",
        idempotency_key="runtime-key",
        request_digest="a" * 64,
        state=JobState.QUEUED,
        created_at=START,
        updated_at=START,
        target="notebooks/etl.ronin.json",
        parameters_json='{"mode":"test"}',
    )


def _run() -> Run:
    return Run(
        id=RunId("run-runtime"),
        job_id=JobId("job-runtime"),
        ordinal=1,
        state=RunState.PENDING,
        not_before=START,
        created_at=START,
        updated_at=START,
    )


def _config(tmp_path: Path, *, poll_seconds: float = 1.0) -> LocalWorkerRuntimeConfig:
    return LocalWorkerRuntimeConfig(
        paths=WorkerPaths(Path.cwd(), tmp_path),
        owner="worker-runtime",
        image=IMAGE,
        heartbeat_interval_seconds=10.0,
        poll_seconds=poll_seconds,
    )


def test_connector_worker_dependencies_are_limited_to_configured_workspace(
    tmp_path: Path,
) -> None:
    config = replace(_config(tmp_path), connector_workspace_id="workspace-a")
    workspaces = SqliteWorkspaceStore(config.database_path, migration_now=START)
    connections = SqliteConnectionStore(config.database_path, migration_now=START)
    workspace_id = WorkspaceId("workspace-a")
    workspaces.create_workspace(Workspace(workspace_id, "Workspace A"), now=START)
    source = ConnectionDefinition(
        ConnectionId("source-db"), "Source database", "postgresql", (("database", "source"),)
    )
    connections.create_connection(workspace_id, source, now=START)

    dependencies = build_connector_sync_dependencies(
        workspace_id="workspace-a",
        postgres_dsn=None,
        database_path=config.database_path,
        artifact_store=LocalArtifactStore(tmp_path / "artifacts"),
        artifact_reference_barrier=None,
        migration_now=START,
    )
    connection_resolver = dependencies.connection
    asset_resolver = dependencies.asset

    resolved = connection_resolver("workspace-a", "source-db")
    assert resolved == source
    handle = asset_resolver(resolved, "public.orders")
    assert handle.connection_id == source.id
    assert handle.namespace == ("public",)
    assert handle.name == "orders"
    assert dependencies.secrets("source-db").resolve
    with pytest.raises(ValueError, match="configured worker scope"):
        connection_resolver("workspace-b", "source-db")


@dataclass
class _Clock:
    value: Instant

    def __call__(self) -> Instant:
        return self.value


@dataclass
class _AdvancingClock:
    """Keep the deterministic test epoch while allowing real lease time to advance."""

    value: Instant
    started: float = field(default_factory=time.monotonic)

    def __call__(self) -> Instant:
        base = datetime.strptime(str(self.value), "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=UTC)
        current = base + timedelta(seconds=time.monotonic() - self.started)
        return Instant(current.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))


@dataclass
class _Runner:
    block_on_call: int | None = None
    exit_code: int = 0
    started: asyncio.Event = field(default_factory=asyncio.Event)
    calls: int = 0
    cancellation_args: list[tuple[str, ...]] = field(default_factory=list)

    async def run(
        self,
        args: tuple[str, ...],
        *,
        input_text: str,
        cancellation: CancellationSignal,
        timeout_seconds: float,
        cancellation_args: tuple[str, ...],
    ) -> CommandOutcome:
        del args, input_text, timeout_seconds
        self.calls += 1
        self.cancellation_args.append(cancellation_args)
        if self.block_on_call == self.calls:
            self.started.set()
            await asyncio.Event().wait()
        assert not cancellation.is_cancelled
        return CommandOutcome(self.exit_code, f"cell-{self.calls}", False, False, 1)


def _seed(config: LocalWorkerRuntimeConfig) -> None:
    store = SqliteJobStore(config.database_path, migration_now=START)
    store.create_job(_job(), _run())


def test_connector_sync_cancellation_is_projected_to_durable_job_and_run(
    tmp_path: Path,
) -> None:
    async def scenario() -> None:
        config = replace(
            _config(tmp_path),
            cancellation_poll_seconds=0.01,
        )
        job = replace(
            _job(),
            target="connector.sync.v1",
            parameters_json=(
                '{"workspace_id":"workspace-a","connector_id":"fixture",'
                '"source_ref":"connection-a::public.orders",'
                '"destination_ref":"artifact/orders","checkpoint_ref":"orders-v1",'
                '"mode":"snapshot"}'
            ),
        )
        store = SqliteJobStore(config.database_path, migration_now=START)
        store.create_job(job, _run())
        source_read_started = threading.Event()

        class _BlockingSync:
            def execute(self, *_args, cancellation_requested=None, **_kwargs):
                source_read_started.set()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    if cancellation_requested is not None and cancellation_requested():
                        raise IngestionSyncCancelled("cancelled by test")
                    time.sleep(0.005)
                raise TimeoutError("worker did not observe the durable cancellation request")

        async with LocalWorkerRuntime(
            replace(
                config,
                connector_sync_service=_BlockingSync(),
                connector_connection=lambda _workspace, _reference: object(),
                connector_asset=lambda _connection, _reference: object(),
                connector_secrets=object(),
                connector_destination=object(),
            ),
            migration_now=START,
            engine_path="docker",
            now=_Clock(START),
        ) as runtime:
            task = asyncio.create_task(
                runtime.run_once(
                    attempt_id=AttemptId("attempt-cancel-connector"),
                    lease_token=LeaseToken("lease-cancel-connector"),
                )
            )
            assert await asyncio.to_thread(source_read_started.wait, 5)
            requested = store.request_cancel(JobId(str(job.id)), now=START)
            assert requested.state is JobState.CANCELLING
            outcome = await asyncio.wait_for(task, timeout=5)

        persisted = SqliteJobStore(config.database_path, migration_now=START)
        current = persisted.get_job(job.id)
        assert current is not None
        assert current.state is JobState.CANCELLED
        assert outcome.execution is not None
        assert outcome.execution.state is AttemptState.CANCELLED
        assert not persisted.read_evidence(RunId("run-runtime"))
        events = persisted.read_events(RunId("run-runtime"), since=0)
        assert tuple(event.kind for event in events) == ("worker.attempt.cancelled",)

    asyncio.run(scenario())


def test_runtime_config_and_catalog_fail_closed(tmp_path: Path) -> None:
    paths = WorkerPaths(Path.cwd(), tmp_path)
    with pytest.raises(ValueError, match="database name"):
        LocalWorkerRuntimeConfig(paths, "worker", IMAGE, database_name="../ronin.sqlite3")
    with pytest.raises(ValueError, match="immutable sha256"):
        LocalWorkerRuntimeConfig(paths, "worker", "python:3.11-slim")
    with pytest.raises(ValueError, match="poll_seconds"):
        LocalWorkerRuntimeConfig(paths, "worker", IMAGE, poll_seconds=0.0)
    with pytest.raises(ValueError, match="postgres_dsn"):
        LocalWorkerRuntimeConfig(paths, "worker", IMAGE, postgres_dsn=" ")

    catalog = runtime_catalog_for_image(IMAGE)
    profile = catalog.profiles[0]
    assert profile.ref.adapter_id == "docker"
    image_capability = profile.capability("execution-image")
    assert image_capability is not None
    assert image_capability.value == IMAGE


def test_generic_worker_does_not_claim_plugin_owned_ml_runs(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = _config(tmp_path)
        ml_job = replace(_job(), target="ml-studio.execute")
        store = SqliteJobStore(config.database_path, migration_now=START)
        store.create_job(ml_job, _run())

        async with LocalWorkerRuntime(
            config,
            migration_now=START,
            engine_path="docker",
            now=_Clock(START),
        ) as runtime:
            outcome = await runtime.run_once(
                attempt_id=AttemptId("attempt-runtime-ml-owned"),
                lease_token=LeaseToken("lease-runtime-ml-owned"),
            )

        assert outcome.attempt_id is None
        assert outcome.execution is None
        persisted = SqliteJobStore(config.database_path, migration_now=START)
        current = persisted.get_job(ml_job.id)
        assert current is not None
        assert current.state is JobState.QUEUED
        assert persisted.get_run_id_for_job(ml_job.id) == RunId("run-runtime")

    asyncio.run(scenario())


def test_run_once_executes_claim_through_sqlite_and_container_boundary(
    tmp_path: Path, caplog
) -> None:
    async def scenario() -> None:
        config = _config(tmp_path)
        _seed(config)
        runner = _Runner()

        with caplog.at_level("INFO", logger="studio_worker.runtime"):
            async with LocalWorkerRuntime(
                config,
                migration_now=START,
                command_runner=runner,
                engine_path="docker",
                now=_Clock(START),
            ) as runtime:
                outcome = await runtime.run_once(
                    attempt_id=AttemptId("attempt-runtime-1"),
                    lease_token=LeaseToken("lease-runtime-1"),
                )

        assert outcome.attempt_id == AttemptId("attempt-runtime-1")
        assert outcome.execution is not None
        assert outcome.execution.state.value == "succeeded"
        assert len(outcome.execution.executed_cell_ids) == 5
        assert outcome.execution.reused_cell_ids == ()
        assert "worker attempt completed" in caplog.text
        assert "state=succeeded" in caplog.text
        assert runner.calls == 5
        assert all(args[:3] == ("docker", "rm", "-f") for args in runner.cancellation_args)

        store = SqliteJobStore(config.database_path, migration_now=START)
        job = store.get_job(JobId("job-runtime"))
        assert job is not None
        assert job.state is JobState.SUCCEEDED
        assert len(store.read_cell_results(RunId("run-runtime"))) == 5
        events = store.read_events(RunId("run-runtime"), since=0)
        source_revision_events = [
            event for event in events if event.kind == "worker.source_revision.captured"
        ]
        assert len(source_revision_events) == 1
        revision = json.loads(source_revision_events[0].message)
        assert len(revision["commit"]) in {40, 64}
        assert revision["dirty_patch_sha256"] is None or len(revision["dirty_patch_sha256"]) == 64
        assert revision["declared_source"] == {
            "uri": "https://github.com/SauronShepherd/ronin",
            "default_ref": "main",
            "subdirectory": "examples/demo",
            "sync_policy": "manual",
        }

    asyncio.run(scenario())


def test_execution_failure_is_logged_as_error_and_persisted(tmp_path: Path, caplog) -> None:
    async def scenario() -> None:
        config = _config(tmp_path)
        _seed(config)
        runner = _Runner(exit_code=17)

        with caplog.at_level("ERROR", logger="studio_worker.runtime"):
            async with LocalWorkerRuntime(
                config,
                migration_now=START,
                command_runner=runner,
                engine_path="docker",
                now=_Clock(START),
            ) as runtime:
                outcome = await runtime.run_once(
                    attempt_id=AttemptId("attempt-runtime-error"),
                    lease_token=LeaseToken("lease-runtime-error"),
                )

        assert outcome.execution is not None
        assert outcome.execution.state.value == "failed"
        assert "worker attempt completed" in caplog.text
        assert "state=failed" in caplog.text
        assert "failure_code=" in caplog.text

        persisted = SqliteJobStore(config.database_path, migration_now=START)
        job = persisted.get_job(JobId("job-runtime"))
        assert job is not None
        assert job.state is JobState.FAILED
        assert persisted.read_events(RunId("run-runtime"), since=0)

    asyncio.run(scenario())


def test_preparation_failure_is_logged_and_does_not_escape_worker(tmp_path: Path, caplog) -> None:
    async def scenario() -> None:
        config = _config(tmp_path)
        store = SqliteJobStore(config.database_path, migration_now=START)
        store.create_job(
            replace(_job(), target="notebooks/missing.ronin.json"),
            _run(),
        )

        with caplog.at_level("WARNING", logger="studio_worker.runtime"):
            async with LocalWorkerRuntime(
                config,
                migration_now=START,
                now=_Clock(START),
            ) as runtime:
                outcome = await runtime.run_once(
                    attempt_id=AttemptId("attempt-invalid-target"),
                    lease_token=LeaseToken("lease-invalid-target"),
                )

        assert outcome.execution is not None
        assert outcome.execution.state.value == "failed"
        assert outcome.execution.failure_code == "worker.preparation.error"
        assert "marking attempt failed and continuing" in caplog.text
        assert "reason=cannot read notebook target" in caplog.text

        persisted = SqliteJobStore(config.database_path, migration_now=START)
        job = persisted.get_job(JobId("job-runtime"))
        assert job is not None
        assert job.state is JobState.FAILED
        events = persisted.read_events(RunId("run-runtime"), since=0)
        assert [(event.kind, event.message) for event in events] == [
            ("worker.preparation.failed", "worker.preparation.error")
        ]

    asyncio.run(scenario())


def test_restart_reclaims_same_run_and_reuses_persisted_cells(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = _config(tmp_path)
        _seed(config)
        first_runner = _Runner(block_on_call=4)

        runtime1 = LocalWorkerRuntime(
            config,
            migration_now=START,
            command_runner=first_runner,
            engine_path="docker",
            now=_Clock(START),
        )
        first_task = asyncio.create_task(
            runtime1.run_once(
                attempt_id=AttemptId("attempt-runtime-1"),
                lease_token=LeaseToken("lease-runtime-1"),
            )
        )
        await asyncio.wait_for(first_runner.started.wait(), timeout=10.0)

        store = SqliteJobStore(config.database_path, migration_now=START)
        persisted_before_crash = store.read_cell_results(RunId("run-runtime"))
        assert len(persisted_before_crash) == 3

        first_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first_task
        await runtime1.aclose()

        second_runner = _Runner()
        async with LocalWorkerRuntime(
            config,
            migration_now=AFTER_EXPIRY,
            command_runner=second_runner,
            engine_path="docker",
            now=_Clock(AFTER_EXPIRY),
        ) as runtime2:
            outcome = await runtime2.run_once(
                attempt_id=AttemptId("attempt-runtime-2"),
                lease_token=LeaseToken("lease-runtime-2"),
            )

        assert outcome.reclaimed_run_ids == (RunId("run-runtime"),)
        assert outcome.attempt_id == AttemptId("attempt-runtime-2")
        assert outcome.execution is not None
        assert len(outcome.execution.reused_cell_ids) == 3
        assert len(outcome.execution.executed_cell_ids) == 2
        assert second_runner.calls == 2

        final_store = SqliteJobStore(config.database_path, migration_now=AFTER_EXPIRY)
        final_job = final_store.get_job(JobId("job-runtime"))
        assert final_job is not None
        assert final_job.state is JobState.SUCCEEDED
        assert len(final_store.read_cell_results(RunId("run-runtime"))) == 5

    asyncio.run(scenario())


def test_restart_reclaims_queryflux_job_and_executes_once(tmp_path: Path) -> None:
    class QueryFluxRunner:
        def __init__(self) -> None:
            self.calls = 0

        def __call__(self, payload, *, cancellation_requested, run_id):
            self.calls += 1
            assert payload["workspace_id"] == "workspace-1"
            assert cancellation_requested is not None
            assert run_id == "run-queryflux"
            return {"state": "succeeded", "row_count": 1, "evidence": {"digest": "d" * 64}}

    async def scenario() -> None:
        config = _config(tmp_path)
        store = SqliteJobStore(config.database_path, migration_now=START)
        payload = json.dumps(
            {
                "workspace_id": "workspace-1",
                "project_id": "project-1",
                "run_id": "run-queryflux",
                "attempt_id": "attempt-1",
                "sql": "SELECT 1",
                "engine": "trino",
            },
            separators=(",", ":"),
        )
        store.create_job(
            Job(
                id=JobId("job-queryflux"),
                project_id="project-1",
                idempotency_key="queryflux-restart-key",
                request_digest="b" * 64,
                state=JobState.QUEUED,
                created_at=START,
                updated_at=START,
                target="data-engineering.queryflux-execution.v1",
                parameters_json=payload,
            ),
            Run(
                id=RunId("run-queryflux"),
                job_id=JobId("job-queryflux"),
                ordinal=1,
                state=RunState.PENDING,
                not_before=START,
                created_at=START,
                updated_at=START,
            ),
        )
        stale = store.claim_next_run(
            owner="crashed-queryflux-worker",
            lease_token=LeaseToken("crashed-queryflux-lease"),
            attempt_id=AttemptId("attempt-crashed"),
            lease_seconds=30,
            now=START,
        )
        assert stale is not None
        runner = QueryFluxRunner()
        replacement_config = replace(config, queryflux_runner=runner)
        async with LocalWorkerRuntime(
            replacement_config,
            migration_now=AFTER_EXPIRY,
            engine_path="docker",
            now=_Clock(AFTER_EXPIRY),
        ) as runtime:
            outcome = await runtime.run_once(
                attempt_id=AttemptId("attempt-replacement"),
                lease_token=LeaseToken("replacement-queryflux-lease"),
            )
        assert outcome.reclaimed_run_ids == (RunId("run-queryflux"),)
        assert outcome.execution is not None
        assert outcome.execution.state.value == "succeeded"
        assert runner.calls == 1
        final_job = store.get_job(JobId("job-queryflux"))
        assert final_job is not None
        assert final_job.state is JobState.SUCCEEDED

    asyncio.run(scenario())


def test_queryflux_scheduler_heartbeat_covers_slow_provider_execution(tmp_path: Path) -> None:
    class SlowQueryFluxRunner:
        def __call__(self, payload, *, cancellation_requested, run_id):
            del payload, cancellation_requested, run_id
            time.sleep(2.5)
            return {"state": "succeeded", "row_count": 1, "evidence": {"digest": "d" * 64}}

    async def scenario() -> None:
        config = replace(
            _config(tmp_path),
            queryflux_runner=SlowQueryFluxRunner(),
            lease_seconds=2,
            heartbeat_interval_seconds=0.1,
        )
        store = SqliteJobStore(config.database_path, migration_now=START)
        payload = json.dumps(
            {
                "workspace_id": "workspace-slow",
                "project_id": "project-slow",
                "run_id": "run-slow",
                "attempt_id": "attempt-slow",
                "sql": "SELECT 1",
                "engine": "trino",
            },
            separators=(",", ":"),
        )
        store.create_job(
            Job(
                id=JobId("job-queryflux-slow"),
                project_id="project-slow",
                idempotency_key="queryflux-slow-key",
                request_digest="e" * 64,
                state=JobState.QUEUED,
                created_at=START,
                updated_at=START,
                target="data-engineering.queryflux-execution.v1",
                parameters_json=payload,
            ),
            Run(
                id=RunId("run-slow"),
                job_id=JobId("job-queryflux-slow"),
                ordinal=1,
                state=RunState.PENDING,
                not_before=START,
                created_at=START,
                updated_at=START,
            ),
        )

        async with LocalWorkerRuntime(
            config,
            migration_now=START,
            engine_path="docker",
            now=_AdvancingClock(START),
        ) as runtime:
            outcome = await runtime.run_once(
                attempt_id=AttemptId("attempt-queryflux-slow"),
                lease_token=LeaseToken("lease-queryflux-slow"),
            )

        assert outcome.execution is not None
        assert outcome.execution.state is AttemptState.SUCCEEDED
        final_job = store.get_job(JobId("job-queryflux-slow"))
        assert final_job is not None
        assert final_job.state is JobState.SUCCEEDED

    asyncio.run(scenario())


def test_pipeline_scheduler_failure_persists_terminal_evidence(tmp_path: Path) -> None:
    class PipelineRunner:
        def run(self, **_kwargs) -> dict[str, object]:
            return {
                "status": "failed",
                "error_code": "pipeline.invalid",
                "message": "password=super-secret-value",
            }

    async def scenario() -> None:
        config = replace(
            _config(tmp_path),
            pipeline_runner=PipelineRunner(),
        )
        job = replace(
            _job(),
            target="data-engineering.pipeline-run.v1",
            parameters_json=json.dumps(
                {
                    "revision_key": "orders-v1",
                    "ir_digest": "c" * 64,
                    "runtime": "local",
                    "parameters": {"limit": 10},
                }
            ),
        )
        store = SqliteJobStore(config.database_path, migration_now=START)
        store.create_job(job, _run())

        async with LocalWorkerRuntime(
            config,
            migration_now=START,
            engine_path="docker",
            now=_Clock(START),
        ) as runtime:
            outcome = await runtime.run_once(
                attempt_id=AttemptId("attempt-pipeline-failed"),
                lease_token=LeaseToken("lease-pipeline-failed"),
            )

        persisted = SqliteJobStore(config.database_path, migration_now=START)
        current = persisted.get_job(job.id)
        assert current is not None
        assert current.state is JobState.FAILED
        assert outcome.execution is not None
        assert outcome.execution.state is AttemptState.FAILED
        assert outcome.execution.failure_code == "pipeline.invalid"
        evidence = persisted.read_evidence(RunId("run-runtime"))
        assert len(evidence) == 1
        assert evidence[0].role == "scheduler-result"
        assert evidence[0].run_id == RunId("run-runtime")
        payload = json.loads(
            LocalArtifactStore(config.artifact_root).get_bytes_by_storage_ref(
                evidence[0].storage_ref,
                digest=evidence[0].digest,
            )
        )
        assert payload["state"] == "failed"
        assert payload["failure_code"] == "pipeline.invalid"
        assert "super-secret-value" not in json.dumps(payload)

    asyncio.run(scenario())


def test_pipeline_scheduler_cancellation_persists_cancelled_evidence(tmp_path: Path) -> None:
    started = threading.Event()

    class PipelineRunner:
        def run(self, *, cancellation_requested, **_kwargs) -> dict[str, object]:
            started.set()
            deadline = time.monotonic() + 5
            while not cancellation_requested():
                if time.monotonic() >= deadline:
                    raise TimeoutError("worker did not observe cancellation")
                time.sleep(0.005)
            return {"status": "cancelled", "reason": "safe point"}

    async def scenario() -> None:
        config = replace(
            _config(tmp_path),
            cancellation_poll_seconds=0.01,
            pipeline_runner=PipelineRunner(),
        )
        job = replace(
            _job(),
            target="data-engineering.pipeline-run.v1",
            parameters_json=json.dumps(
                {
                    "revision_key": "orders-v1",
                    "ir_digest": "c" * 64,
                    "runtime": "local",
                    "parameters": {},
                }
            ),
        )
        store = SqliteJobStore(config.database_path, migration_now=START)
        store.create_job(job, _run())

        async with LocalWorkerRuntime(
            config,
            migration_now=START,
            engine_path="docker",
            now=_Clock(START),
        ) as runtime:
            task = asyncio.create_task(
                runtime.run_once(
                    attempt_id=AttemptId("attempt-pipeline-cancelled"),
                    lease_token=LeaseToken("lease-pipeline-cancelled"),
                )
            )
            # The full regression can temporarily saturate the host's thread
            # scheduler; keep the assertion bounded without mistaking that
            # load for a cancellation implementation failure.
            assert await asyncio.to_thread(started.wait, 30)
            requested = store.request_cancel(job.id, now=START)
            assert requested.state is JobState.CANCELLING
            outcome = await asyncio.wait_for(task, timeout=30)

        persisted = SqliteJobStore(config.database_path, migration_now=START)
        current = persisted.get_job(job.id)
        assert current is not None
        assert current.state is JobState.CANCELLED
        assert outcome.execution is not None
        assert outcome.execution.state is AttemptState.CANCELLED
        evidence = persisted.read_evidence(RunId("run-runtime"))
        assert len(evidence) == 1
        payload = json.loads(
            LocalArtifactStore(config.artifact_root).get_bytes_by_storage_ref(
                evidence[0].storage_ref,
                digest=evidence[0].digest,
            )
        )
        assert payload["state"] == "cancelled"

    asyncio.run(scenario())


def test_run_forever_idle_shutdown_interrupts_poll_wait(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = _config(tmp_path, poll_seconds=30.0)
        shutdown = asyncio.Event()
        async with LocalWorkerRuntime(
            config,
            migration_now=START,
            engine_path="docker",
            now=_Clock(START),
        ) as runtime:
            task = asyncio.create_task(runtime.run_forever(shutdown))
            await asyncio.sleep(0)
            shutdown.set()
            await asyncio.wait_for(task, timeout=0.1)

    asyncio.run(scenario())


def test_run_forever_shutdown_abandons_active_claim_immediately(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = _config(tmp_path, poll_seconds=30.0)
        _seed(config)
        runner = _Runner(block_on_call=1)
        shutdown = asyncio.Event()

        async with LocalWorkerRuntime(
            config,
            migration_now=START,
            command_runner=runner,
            engine_path="docker",
            now=_Clock(START),
        ) as runtime:
            task = asyncio.create_task(runtime.run_forever(shutdown))
            await asyncio.wait_for(runner.started.wait(), timeout=10.0)
            shutdown.set()
            await asyncio.wait_for(task, timeout=2.0)

        store = SqliteJobStore(config.database_path, migration_now=START)
        replacement = store.claim_next_run(
            owner="replacement-worker",
            lease_token=LeaseToken("replacement-lease"),
            attempt_id=AttemptId("replacement-attempt"),
            lease_seconds=30,
            now=START,
        )
        assert replacement is not None
        assert replacement.run.id == RunId("run-runtime")
        assert replacement.attempt_ordinal == 2

    asyncio.run(scenario())


def test_attempt_limit_does_not_stop_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def scenario() -> None:
        config = _config(tmp_path, poll_seconds=0.001)
        shutdown = asyncio.Event()
        calls = 0

        async with LocalWorkerRuntime(
            config,
            migration_now=START,
            engine_path="docker",
            now=_Clock(START),
        ) as runtime:

            async def fake_poll(
                *, attempt_id: AttemptId, lease_token: LeaseToken
            ) -> WorkerPollResult:
                nonlocal calls
                del attempt_id, lease_token
                calls += 1
                if calls == 1:
                    raise AttemptLimitExceeded("attempt limit exceeded")
                shutdown.set()
                return WorkerPollResult((), None)

            monkeypatch.setattr(runtime, "_poll", fake_poll)
            await asyncio.wait_for(runtime.run_forever(shutdown), timeout=0.2)

        assert calls == 2

    asyncio.run(scenario())


def test_runtime_retains_injected_artifact_store(tmp_path: Path) -> None:
    config = _config(tmp_path)
    injected = LocalArtifactStore(tmp_path / "injected-artifacts")

    async def scenario() -> None:
        async with LocalWorkerRuntime(
            config,
            migration_now=START,
            artifact_store=injected,
            engine_path="docker",
        ) as runtime:
            assert runtime._artifact_store is injected

    asyncio.run(scenario())


def test_artifact_backend_selection_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    config = _config(tmp_path)
    assert isinstance(artifact_store_from_environment(config), LocalArtifactStore)
    monkeypatch.setenv("RONIN_ARTIFACT_BACKEND", "s3")
    with pytest.raises(ValueError, match="RONIN_S3_BUCKET is required"):
        artifact_store_from_environment(config)
    monkeypatch.setenv("RONIN_ARTIFACT_BACKEND", "unsupported")
    with pytest.raises(ValueError, match="must be local or s3"):
        artifact_store_from_environment(config)


def test_broker_worker_reuses_configured_artifact_store(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    selected = object()
    monkeypatch.setattr(
        "studio_worker.runtime.artifact_store_from_environment",
        lambda _config: selected,
    )
    monkeypatch.setattr(
        "studio_worker.broker_runtime.BrokerContainerKernelExecutor",
        lambda *_args: object(),
    )
    captured: dict[str, object] = {}

    class FakeDurableWorkerExecution:
        def __init__(self, _service, artifact_store, *_args, **_kwargs) -> None:
            captured["artifact_store"] = artifact_store

        async def run(self, *_args, **_kwargs) -> object:
            return object()

    monkeypatch.setattr(
        "studio_worker.broker_runtime.DurableWorkerExecution",
        FakeDurableWorkerExecution,
    )

    config = _config(tmp_path)
    broker = BrokerExecutorConfig(
        "http://runner-broker:8090",
        "broker-token",
        config.image,
        allow_insecure_http=True,
    )

    async def scenario() -> None:
        async with BrokerWorkerRuntime(config, broker, migration_now=START) as runtime:
            monkeypatch.setattr(runtime, "_prepare", lambda *_args: (object(), ()))
            claim = SimpleNamespace(
                attempt_id=AttemptId("attempt-broker"),
                run=SimpleNamespace(id=RunId("run-broker")),
                job=object(),
            )
            await runtime._execute_claim(claim)

    asyncio.run(scenario())
    assert captured["artifact_store"] is selected
