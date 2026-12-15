"""Local SQLite + Docker worker runtime composition for the v0.1 execution path."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import cast

from studio_core import RuntimeCapability, RuntimeCatalog, RuntimeProfile
from studio_core.canonical_json import decode as decode_canonical_json
from studio_execution import (
    QUALITY_GATE_TARGETS,
    DurableExecutionService,
    SchedulerWorkloadCancelled,
    UnsupportedSchedulerWorkload,
    WorkerPollResult,
    build_connector_sync_dependencies,
    execute_scheduler_job,
)
from studio_kernel import (
    ExecutionAttemptId,
    NotebookExecutionRequest,
    SessionPolicy,
)
from studio_orchestrator import (
    AttemptId,
    AttemptLimitExceeded,
    AttemptState,
    CellExecutionIdentity,
    ClaimedRun,
    Instant,
    Job,
    JobState,
    LeaseToken,
    RunId,
    StoredExecutionEvent,
)
from studio_runners import (
    AsyncioCommandRunner,
    CancellableCommandRunner,
    ContainerExecutionLimits,
    ContainerExecutorConfig,
    DockerContainerKernelExecutor,
    LocalExecutionEvidenceStore,
)
from studio_sql import SqlEngine
from studio_storage import (
    ArtifactStore,
    LocalArtifactStore,
    PostgresArtifactReferenceBarrier,
    PostgresJobReadPort,
    S3ArtifactStore,
    SqliteJobStore,
)

from .execution import (
    DurableWorkerExecution,
    WorkerExecutionError,
    WorkerExecutionOutcome,
    utc_now,
)
from .preparation import (
    LOCAL_DOCKER_PROFILE,
    WorkerPaths,
    WorkerPreparationError,
    build_request,
    execution_identities,
    load_project,
    resolve_runtime_snapshot,
)


async def _cleanup_orphaned_run_containers(run_id: RunId, engine: str) -> None:
    """Best-effort cleanup scoped only to containers tagged with one durable run."""

    label = f"io.ronin.run-id={run_id}"
    listed = None
    removed = None
    try:
        listed = await asyncio.create_subprocess_exec(
            engine,
            "ps",
            "--all",
            "--quiet",
            "--filter",
            f"label={label}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(listed.communicate(), timeout=5.0)
        container_ids = tuple(
            line.strip() for line in stdout.decode("ascii", "ignore").splitlines() if line.strip()
        )
        if not container_ids:
            return
        removed = await asyncio.create_subprocess_exec(
            engine,
            "rm",
            "--force",
            *container_ids,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(removed.wait(), timeout=5.0)
        if removed.returncode != 0:
            _LOGGER.warning(
                "orphaned Docker cleanup returned %s for run %s", removed.returncode, run_id
            )
    except Exception:
        _LOGGER.warning("orphaned Docker cleanup failed for run %s", run_id, exc_info=True)
    finally:
        for process in (removed, listed):
            if process is None or process.returncode is not None:
                continue
            with suppress(BaseException):
                process.kill()
            with suppress(BaseException):
                await process.wait()


_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LocalWorkerRuntimeConfig:
    """Process-local configuration for one durable database/Docker worker."""

    paths: WorkerPaths
    owner: str
    image: str
    engine: str = "docker"
    limits: ContainerExecutionLimits = field(default_factory=ContainerExecutionLimits)
    database_name: str = "ronin.sqlite3"
    postgres_dsn: str | None = None
    lease_seconds: int = 30
    heartbeat_interval_seconds: float = 10.0
    poll_seconds: float = 1.0
    cancellation_poll_seconds: float = 0.25
    store_max_workers: int = 4
    store_max_in_flight: int = 8
    artifact_max_workers: int = 2
    artifact_max_in_flight: int = 4
    record_execution: Callable[[str, float, str], None] | None = None
    scheduler_sql_engine: SqlEngine | None = None
    scheduler_graph_adapter: object | None = None
    scheduler_quality_adapter: object | None = None
    connector_sync_service: object | None = None
    connector_connection: object | None = None
    connector_asset: object | None = None
    connector_secrets: object | None = None
    connector_destination: object | None = None
    connector_workspace_id: str | None = None
    notification_sink: object | None = None
    notification_artifacts: ArtifactStore | None = None
    ml_runner: object | None = None
    ml_lab: object | None = None
    ml_pipeline: object | None = None
    ml_rows: object | None = None
    semantic_refresh_runner: object | None = None
    pipeline_runner: object | None = None
    queryflux_runner: object | None = None
    excluded_targets: tuple[str, ...] = ("ml-studio.execute",)

    def __post_init__(self) -> None:
        if not self.owner or self.owner != self.owner.strip():
            raise ValueError("worker owner must be non-empty and trimmed")
        if not self.database_name or Path(self.database_name).name != self.database_name:
            raise ValueError("worker database name must be one local filename")
        if self.postgres_dsn is not None and (
            not self.postgres_dsn or self.postgres_dsn != self.postgres_dsn.strip()
        ):
            raise ValueError("postgres_dsn must be non-empty and trimmed")
        if self.connector_workspace_id is not None and (
            not self.connector_workspace_id
            or self.connector_workspace_id != self.connector_workspace_id.strip()
        ):
            raise ValueError("connector_workspace_id must be non-empty and trimmed")
        if (
            len(self.excluded_targets) > 32
            or len(set(self.excluded_targets)) != len(self.excluded_targets)
            or any(
                not isinstance(target, str)
                or not target
                or target != target.strip()
                or len(target) > 256
                for target in self.excluded_targets
            )
        ):
            raise ValueError("excluded_targets must contain unique trimmed target names")
        if self.lease_seconds < 2:
            raise ValueError("lease_seconds must be at least 2")
        if not 0 < self.heartbeat_interval_seconds < self.lease_seconds:
            raise ValueError("heartbeat interval must be positive and shorter than the lease")
        if self.poll_seconds <= 0:
            raise ValueError("poll_seconds must be positive")
        if not 0 < self.cancellation_poll_seconds <= 60:
            raise ValueError("cancellation_poll_seconds must be greater than 0 and at most 60")
        if self.store_max_workers < 1 or self.store_max_in_flight < self.store_max_workers:
            raise ValueError("invalid bounded JobStore executor limits")
        if self.artifact_max_workers < 1 or self.artifact_max_in_flight < self.artifact_max_workers:
            raise ValueError("invalid bounded artifact executor limits")
        ContainerExecutorConfig(image=self.image, limits=self.limits, engine=self.engine)

    @property
    def database_path(self) -> Path:
        return self.paths.data_dir / self.database_name

    @property
    def artifact_root(self) -> Path:
        return self.paths.data_dir / "artifacts"

    @property
    def execution_evidence_root(self) -> Path:
        return self.paths.data_dir / "execution-evidence"


@dataclass(frozen=True, slots=True)
class LocalWorkerPollOutcome:
    """Result of one reclaim/claim/execute iteration."""

    reclaimed_run_ids: tuple[RunId, ...]
    attempt_id: AttemptId | None
    execution: WorkerExecutionOutcome | None


def runtime_catalog_for_image(image: str) -> RuntimeCatalog:
    """Bind the logical local Docker profile to the exact immutable execution image."""

    profile = RuntimeProfile(
        LOCAL_DOCKER_PROFILE.ref,
        LOCAL_DOCKER_PROFILE.capabilities + (RuntimeCapability("execution-image", image),),
    )
    return RuntimeCatalog((profile,))


def artifact_store_from_environment(config: LocalWorkerRuntimeConfig) -> ArtifactStore:
    """Build the configured artifact backend without silently degrading storage."""

    backend = os.environ.get("RONIN_ARTIFACT_BACKEND", "local").strip().casefold()
    if backend == "local":
        return LocalArtifactStore(config.artifact_root)
    if backend != "s3":
        raise ValueError("RONIN_ARTIFACT_BACKEND must be local or s3")
    bucket = os.environ.get("RONIN_S3_BUCKET", "").strip()
    if not bucket:
        raise ValueError("RONIN_S3_BUCKET is required when RONIN_ARTIFACT_BACKEND=s3")
    prefix = os.environ.get("RONIN_S3_PREFIX", "ronin/artifacts")
    return S3ArtifactStore(
        bucket,
        prefix=prefix,
        endpoint_url=os.environ.get("RONIN_S3_ENDPOINT_URL"),
        region_name=os.environ.get("RONIN_S3_REGION"),
    )


class LocalWorkerRuntime:
    """Own one bounded durable worker process composition.

    Filesystem/Git preparation is serialized on a dedicated executor because it performs
    blocking local I/O and revision capture. Durable store and artifact calls retain their
    own bounded async facades. Docker remains behind ``KernelCellExecutor``.
    """

    def __init__(
        self,
        config: LocalWorkerRuntimeConfig,
        *,
        migration_now: Instant,
        policy: SessionPolicy | None = None,
        command_runner: CancellableCommandRunner | None = None,
        engine_path: str | None = None,
        artifact_store: ArtifactStore | None = None,
        now: Callable[[], Instant] = utc_now,
    ) -> None:
        self.config = config
        self._now = now
        config.paths.data_dir.mkdir(parents=True, exist_ok=True)
        self._policy = policy or SessionPolicy()
        self._runner = command_runner or AsyncioCommandRunner()
        self._engine_path = engine_path
        self._artifact_store = artifact_store or artifact_store_from_environment(config)
        self._artifact_reference_barrier = (
            PostgresArtifactReferenceBarrier(config.postgres_dsn)
            if config.postgres_dsn is not None
            else None
        )
        self._connector_sync_service = config.connector_sync_service
        self._connector_connection = config.connector_connection
        self._connector_asset = config.connector_asset
        self._connector_secrets = config.connector_secrets
        self._connector_destination = config.connector_destination
        if self._connector_sync_service is None and config.connector_workspace_id is not None:
            connector_dependencies = build_connector_sync_dependencies(
                workspace_id=config.connector_workspace_id,
                postgres_dsn=config.postgres_dsn,
                database_path=config.database_path,
                artifact_store=self._artifact_store,
                artifact_reference_barrier=self._artifact_reference_barrier,
                migration_now=migration_now,
            )
            self._connector_sync_service = connector_dependencies.service
            self._connector_connection = connector_dependencies.connection
            self._connector_asset = connector_dependencies.asset
            self._connector_secrets = connector_dependencies.secrets
            self._connector_destination = connector_dependencies.destination
        store = (
            PostgresJobReadPort(config.postgres_dsn, application_name="ronin-worker")
            if config.postgres_dsn is not None
            else SqliteJobStore(config.database_path, migration_now=migration_now)
        )
        self._service = DurableExecutionService(
            store,
            max_workers=config.store_max_workers,
            max_in_flight=config.store_max_in_flight,
        )
        self._preparation_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix="ronin-worker-prepare",
        )
        self._closed = False

    async def __aenter__(self) -> LocalWorkerRuntime:
        return self

    async def __aexit__(
        self,
        _exc_type: object,
        _exc: object,
        _traceback: object,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self._service.aclose()
        self._preparation_executor.shutdown(wait=True, cancel_futures=True)

    def _prepare(
        self,
        claim_attempt: AttemptId,
        run_id: RunId,
        job: Job,
    ) -> tuple[NotebookExecutionRequest, tuple[CellExecutionIdentity, ...]]:
        loaded = load_project(self.config.paths, job)
        runtime = resolve_runtime_snapshot(
            loaded.manifest,
            runtime_catalog_for_image(self.config.image),
        )
        request = build_request(loaded, runtime, claim_attempt)
        identities = execution_identities(
            request,
            run_id=run_id,
            loaded=loaded,
            job=job,
        )
        return request, identities

    async def _fail_preparation(
        self, claim: ClaimedRun, error: Exception
    ) -> WorkerExecutionOutcome:
        """Persist a preparation failure without taking down the durable worker."""

        now = self._now()
        failure_code = "worker.preparation.error"
        await self._service.worker_append_events(
            claim.attempt_id,
            (
                StoredExecutionEvent(
                    attempt_id=claim.attempt_id,
                    sequence=0,
                    kind="worker.preparation.failed",
                    message=failure_code,
                    occurred_at=now,
                ),
            ),
            owner=self.config.owner,
            lease_token=claim.lease_token,
            now=now,
        )
        await self._service.worker_complete_attempt(
            claim.attempt_id,
            state=AttemptState.FAILED,
            failure_code=failure_code,
            owner=self.config.owner,
            lease_token=claim.lease_token,
            now=now,
        )
        if isinstance(error, WorkerPreparationError):
            _LOGGER.warning(
                "job preparation failed; marking attempt failed and continuing "
                "(job_id=%s, run_id=%s, attempt_id=%s, failure_code=%s, reason=%s)",
                claim.job.id,
                claim.run.id,
                claim.attempt_id,
                failure_code,
                str(error),
            )
        else:
            _LOGGER.exception(
                "unexpected job preparation error; marking attempt failed and continuing "
                "(job_id=%s, run_id=%s, attempt_id=%s, failure_code=%s)",
                claim.job.id,
                claim.run.id,
                claim.attempt_id,
                failure_code,
            )
        return WorkerExecutionOutcome(AttemptState.FAILED, (), (), failure_code)

    def _build_worker(self, claim: ClaimedRun) -> DurableWorkerExecution:
        """Build the durable worker boundary shared by scheduler and notebook runs."""

        executor = DockerContainerKernelExecutor(
            ContainerExecutorConfig(
                image=self.config.image,
                limits=self.config.limits,
                engine=self.config.engine,
            ),
            ExecutionAttemptId(str(claim.attempt_id)),
            LocalExecutionEvidenceStore(self.config.execution_evidence_root),
            run_id=str(claim.run.id),
            runner=self._runner,
            engine_path=self._engine_path,
        )
        return DurableWorkerExecution(
            self._service,
            self._artifact_store,
            executor,
            self._policy,
            self.config.owner,
            lease_seconds=self.config.lease_seconds,
            heartbeat_interval_seconds=self.config.heartbeat_interval_seconds,
            now=self._now,
            artifact_max_workers=self.config.artifact_max_workers,
            artifact_max_in_flight=self.config.artifact_max_in_flight,
            artifact_reference_barrier=self._artifact_reference_barrier,
        )

    @staticmethod
    def _log_execution_outcome(
        claim: ClaimedRun,
        outcome: WorkerExecutionOutcome,
        duration_seconds: float,
    ) -> None:
        """Emit one operational log record for each durably completed attempt."""

        if outcome.failure_code == "worker.preparation.error":
            # Preparation already emitted a warning with the same durable failure code.
            return
        message = (
            "worker attempt completed (job_id=%s, run_id=%s, attempt_id=%s, "
            "state=%s, duration_ms=%d, failure_code=%s)"
        )
        arguments = (
            claim.job.id,
            claim.run.id,
            claim.attempt_id,
            outcome.state.value,
            max(0, round(duration_seconds * 1000)),
            outcome.failure_code or "none",
        )
        if outcome.state is AttemptState.FAILED:
            _LOGGER.error(message, *arguments)
        elif outcome.state is AttemptState.CANCELLED:
            _LOGGER.warning(message, *arguments)
        else:
            _LOGGER.info(message, *arguments)

    async def _poll(
        self,
        *,
        attempt_id: AttemptId,
        lease_token: LeaseToken,
    ) -> WorkerPollResult:
        return await self._service.worker_poll(
            owner=self.config.owner,
            lease_token=lease_token,
            attempt_id=attempt_id,
            lease_seconds=self.config.lease_seconds,
            now=self._now(),
            excluded_targets=self.config.excluded_targets,
        )

    async def _execute_claim(self, claim: ClaimedRun) -> WorkerExecutionOutcome:
        loop = asyncio.get_running_loop()
        worker = self._build_worker(claim)
        async with worker.lease_heartbeat(claim) as cleanup_lease_lost:
            await _cleanup_orphaned_run_containers(
                claim.run.id,
                self._engine_path or self.config.engine,
            )
        if cleanup_lease_lost.is_set():
            raise WorkerExecutionError("attempt lease lost during orphaned-container cleanup")
        if claim.job.target in {
            "sql.query",
            "graph.query",
            "quality.gate",
            "quality.gate.v1",
            "connector.sync",
            "connector.sync.v1",
            "notification.send",
            "ml.run",
            "semantic.refresh",
            "data-engineering.pipeline-run.v1",
            "data-engineering.queryflux-execution.v1",
        }:
            if claim.job.target == "sql.query" and self.config.scheduler_sql_engine is None:
                raise UnsupportedSchedulerWorkload(
                    "sql.query scheduler execution requires scheduler_sql_engine"
                )
            if claim.job.target == "graph.query" and self.config.scheduler_graph_adapter is None:
                raise UnsupportedSchedulerWorkload(
                    "graph.query scheduler execution requires scheduler_graph_adapter"
                )
            if (
                claim.job.target in QUALITY_GATE_TARGETS
                and self.config.scheduler_quality_adapter is None
            ):
                raise UnsupportedSchedulerWorkload(
                    "quality.gate scheduler execution requires scheduler_quality_adapter"
                )
            if claim.job.target in {"connector.sync", "connector.sync.v1"} and (
                self._connector_sync_service is None
            ):
                raise UnsupportedSchedulerWorkload(
                    "connector.sync scheduler execution requires connector_sync_service"
                )
            if claim.job.target == "notification.send" and (
                self.config.notification_sink is None or self.config.notification_artifacts is None
            ):
                raise UnsupportedSchedulerWorkload(
                    "notification.send scheduler execution requires sink and artifacts"
                )
            if claim.job.target == "ml.run" and (
                self.config.ml_runner is None
                or self.config.ml_lab is None
                or self.config.ml_pipeline is None
                or self.config.ml_rows is None
            ):
                raise UnsupportedSchedulerWorkload(
                    "ml.run scheduler execution requires runner, lab, pipeline, and rows"
                )
            if (
                claim.job.target == "semantic.refresh"
                and self.config.semantic_refresh_runner is None
            ):
                raise UnsupportedSchedulerWorkload(
                    "semantic.refresh scheduler execution requires semantic_refresh_runner"
                )
            if (
                claim.job.target == "data-engineering.pipeline-run.v1"
                and self.config.pipeline_runner is None
            ):
                raise UnsupportedSchedulerWorkload(
                    "data-engineering.pipeline-run.v1 scheduler execution requires pipeline_runner"
                )
            if (
                claim.job.target == "data-engineering.queryflux-execution.v1"
                and self.config.queryflux_runner is None
            ):
                raise UnsupportedSchedulerWorkload(
                    "data-engineering.queryflux-execution.v1 requires queryflux_runner"
                )
            cancellation_watch: asyncio.Task[None] | None = None
            try:
                is_connector_sync = claim.job.target in {"connector.sync", "connector.sync.v1"}
                is_cancellable_scheduler = is_connector_sync or claim.job.target in {
                    "data-engineering.pipeline-run.v1",
                    "data-engineering.queryflux-execution.v1",
                }
                cancellation_requested = threading.Event()
                cancellation_watch_failures: list[Exception] = []
                cancellation_watch = (
                    asyncio.create_task(
                        self._watch_connector_sync_cancellation(
                            claim, cancellation_requested, cancellation_watch_failures
                        )
                    )
                    if is_cancellable_scheduler
                    else None
                )
                parameters = decode_canonical_json(claim.job.parameters_json)
                workspace_id = (
                    parameters.get("workspace_id") if isinstance(parameters, dict) else None
                )
                async with worker.lease_heartbeat(
                    claim,
                    on_lease_lost=cancellation_requested.set,
                ) as lease_lost:
                    try:
                        result = await loop.run_in_executor(
                            self._preparation_executor,
                            lambda: execute_scheduler_job(
                                claim.job,
                                sql_engine=self.config.scheduler_sql_engine,
                                graph_adapter=self.config.scheduler_graph_adapter,
                                quality_adapter=self.config.scheduler_quality_adapter,
                                artifact_store=self._artifact_store,
                                workspace_id=workspace_id,
                                run_id=str(claim.run.id),
                                now=self._now(),
                                connector_sync_service=self._connector_sync_service,
                                connector_connection=self._connector_connection,
                                connector_asset=self._connector_asset,
                                connector_secrets=self._connector_secrets,
                                connector_destination=self._connector_destination,
                                cancellation_requested=(
                                    cancellation_requested.is_set
                                    if is_cancellable_scheduler
                                    else None
                                ),
                                notification_sink=self.config.notification_sink,
                                notification_artifacts=self.config.notification_artifacts,
                                notification_now=self._now(),
                                ml_runner=self.config.ml_runner,
                                ml_lab=self.config.ml_lab,
                                ml_pipeline=self.config.ml_pipeline,
                                ml_rows=self.config.ml_rows,
                                semantic_refresh_runner=self.config.semantic_refresh_runner,
                                pipeline_runner=self.config.pipeline_runner,
                                queryflux_runner=cast(
                                    Callable[..., dict[str, object]] | None,
                                    self.config.queryflux_runner,
                                ),
                            ),
                        )
                    except SchedulerWorkloadCancelled:
                        await self._stop_cancellation_watch(cancellation_watch)
                        if cancellation_watch_failures:
                            raise WorkerExecutionError(
                                "could not confirm connector sync cancellation state"
                            ) from cancellation_watch_failures[0]
                        if not cancellation_requested.is_set():
                            raise
                        await self._complete_scheduler_cancellation(claim)
                        return WorkerExecutionOutcome(AttemptState.CANCELLED, (), ())
                    if lease_lost.is_set():
                        raise WorkerExecutionError("attempt lease lost during scheduler execution")
                    if cancellation_requested.is_set() and result.state == "succeeded":
                        raise WorkerExecutionError(
                            "scheduler workload completed after cancellation was requested"
                        )
                    await self._stop_cancellation_watch(cancellation_watch)
                    if cancellation_watch_failures:
                        _LOGGER.warning(
                            "connector sync cancellation monitor failed after workload completion "
                            "(job_id=%s, run_id=%s, failure_type=%s)",
                            claim.job.id,
                            claim.run.id,
                            type(cancellation_watch_failures[0]).__name__,
                        )
                    return await worker.persist_scheduler_result(
                        claim,
                        result,
                        lease_lost=lease_lost,
                    )
            except Exception:
                await self._stop_cancellation_watch(cancellation_watch)
                failure_code = (
                    "scheduler.sql.error"
                    if claim.job.target == "sql.query"
                    else "scheduler.graph.error"
                    if claim.job.target == "graph.query"
                    else "scheduler.quality.error"
                    if claim.job.target in QUALITY_GATE_TARGETS
                    else "scheduler.connector.error"
                    if claim.job.target in {"connector.sync", "connector.sync.v1"}
                    else "scheduler.notification.error"
                    if claim.job.target == "notification.send"
                    else "scheduler.ml.error"
                    if claim.job.target == "ml.run"
                    else "scheduler.semantic.error"
                    if claim.job.target == "semantic.refresh"
                    else "scheduler.pipeline.error"
                )
                await self._service.worker_complete_attempt(
                    claim.attempt_id,
                    state=AttemptState.FAILED,
                    failure_code=failure_code,
                    owner=self.config.owner,
                    lease_token=claim.lease_token,
                    now=self._now(),
                )
                raise
        try:
            request, identities = await loop.run_in_executor(
                self._preparation_executor,
                self._prepare,
                claim.attempt_id,
                claim.run.id,
                claim.job,
            )
        except Exception as exc:
            return await self._fail_preparation(claim, exc)

        return await worker.run(claim, request, identities)

    async def _watch_connector_sync_cancellation(
        self,
        claim: ClaimedRun,
        cancellation_requested: threading.Event,
        failures: list[Exception],
    ) -> None:
        """Bridge durable Job cancellation to the sync's thread-safe safe points."""

        try:
            while True:
                job = await self._service.status(claim.job.id)
                if job is None:
                    raise WorkerExecutionError("connector sync Job disappeared while running")
                if job.state in {JobState.CANCELLING, JobState.CANCELLED}:
                    cancellation_requested.set()
                    return
                await asyncio.sleep(self.config.cancellation_poll_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            cancellation_requested.set()
            failures.append(exc)

    @staticmethod
    async def _stop_cancellation_watch(task: asyncio.Task[None] | None) -> None:
        if task is None:
            return
        if not task.done():
            task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    async def _complete_scheduler_cancellation(self, claim: ClaimedRun) -> None:
        now = self._now()
        await self._service.worker_append_events(
            claim.attempt_id,
            (
                StoredExecutionEvent(
                    attempt_id=claim.attempt_id,
                    sequence=0,
                    kind="worker.attempt.cancelled",
                    message="scheduler workload cancelled before evidence completion",
                    occurred_at=now,
                ),
            ),
            owner=self.config.owner,
            lease_token=claim.lease_token,
            now=now,
        )
        await self._service.worker_complete_attempt(
            claim.attempt_id,
            state=AttemptState.CANCELLED,
            failure_code=None,
            owner=self.config.owner,
            lease_token=claim.lease_token,
            now=self._now(),
        )

    async def _abandon_claim(self, claim: ClaimedRun) -> None:
        """Release one live claim immediately while preserving fencing semantics."""

        try:
            await self._service.worker_complete_attempt(
                claim.attempt_id,
                state=AttemptState.ABANDONED,
                failure_code=None,
                owner=self.config.owner,
                lease_token=claim.lease_token,
                now=self._now(),
            )
        except (KeyError, ValueError):
            # A concurrently expired/lost lease is already fail-closed and reclaimable.
            return

    async def _wait_for_shutdown_or_poll(self, shutdown: asyncio.Event) -> None:
        with suppress(TimeoutError):
            await asyncio.wait_for(shutdown.wait(), timeout=self.config.poll_seconds)

    async def run_once(
        self,
        *,
        attempt_id: AttemptId,
        lease_token: LeaseToken,
    ) -> LocalWorkerPollOutcome:
        """Reclaim expired work, claim at most one Run, then execute it to a safe boundary."""

        if self._closed:
            raise RuntimeError("local worker runtime is closed")
        polled = await self._poll(attempt_id=attempt_id, lease_token=lease_token)
        claim = polled.claim
        if claim is None:
            return LocalWorkerPollOutcome(polled.reclaimed_run_ids, None, None)

        started = monotonic()
        try:
            execution = await self._execute_claim(claim)
        except Exception:
            _LOGGER.exception(
                "worker attempt raised unexpectedly (job_id=%s, run_id=%s, attempt_id=%s)",
                claim.job.id,
                claim.run.id,
                claim.attempt_id,
            )
            if self.config.record_execution is not None:
                self.config.record_execution("worker.execute", monotonic() - started, "failed")
            raise
        elapsed = monotonic() - started
        self._log_execution_outcome(claim, execution, elapsed)
        if self.config.record_execution is not None:
            self.config.record_execution("worker.execute", elapsed, execution.state.value)
        return LocalWorkerPollOutcome(
            polled.reclaimed_run_ids,
            claim.attempt_id,
            execution,
        )

    async def run_forever(self, shutdown: asyncio.Event) -> None:
        """Poll and execute serially until shutdown, releasing an active claim immediately."""

        if self._closed:
            raise RuntimeError("local worker runtime is closed")
        while not shutdown.is_set():
            attempt_id = AttemptId(f"attempt-{uuid.uuid4()}")
            lease_token = LeaseToken(f"lease-{uuid.uuid4()}")
            poll_task = asyncio.create_task(
                self._poll(attempt_id=attempt_id, lease_token=lease_token)
            )
            shutdown_wait = asyncio.create_task(shutdown.wait())
            try:
                done, _pending = await asyncio.wait(
                    {poll_task, shutdown_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if shutdown_wait in done and shutdown.is_set() and not poll_task.done():
                    poll_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await poll_task
                    return
                polled = await poll_task
            except AttemptLimitExceeded:
                await self._wait_for_shutdown_or_poll(shutdown)
                continue
            finally:
                shutdown_wait.cancel()

            claim = polled.claim
            if claim is None:
                await self._wait_for_shutdown_or_poll(shutdown)
                continue

            started = monotonic()
            execution = asyncio.create_task(self._execute_claim(claim))
            shutdown_wait = asyncio.create_task(shutdown.wait())
            try:
                done, _pending = await asyncio.wait(
                    {execution, shutdown_wait},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if shutdown_wait in done and shutdown.is_set() and not execution.done():
                    execution.cancel()
                    with suppress(asyncio.CancelledError):
                        await execution
                    await self._abandon_claim(claim)
                    return
                try:
                    outcome = await execution
                except Exception:
                    _LOGGER.exception(
                        "worker attempt raised unexpectedly (job_id=%s, run_id=%s, attempt_id=%s)",
                        claim.job.id,
                        claim.run.id,
                        claim.attempt_id,
                    )
                    if self.config.record_execution is not None:
                        self.config.record_execution(
                            "worker.execute", monotonic() - started, "failed"
                        )
                    raise
                else:
                    elapsed = monotonic() - started
                    self._log_execution_outcome(claim, outcome, elapsed)
                    if self.config.record_execution is not None:
                        self.config.record_execution("worker.execute", elapsed, outcome.state.value)
            finally:
                shutdown_wait.cancel()
                with suppress(asyncio.CancelledError):
                    await shutdown_wait

    async def run_until_signalled(self) -> None:
        """Run continuously; first SIGINT/SIGTERM requests shutdown, second cancels immediately."""

        loop = asyncio.get_running_loop()
        shutdown = asyncio.Event()
        task = asyncio.current_task()
        installed: list[signal.Signals] = []

        def handle_signal() -> None:
            if shutdown.is_set():
                if task is not None:
                    task.cancel()
                return
            shutdown.set()

        signals: tuple[signal.Signals, signal.Signals] = (signal.SIGTERM, signal.SIGINT)
        for sig in signals:
            try:
                loop.add_signal_handler(sig, handle_signal)
            except (NotImplementedError, RuntimeError):
                continue
            installed.append(sig)
        try:
            await self.run_forever(shutdown)
        finally:
            for sig in installed:
                loop.remove_signal_handler(sig)


__all__ = (
    "LocalWorkerPollOutcome",
    "LocalWorkerRuntime",
    "LocalWorkerRuntimeConfig",
    "runtime_catalog_for_image",
)
