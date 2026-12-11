from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from studio_orchestrator import AttemptId, Job, JobId, JobState, LeaseToken, Run, RunId, RunState
from studio_storage import SqliteJobStore, open_database, schema_version

NOW = "2026-09-06T09:00:00.000000Z"


def _job() -> Job:
    return Job(
        JobId("job-1"),
        "project-1",
        "key-1",
        "a" * 64,
        JobState.QUEUED,
        NOW,
        NOW,
        target="notebooks/etl",
        parameters_json='{"limit":10}',
    )


def _run() -> Run:
    return Run(RunId("run-1"), JobId("job-1"), 1, RunState.PENDING, NOW, NOW, NOW)


def _assert_connection_pragmas(connection: sqlite3.Connection) -> None:
    assert connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert connection.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert connection.execute("PRAGMA synchronous").fetchone()[0] == 2
    assert connection.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_sqlite_configuration_migration_and_reopen(tmp_path: Path) -> None:
    path = tmp_path / "data" / "ronin.db"
    store = SqliteJobStore(path, migration_now=NOW)
    assert store.create_job(_job(), _run()).id == JobId("job-1")

    first = open_database(path)
    second = open_database(path)
    try:
        assert schema_version(first) == 3
        _assert_connection_pragmas(first)
        _assert_connection_pragmas(second)
    finally:
        first.close()
        second.close()

    reopened = SqliteJobStore(path, migration_now=NOW)
    restored = reopened.get_job(JobId("job-1"))
    assert restored is not None
    assert restored.id == JobId("job-1")
    assert restored.target == "notebooks/etl"
    assert restored.parameters_json == '{"limit":10}'


def test_v1_database_upgrades_with_backward_compatible_execution_defaults(tmp_path: Path) -> None:
    path = tmp_path / "ronin.db"
    connection = open_database(path)
    try:
        script = Path("python/studio_storage/migrations/001_initial.sql").read_text(
            encoding="utf-8"
        )
        connection.executescript(script)
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (1, ?)", (NOW,)
        )
        connection.execute(
            "INSERT INTO jobs(job_id,project_id,idempotency_key,request_digest,state,"
            "failure_code,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("legacy", "project-1", "legacy-key", "b" * 64, "queued", None, NOW, NOW),
        )
    finally:
        connection.close()

    upgraded = SqliteJobStore(path, migration_now=NOW)
    restored = upgraded.get_job(JobId("legacy"))
    assert restored is not None
    assert restored.target == ""
    assert restored.parameters_json == "{}"
    connection = open_database(path)
    try:
        assert schema_version(connection) == 3
    finally:
        connection.close()


def test_newer_schema_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "ronin.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    connection.execute("INSERT INTO schema_migrations VALUES (99, ?)", (NOW,))
    connection.commit()
    connection.close()

    with pytest.raises(RuntimeError, match="newer than supported"):
        SqliteJobStore(path, migration_now=NOW)


def test_incomplete_migration_history_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "ronin.db"
    connection = sqlite3.connect(path)
    connection.execute(
        "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    connection.executemany(
        "INSERT INTO schema_migrations VALUES (?, ?)",
        [(1, NOW), (3, NOW)],
    )
    connection.commit()
    connection.close()

    with pytest.raises(RuntimeError, match="migration history"):
        SqliteJobStore(path, migration_now=NOW)


def test_twenty_concurrent_claimers_have_one_winner(tmp_path: Path) -> None:
    store = SqliteJobStore(tmp_path / "ronin.db", migration_now=NOW)
    store.create_job(_job(), _run())

    def claim(index: int):
        return store.claim_next_run(
            owner=f"worker-{index}",
            lease_token=LeaseToken(f"lease-{index}"),
            attempt_id=AttemptId(f"attempt-{index}"),
            lease_seconds=30,
            now=NOW,
        )

    with ThreadPoolExecutor(max_workers=20) as executor:
        results = list(executor.map(claim, range(20)))

    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    assert winners[0].run.id == RunId("run-1")
