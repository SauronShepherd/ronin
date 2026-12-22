from __future__ import annotations

import json
import math
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from threading import Event, Thread

import pytest
import psutil
from pyronin import HTTPTransport, Ronin
from studio_core import Grant, GrantSet, ResourceScope
from studio_execution import DurableExecutionService
from studio_orchestrator import Instant, Job, JobId
from studio_server import RoninHTTPServer
from studio_storage import SqliteJobStore

from tools.performance_artifact import build_artifact

_MIGRATION_NOW = Instant("2026-09-07T07:30:00.000000Z")
_AUTHORIZATION = "".join(("budget", "-qualification"))
_GRANTS = GrantSet(
    (
        Grant(
            frozenset({"read", "list", "events", "submit", "execute", "cancel", "evidence:read"}),
            ResourceScope("*", None),
        ),
    )
)
_POST_P95_BUDGET_MS = 100.0
_GET_P95_BUDGET_MS = 30.0
_POST_SAMPLE_COUNT = 200
_GET_SAMPLE_COUNT = 200


class _OneBlockedStatusSqliteStore(SqliteJobStore):
    """Occupy one bounded store worker while all other calls use real SQLite."""

    def __init__(self, path: Path) -> None:
        super().__init__(path, migration_now=_MIGRATION_NOW)
        self.block_started = Event()
        self.release_block = Event()

    def get_job(self, job_id: JobId) -> Job | None:
        if job_id == JobId("contention-blocker"):
            self.block_started.set()
            self.release_block.wait()
        return super().get_job(job_id)


def _p95_ms(samples_seconds: list[float]) -> float:
    ordered = sorted(samples_seconds)
    index = max(0, math.ceil(len(ordered) * 0.95) - 1)
    return ordered[index] * 1000.0


def _latency_summary(label: str, samples_seconds: list[float], budget_ms: float) -> str:
    samples_ms = [sample * 1000.0 for sample in samples_seconds]
    return (
        f"{label}: median={median(samples_ms):.3f} ms, p95={_p95_ms(samples_seconds):.3f} ms, "
        f"max={max(samples_ms):.3f} ms, n={len(samples_ms)}, budget<{budget_ms:.0f} ms"
    )


def _assert_p95_budget(label: str, samples_seconds: list[float], budget_ms: float) -> None:
    summary = _latency_summary(label, samples_seconds, budget_ms)
    print(summary, flush=True)
    assert _p95_ms(samples_seconds) < budget_ms, summary


def _write_performance_artifact(samples: dict[str, list[float]]) -> None:
    destination = os.environ.get("RONIN_PERFORMANCE_ARTIFACT")
    if not destination:
        return
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],  # noqa: S603, S607 - fixed Git executable
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    process = psutil.Process()
    children = process.children(recursive=True)
    io_counters = process.io_counters()
    artifact = build_artifact(
        samples,
        sha=sha,
        measured_at=datetime.now(UTC).isoformat(timespec="seconds"),
        resources={
            "cpu_percent_process": process.cpu_percent(interval=0.1),
            "memory_rss_bytes": process.memory_info().rss,
            "io_read_bytes": io_counters.read_bytes,
            "io_write_bytes": io_counters.write_bytes,
            "connections_process": len(process.net_connections()),
            "handles_process": getattr(process, "num_handles", lambda: None)(),
            "child_processes": len(children),
        },
    )
    path = Path(destination)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(artifact, indent=2) + "\n", encoding="utf-8")


def test_latency_budget_failure_reports_distribution_shape() -> None:
    samples = [0.001] * 189 + [0.200] * 11
    with pytest.raises(
        AssertionError,
        match=(
            r"POST /v1/jobs: median=1\.000 ms, p95=200\.000 ms, "
            r"max=200\.000 ms, n=200, budget<100 ms"
        ),
    ):
        _assert_p95_budget("POST /v1/jobs", samples, _POST_P95_BUDGET_MS)


def test_real_http_submit_status_meet_p95_budgets_under_bounded_contention(
    tmp_path: Path,
) -> None:
    store = _OneBlockedStatusSqliteStore(tmp_path / "ronin.db")
    service = DurableExecutionService(store, max_workers=2, max_in_flight=4)
    server = RoninHTTPServer(("127.0.0.1", 0), service, token=_AUTHORIZATION, grants=_GRANTS)
    server_thread = Thread(target=server.serve_forever, name="ronin-http-budget", daemon=True)
    server_thread.start()

    blocker_result: list[object] = []

    def block_one_store_worker() -> None:
        blocker_result.append(server.application.status("contention-blocker"))

    blocker = Thread(target=block_one_store_worker, name="ronin-store-contention", daemon=True)

    try:
        base_url = f"http://127.0.0.1:{server.server_port}"
        transport = HTTPTransport(
            base_url,
            token=_AUTHORIZATION,
            allow_insecure_localhost=True,
            max_retries=0,
        )
        client = Ronin(transport=transport)

        seed = client.submit(
            project="examples/demo",
            target="notebooks/etl",
            parameters={"qualification": "warmup"},
            idempotency_key="budget-warmup",
        )
        for _ in range(5):
            assert client.get_job(seed.id).id == seed.id

        blocker.start()
        assert store.block_started.wait(timeout=1.0)

        post_samples: list[float] = []
        for index in range(_POST_SAMPLE_COUNT):
            started = time.perf_counter()
            handle = client.submit(
                project="examples/demo",
                target="notebooks/etl",
                parameters={"sample": index},
                idempotency_key=f"budget-post-{index}",
            )
            post_samples.append(time.perf_counter() - started)
            assert handle.id

        get_samples: list[float] = []
        for _ in range(_GET_SAMPLE_COUNT):
            started = time.perf_counter()
            observed = client.get_job(seed.id)
            get_samples.append(time.perf_counter() - started)
            assert observed.id == seed.id

        _assert_p95_budget("POST /v1/jobs", post_samples, _POST_P95_BUDGET_MS)
        _assert_p95_budget("GET /v1/jobs/{id}", get_samples, _GET_P95_BUDGET_MS)
        _write_performance_artifact(
            {"POST /v1/jobs": post_samples, "GET /v1/jobs/{id}": get_samples}
        )
    finally:
        store.release_block.set()
        blocker.join(timeout=5.0)
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5.0)

    assert not blocker.is_alive()
    assert blocker_result == [None]
    assert not server_thread.is_alive()
