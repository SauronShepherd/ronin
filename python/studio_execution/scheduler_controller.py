"""Durable scheduler controller over fenced claims and the execution outbox."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass

from studio_orchestrator import Instant, LeaseToken
from studio_storage.scheduler_cancellation import execution_intent_dispatch_allowed
from studio_storage.scheduler_controller import SchedulerControllerStore, WorkspaceId
from studio_storage.scheduler_execution import TaskExecutionIntent
from studio_storage.scheduler_fencing import TaskAttemptId
from studio_storage.scheduler_timeout import timeout_requested

from .scheduler_bridge import plan_scheduler_execution
from .scheduler_dispatch import (
    DurableJobService,
    dispatch_execution_intent,
    reconcile_execution_intent,
)
from .scheduler_timeout import enforce_task_timeouts


@dataclass(frozen=True, slots=True)
class SchedulerControllerCycle:
    """Observable result of one bounded controller iteration."""

    published: TaskExecutionIntent | None
    dispatched: int
    reconciled: int


class SchedulerController:
    """Bounded controller logic; daemon timing/leadership are separate concerns."""

    def __init__(
        self,
        store: SchedulerControllerStore,
        service: DurableJobService,
        *,
        release_policy: Callable[[object, object], bool] | None = None,
    ) -> None:
        self._store = store
        self._service = service
        self._release_policy = release_policy

    async def _list_active_execution_intents(
        self,
        *,
        limit: int,
    ) -> tuple[TaskExecutionIntent, ...]:
        reader = getattr(self._store, "list_active_execution_intents", None)
        if callable(reader):
            return await asyncio.to_thread(reader, limit=limit)
        return await asyncio.to_thread(self._store.list_execution_intents, limit=limit)

    async def claim_and_publish(
        self,
        *,
        workspace_id: WorkspaceId,
        owner: str,
        lease_token: LeaseToken,
        attempt_id: TaskAttemptId,
        lease_seconds: int,
        now: Instant | str,
    ) -> TaskExecutionIntent | None:
        """Claim one ready task and durably publish its executable intent.

        IDs/tokens are supplied by the outer daemon rather than generated here so
        deterministic tests and future leader protocols can own allocation.
        """

        claim = await asyncio.to_thread(
            self._store.claim_next_task,
            owner=owner,
            lease_token=lease_token,
            attempt_id=attempt_id,
            lease_seconds=lease_seconds,
            now=now,
            workspace_id=workspace_id,
        )
        if claim is None:
            return None

        workflow_run = await asyncio.to_thread(
            self._store.get_run,
            workspace_id,
            claim.workflow_run_id,
        )
        if workflow_run is None:
            await asyncio.to_thread(
                self._store.complete_task,
                workspace_id,
                attempt_id,
                owner=owner,
                lease_token=lease_token,
                succeeded=False,
                failure_code="workflow_run_missing",
                now=now,
            )
            return None

        if self._release_policy is not None and not await asyncio.to_thread(
            self._release_policy, claim, workflow_run
        ):
            await asyncio.to_thread(
                self._store.complete_task,
                workspace_id,
                attempt_id,
                owner=owner,
                lease_token=lease_token,
                succeeded=False,
                failure_code="release_policy_blocked",
                now=now,
            )
            return None

        deployment = await asyncio.to_thread(
            self._store.get_runnable_workflow_deployment,
            workspace_id,
            workflow_run.workflow_id,
        )
        if deployment is None:
            await asyncio.to_thread(
                self._store.complete_task,
                workspace_id,
                attempt_id,
                owner=owner,
                lease_token=lease_token,
                succeeded=False,
                failure_code="deployment_missing",
                now=now,
            )
            return None

        try:
            plan = plan_scheduler_execution(
                claim,
                workflow_run,
                str(deployment.project_id),
                now=now,
            )
        except ValueError:
            await asyncio.to_thread(
                self._store.complete_task,
                workspace_id,
                attempt_id,
                owner=owner,
                lease_token=lease_token,
                succeeded=False,
                failure_code="execution_plan_invalid",
                now=now,
            )
            raise

        return await asyncio.to_thread(
            self._store.put_execution_intent,
            workspace_id,
            attempt_id,
            job=plan.job,
            run=plan.run,
            owner=owner,
            lease_token=lease_token,
            now=now,
        )

    async def dispatch_pending(
        self,
        *,
        now: Instant | str | None = None,
        limit: int = 100,
    ) -> int:
        """Dispatch only execution intents that still have scheduler authority."""

        intents = await self._list_active_execution_intents(limit=limit)
        dispatched = 0
        for intent in intents:
            if await asyncio.to_thread(
                timeout_requested,
                self._store,
                intent.workspace_id,
                intent.task_attempt_id,
            ):
                continue
            allowed = await asyncio.to_thread(
                execution_intent_dispatch_allowed,
                self._store,
                intent,
            )
            if not allowed:
                continue
            await dispatch_execution_intent(intent, self._service)
            dispatched += 1
            if now is not None:
                timed_out = await asyncio.to_thread(
                    timeout_requested,
                    self._store,
                    intent.workspace_id,
                    intent.task_attempt_id,
                )
                still_allowed = await asyncio.to_thread(
                    execution_intent_dispatch_allowed,
                    self._store,
                    intent,
                )
                if timed_out or not still_allowed:
                    await self._service.cancel(intent.job.id, now=Instant(now))
        return dispatched

    async def reconcile_pending(
        self,
        *,
        now: Instant | str,
        limit: int = 100,
    ) -> int:
        intents = await self._list_active_execution_intents(limit=limit)
        reconciled = 0
        for intent in intents:
            if await asyncio.to_thread(
                timeout_requested,
                self._store,
                intent.workspace_id,
                intent.task_attempt_id,
            ):
                continue
            if await reconcile_execution_intent(
                intent,
                self._service,
                self._store,
                now=now,
            ):
                reconciled += 1
        return reconciled

    async def cycle(
        self,
        *,
        workspace_id: WorkspaceId,
        owner: str,
        lease_token: LeaseToken,
        attempt_id: TaskAttemptId,
        lease_seconds: int,
        now: Instant | str,
        outbox_limit: int = 100,
    ) -> SchedulerControllerCycle:
        """Run one bounded timeout/publish/dispatch/reconcile iteration."""

        await enforce_task_timeouts(
            self._store,
            self._service,
            now=now,
            limit=outbox_limit,
        )
        published = await self.claim_and_publish(
            workspace_id=workspace_id,
            owner=owner,
            lease_token=lease_token,
            attempt_id=attempt_id,
            lease_seconds=lease_seconds,
            now=now,
        )
        dispatched = await self.dispatch_pending(now=now, limit=outbox_limit)
        reconciled = await self.reconcile_pending(now=now, limit=outbox_limit)
        return SchedulerControllerCycle(published, dispatched, reconciled)


__all__ = ("SchedulerController", "SchedulerControllerCycle")
