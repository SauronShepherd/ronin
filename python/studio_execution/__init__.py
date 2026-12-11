"""HTTP-neutral durable execution and control-plane application services."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from studio_orchestrator import (
    AttemptId,
    AttemptState,
    ClaimedRun,
    EventPage,
    Instant,
    Job,
    JobId,
    JobState,
    JobStore,
    LeaseToken,
    Page,
    Run,
    RunId,
    StoredCellResult,
    StoredEvidenceRef,
    StoredExecutionEvent,
)
from studio_storage import BoundedAsyncJobStore

from .backend import (
    BackendCapabilities,
    ExecutionBackend,
    ExecutionEvidence,
    InMemoryExecutionBackend,
    LogBatch,
    ResourceLimits,
    WorkloadHandle,
    WorkloadSpec,
    WorkloadState,
    WorkloadStatus,
)
from .branch_state import (
    BranchDecisionStore,
    BranchStateConflict,
    PersistedBranchDecision,
    SqliteBranchDecisionStore,
)
from .connection_service import (
    ConnectionService,
    ConnectionServiceConflict,
    ConnectionServiceError,
    ConnectionServiceNotFound,
)
from .connector_sync import ConnectorSyncDependencies, build_connector_sync_dependencies
from .environment_service import (
    DeploymentBindingService,
    EnvironmentDiff,
    EnvironmentService,
    EnvironmentServiceConflict,
    EnvironmentServiceError,
    EnvironmentServiceNotFound,
    diff_environments,
)
from .git_source import GitCheckoutResult, GitSourceAdapter, GitSourceError
from .kubernetes import KubernetesExecutionAdapter, KubernetesManifestError, render_job
from .ontology_http import GraphStore, OntologyHTTPAdapter, OntologyStore
from .scheduler_adapters import (
    QUALITY_GATE_TARGETS,
    SchedulerWorkloadCancelled,
    SchedulerWorkloadResult,
    UnsupportedSchedulerWorkload,
    execute_scheduler_job,
)
from .scheduler_http import (
    PostgresWorkflowHTTPAdapter,
    SqliteWorkflowHTTPAdapter,
    WorkflowCancellationHTTPAdapter,
    WorkflowStore,
)
from .scheduler_sql import SchedulerSqlResult, execute_scheduler_sql
from .workspace_service import (
    ProjectService,
    WorkspaceService,
    WorkspaceServiceConflict,
    WorkspaceServiceError,
    WorkspaceServiceNotFound,
)


@dataclass(frozen=True, slots=True)
class WorkerPollResult:
    """One bounded worker maintenance/claim iteration."""

    reclaimed_run_ids: tuple[RunId, ...]
    claim: ClaimedRun | None


class DurableExecutionService:
    """Keep asyncio control paths behind one bounded durable-store boundary.

    The service deliberately contains no HTTP, Docker, SQLite, cloud, engine or
    provider semantics. It is the shared application-composition surface used by
    server and worker adapters so neither can accidentally invoke the synchronous
    ``JobStore`` directly on an event-loop thread.
    """

    def __init__(
        self,
        store: JobStore,
        *,
        max_workers: int = 4,
        max_in_flight: int = 8,
    ) -> None:
        self._store = BoundedAsyncJobStore(
            store,
            max_workers=max_workers,
            max_in_flight=max_in_flight,
        )

    async def __aenter__(self) -> DurableExecutionService:
        return self

    async def __aexit__(
        self,
        _exc_type: object,
        _exc: object,
        _traceback: object,
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._store.aclose()

    async def submit(self, job: Job, run: Run) -> Job:
        """Create or idempotently replay one durable job/run pair."""

        return await self._store.create_job(job, run)

    async def status(self, job_id: JobId) -> Job | None:
        """Read current durable job status without blocking the event loop."""

        return await self._store.get_job(job_id)

    async def run_id_for_job(self, job_id: JobId) -> RunId | None:
        """Return the latest durable Run identity associated with a Job."""

        return await self._store.get_run_id_for_job(job_id)

    async def list_jobs(
        self,
        *,
        project_id: str | None,
        project_ids: tuple[str, ...] | None = None,
        state: JobState | None,
        limit: int,
        cursor: str | None,
    ) -> Page:
        """Read one stable bounded job page through the storage-neutral contract."""

        return await self._store.list_jobs(
            project_id=project_id,
            project_ids=project_ids,
            state=state,
            limit=limit,
            cursor=cursor,
        )

    async def events(
        self,
        job_id: JobId,
        *,
        since: str | None,
        limit: int,
    ) -> EventPage | None:
        """Read one bounded Run-global event page for a durable job."""

        run_id = await self._store.get_run_id_for_job(job_id)
        if run_id is None:
            return None
        return await self._store.read_event_page(run_id, since=since, limit=limit)

    async def evidence(self, job_id: JobId) -> tuple[StoredEvidenceRef, ...] | None:
        """Read portable durable evidence for the latest Run of a durable job."""

        run_id = await self._store.get_run_id_for_job(job_id)
        if run_id is None:
            return None
        return await self._store.read_evidence(run_id)

    async def cell_results(self, job_id: JobId) -> tuple[StoredCellResult, ...] | None:
        """Read durable per-cell checkpoints for the latest Run of a Job."""
        run_id = await self._store.get_run_id_for_job(job_id)
        if run_id is None:
            return None
        return await self._store.read_cell_results(run_id)

    async def cancel(
        self, job_id: JobId, *, now: Instant, fence_active_attempt: bool = False
    ) -> Job:
        """Request cancellation through the same bounded store boundary."""

        return await self._store.request_cancel(
            job_id, now=now, fence_active_attempt=fence_active_attempt
        )

    async def worker_poll(
        self,
        *,
        owner: str,
        lease_token: LeaseToken,
        attempt_id: AttemptId,
        lease_seconds: int,
        now: Instant,
        target: str | None = None,
        excluded_targets: Sequence[str] = (),
    ) -> WorkerPollResult:
        """Reclaim expired leases, then attempt one claim."""

        reclaimed = await self._store.reclaim_expired(now=now)
        claim = await self._store.claim_next_run(
            owner=owner,
            lease_token=lease_token,
            attempt_id=attempt_id,
            lease_seconds=lease_seconds,
            now=now,
            target=target,
            excluded_targets=excluded_targets,
        )
        return WorkerPollResult(reclaimed, claim)

    async def worker_heartbeat(
        self,
        attempt_id: AttemptId,
        *,
        owner: str,
        lease_token: LeaseToken,
        expires_at: Instant,
        now: Instant,
    ) -> bool:
        """Fence one worker heartbeat through the bounded durable-store facade."""

        return await self._store.heartbeat(
            attempt_id,
            owner=owner,
            lease_token=lease_token,
            expires_at=expires_at,
            now=now,
        )

    async def worker_read_cell_results(self, run_id: RunId) -> tuple[StoredCellResult, ...]:
        """Read prior checkpoints through the bounded durable-store facade."""

        return await self._store.read_cell_results(run_id)

    async def worker_read_evidence(self, run_id: RunId) -> tuple[StoredEvidenceRef, ...]:
        """Read prior evidence references through the bounded durable-store facade."""

        return await self._store.read_evidence(run_id)

    async def worker_append_events(
        self,
        attempt_id: AttemptId,
        events: Sequence[StoredExecutionEvent],
        *,
        owner: str,
        lease_token: LeaseToken,
        now: Instant,
    ) -> None:
        """Persist attempt events only while the caller owns a live lease."""

        await self._store.append_events(
            attempt_id,
            events,
            owner=owner,
            lease_token=lease_token,
            now=now,
        )

    async def worker_put_cell_result(
        self,
        attempt_id: AttemptId,
        result: StoredCellResult,
        *,
        owner: str,
        lease_token: LeaseToken,
        now: Instant,
    ) -> None:
        """Persist one reusable cell result behind lease fencing."""

        await self._store.put_cell_result(
            attempt_id,
            result,
            owner=owner,
            lease_token=lease_token,
            now=now,
        )

    async def worker_put_evidence(
        self,
        attempt_id: AttemptId,
        ref: StoredEvidenceRef,
        *,
        owner: str,
        lease_token: LeaseToken,
        now: Instant,
    ) -> None:
        """Persist one durable evidence reference behind lease fencing."""

        await self._store.put_evidence(
            attempt_id,
            ref,
            owner=owner,
            lease_token=lease_token,
            now=now,
        )

    async def worker_complete_attempt(
        self,
        attempt_id: AttemptId,
        *,
        state: AttemptState,
        failure_code: str | None,
        owner: str,
        lease_token: LeaseToken,
        now: Instant,
    ) -> None:
        """Terminalize only while the caller still owns a live lease."""

        await self._store.complete_attempt(
            attempt_id,
            state=state,
            failure_code=failure_code,
            owner=owner,
            lease_token=lease_token,
            now=now,
        )


__all__ = (
    "BackendCapabilities",
    "ExecutionBackend",
    "ExecutionEvidence",
    "InMemoryExecutionBackend",
    "LogBatch",
    "ResourceLimits",
    "WorkloadHandle",
    "WorkloadSpec",
    "WorkloadState",
    "WorkloadStatus",
    "KubernetesManifestError",
    "KubernetesExecutionAdapter",
    "render_job",
    "DurableExecutionService",
    "ProjectService",
    "PostgresWorkflowHTTPAdapter",
    "SqliteWorkflowHTTPAdapter",
    "WorkflowCancellationHTTPAdapter",
    "WorkerPollResult",
    "WorkspaceService",
    "WorkspaceServiceConflict",
    "WorkspaceServiceError",
    "WorkspaceServiceNotFound",
    "WorkflowStore",
    "GraphStore",
    "OntologyHTTPAdapter",
    "OntologyStore",
    "DeploymentBindingService",
    "BranchDecisionStore",
    "BranchStateConflict",
    "PersistedBranchDecision",
    "SqliteBranchDecisionStore",
    "EnvironmentDiff",
    "EnvironmentService",
    "EnvironmentServiceConflict",
    "EnvironmentServiceError",
    "EnvironmentServiceNotFound",
    "ConnectionService",
    "ConnectionServiceConflict",
    "ConnectionServiceError",
    "ConnectionServiceNotFound",
    "ConnectorSyncDependencies",
    "build_connector_sync_dependencies",
    "GitCheckoutResult",
    "GitSourceAdapter",
    "GitSourceError",
    "diff_environments",
    "WorkerPollResult",
    "SchedulerSqlResult",
    "execute_scheduler_sql",
    "SchedulerWorkloadResult",
    "SchedulerWorkloadCancelled",
    "UnsupportedSchedulerWorkload",
    "QUALITY_GATE_TARGETS",
    "execute_scheduler_job",
)
