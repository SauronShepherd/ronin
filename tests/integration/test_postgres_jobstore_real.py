from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
from uuid import uuid4

import pytest
from studio_orchestrator import (
    AttemptId,
    AttemptState,
    EvidenceAvailability,
    Instant,
    Job,
    JobId,
    JobState,
    LeaseToken,
    Run,
    RunId,
    RunState,
    StoredCellResult,
    StoredEvidenceRef,
    StoredExecutionEvent,
)
from studio_storage import (
    PostgresJobReadPort,
    PostgresMetadataStore,
    discover_durable_job_artifact_references,
)

pytestmark = pytest.mark.skipif(
    not os.environ.get("RONIN_POSTGRES_TEST_DSN"),
    reason="real PostgreSQL qualification requires RONIN_POSTGRES_TEST_DSN",
)

NOW = Instant("2026-09-16T09:00:00.000000Z")


def test_postgres_jobstore_complete_lifecycle() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    PostgresMetadataStore(dsn, application_name="ronin-qualification")
    store = PostgresJobReadPort(dsn, application_name="ronin-qualification")
    suffix = uuid4().hex
    job_id = JobId(f"job-pg-{suffix}")
    run_id = RunId(f"run-pg-{suffix}")
    job = Job(
        id=job_id,
        project_id="project-pg-qualification",
        idempotency_key=f"key-{suffix}",
        request_digest="a" * 64,
        state=JobState.QUEUED,
        created_at=NOW,
        updated_at=NOW,
    )
    run = Run(
        id=run_id,
        job_id=job_id,
        ordinal=1,
        state=RunState.PENDING,
        not_before=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    store.create_job(job, run)
    claim = store.claim_next_run(
        owner="qualification",
        lease_token=LeaseToken(f"lease-{suffix}"),
        attempt_id=AttemptId(f"attempt-{suffix}"),
        lease_seconds=30,
        now=NOW,
    )
    assert claim is not None
    owner = "qualification"
    lease_token = claim.lease_token
    store.append_events(
        claim.attempt_id,
        (StoredExecutionEvent(claim.attempt_id, 0, "run.started", "ok", NOW),),
        owner=owner,
        lease_token=lease_token,
        now=NOW,
    )
    store.put_cell_result(
        claim.attempt_id,
        StoredCellResult(run_id, "cell-1", "b" * 64, "c" * 64, "succeeded", "{}", NOW),
        owner=owner,
        lease_token=lease_token,
        now=NOW,
    )
    store.put_evidence(
        claim.attempt_id,
        StoredEvidenceRef(
            run_id,
            "cell-1",
            "stdout",
            "sha256",
            "d" * 64,
            "text/plain",
            2,
            "artifact://sha256/" + "d" * 64,
        ),
        owner=owner,
        lease_token=lease_token,
        now=NOW,
    )
    store.put_evidence(
        claim.attempt_id,
        StoredEvidenceRef(
            run_id,
            "cell-1",
            "stdout",
            "sha256",
            "d" * 64,
            "text/plain",
            2,
            "artifact://sha256/" + "d" * 64,
        ),
        owner=owner,
        lease_token=lease_token,
        now=NOW,
    )
    store.put_evidence(
        claim.attempt_id,
        StoredEvidenceRef(
            run_id,
            None,
            "stderr",
            None,
            None,
            None,
            None,
            None,
            EvidenceAvailability.UNAVAILABLE,
            "provider did not expose stderr",
        ),
        owner=owner,
        lease_token=lease_token,
        now=NOW,
    )
    store.complete_attempt(
        claim.attempt_id,
        state=AttemptState.SUCCEEDED,
        failure_code=None,
        owner=owner,
        lease_token=lease_token,
        now=NOW,
    )
    completed_job = store.get_job(job_id)
    assert completed_job is not None
    assert completed_job.state is JobState.SUCCEEDED
    assert len(store.read_events(run_id, since=0)) == 1
    assert len(store.read_cell_results(run_id)) == 1
    assert len(store.read_cell_results_bounded(run_id, limit=0)) == 1
    evidence = store.read_evidence(run_id)
    assert len(evidence) == 2
    unavailable = next(ref for ref in evidence if ref.role == "stderr")
    assert unavailable.availability is EvidenceAvailability.UNAVAILABLE
    assert unavailable.digest_algorithm is None
    assert unavailable.digest is None
    assert unavailable.size_bytes is None
    assert unavailable.storage_ref is None
    assert unavailable.unavailable_reason == "provider did not expose stderr"
    assert len(store.read_evidence_bounded(run_id, limit=0)) == 1
    assert store.list_run_ids_for_job(job_id) == (run_id,)
    references = discover_durable_job_artifact_references(store)
    assert references == {
        "durable_execution_results": ("d" * 64,),
        "durable_job_checkpoints": (),
    }


def test_postgres_jobstore_concurrent_idempotent_submission_replays_one_job() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    PostgresMetadataStore(dsn, application_name="ronin-idempotency-qualification").migrate()
    suffix = uuid4().hex
    project_id = f"project-idempotency-{suffix}"
    idempotency_key = f"key-idempotency-{suffix}"
    first_job_id = JobId(f"job-idempotency-a-{suffix}")
    second_job_id = JobId(f"job-idempotency-b-{suffix}")
    first_job = Job(
        id=first_job_id,
        project_id=project_id,
        idempotency_key=idempotency_key,
        request_digest="f" * 64,
        state=JobState.QUEUED,
        created_at=NOW,
        updated_at=NOW,
    )
    second_job = Job(
        id=second_job_id,
        project_id=project_id,
        idempotency_key=idempotency_key,
        request_digest="f" * 64,
        state=JobState.QUEUED,
        created_at=NOW,
        updated_at=NOW,
    )
    submissions = (
        (
            first_job,
            Run(
                RunId(f"run-idempotency-a-{suffix}"),
                first_job_id,
                1,
                RunState.PENDING,
                NOW,
                NOW,
                NOW,
            ),
        ),
        (
            second_job,
            Run(
                RunId(f"run-idempotency-b-{suffix}"),
                second_job_id,
                1,
                RunState.PENDING,
                NOW,
                NOW,
                NOW,
            ),
        ),
    )

    def submit(pair: tuple[Job, Run]) -> Job:
        job, run = pair
        return PostgresJobReadPort(
            dsn, application_name="ronin-idempotency-qualification"
        ).create_job(job, run)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(submit, submissions))

    assert len({result.id for result in results}) == 1
    persisted = PostgresJobReadPort(
        dsn, application_name="ronin-idempotency-qualification"
    ).list_jobs(project_id=project_id, state=JobState.QUEUED, limit=10, cursor=None)
    assert tuple(job.id for job in persisted.items) == (results[0].id,)


def test_postgres_jobstore_list_filters_and_keyset_pagination() -> None:
    dsn = os.environ["RONIN_POSTGRES_TEST_DSN"]
    PostgresMetadataStore(dsn, application_name="ronin-jobstore-list-qualification").migrate()
    store = PostgresJobReadPort(dsn, application_name="ronin-jobstore-list-qualification")
    suffix = uuid4().hex
    project_id = f"project-list-{suffix}"
    other_project_id = f"project-other-{suffix}"
    jobs: list[Job] = []

    for index, current_project in enumerate((project_id, project_id, other_project_id), start=1):
        job_id = JobId(f"job-list-{suffix}-{index}")
        run_id = RunId(f"run-list-{suffix}-{index}")
        job = Job(
            id=job_id,
            project_id=current_project,
            idempotency_key=f"key-list-{suffix}-{index}",
            request_digest="e" * 64,
            state=JobState.QUEUED,
            created_at=NOW,
            updated_at=NOW,
        )
        run = Run(
            id=run_id,
            job_id=job_id,
            ordinal=1,
            state=RunState.PENDING,
            not_before=Instant("2099-01-01T00:00:00.000000Z"),
            created_at=NOW,
            updated_at=NOW,
        )
        store.create_job(job, run)
        jobs.append(job)

    matching = store.list_jobs(
        project_id=None,
        project_ids=(project_id, other_project_id),
        state=JobState.QUEUED,
        limit=10,
        cursor=None,
    )
    assert {job.id for job in matching.items} == {job.id for job in jobs}
    assert matching.next_cursor is None

    first_page = store.list_jobs(
        project_id=project_id,
        state=JobState.QUEUED,
        limit=1,
        cursor=None,
    )
    assert len(first_page.items) == 1
    assert first_page.next_cursor is not None

    second_page = store.list_jobs(
        project_id=project_id,
        state=JobState.QUEUED,
        limit=1,
        cursor=first_page.next_cursor,
    )
    assert len(second_page.items) == 1
    assert second_page.next_cursor is None
    assert {job.id for job in first_page.items + second_page.items} == {job.id for job in jobs[:2]}
