from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from studio_data_engineering import SqliteQueryEvidenceReferenceStore, persist_query_engine_evidence
from studio_query_engine import QueryEvidence, QueryStatus
from studio_storage import LocalArtifactStore


def test_query_engine_evidence_is_content_addressed_and_secret_free(tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path / "artifacts")
    ref = persist_query_engine_evidence(
        store,
        workspace_id="workspace-1",
        project_id="project-1",
        run_id="run-1",
        attempt_id="attempt-1",
        query_evidence=QueryEvidence(
            "a" * 64,
            "optional-provider",
            "provider-q-1",
            "duckdb",
            (("queue", 4), ("execution", 8)),
            translated_sql_digest="b" * 64,
        ),
        status=QueryStatus("succeeded", provider_query_id="provider-q-1"),
        output={"row_count": 2},
    )
    payload = json.loads(store.get_bytes(ref))

    assert payload["version"] == "data-engineering.query-engine-evidence.v1"
    assert payload["workspace_id"] == "workspace-1"
    assert payload["query_evidence"]["selected_engine"] == "duckdb"
    assert payload["query_evidence"]["cancelled"] is False
    assert payload["query_evidence"]["engine_stats"] == {}
    assert "SELECT" not in json.dumps(payload)
    assert "token" not in json.dumps(payload).lower()


def test_query_engine_evidence_requires_all_durable_identity_parts(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="attempt_id"):
        persist_query_engine_evidence(
            LocalArtifactStore(tmp_path / "artifacts"),
            workspace_id="workspace-1",
            project_id="project-1",
            run_id="run-1",
            attempt_id="",
            query_evidence=QueryEvidence("a" * 64, "provider", None, None),
            status=QueryStatus("failed", "provider failed"),
        )


def test_query_evidence_reference_store_is_immutable_and_bounded(tmp_path: Path) -> None:
    artifacts = LocalArtifactStore(tmp_path / "artifacts")
    first = artifacts.put_bytes(role="query-evidence", data=b"first")
    second = artifacts.put_bytes(role="query-evidence", data=b"second")
    store = SqliteQueryEvidenceReferenceStore(tmp_path / "ronin.db")

    store.record(
        workspace_id="workspace-1",
        project_id="project-1",
        run_id="run-1",
        attempt_id="attempt-1",
        artifact=first,
    )
    store.record(
        workspace_id="workspace-1",
        project_id="project-1",
        run_id="run-1",
        attempt_id="attempt-1",
        artifact=first,
    )
    assert store.get_evidence_reference(
        workspace_id="workspace-1",
        project_id="project-1",
        run_id="run-1",
        attempt_id="attempt-1",
    ) == {
        "workspace_id": "workspace-1",
        "project_id": "project-1",
        "run_id": "run-1",
        "attempt_id": "attempt-1",
        "storage_ref": first.storage_ref,
        "digest": first.digest,
    }
    assert (
        store.get_evidence_reference(
            workspace_id="workspace-1",
            project_id="project-1",
            run_id="run-1",
            attempt_id="missing",
        )
        is None
    )
    store.record(
        workspace_id="workspace-2",
        project_id="project-1",
        run_id="run-1",
        attempt_id="attempt-1",
        artifact=second,
    )
    assert (
        store.get_evidence_reference(
            workspace_id="workspace-2",
            project_id="project-1",
            run_id="run-1",
            attempt_id="attempt-1",
        )["digest"]
        == second.digest
    )
    assert store.list_evidence_references() == (
        {
            "workspace_id": "workspace-1",
            "project_id": "project-1",
            "run_id": "run-1",
            "attempt_id": "attempt-1",
            "storage_ref": first.storage_ref,
            "digest": first.digest,
        },
        {
            "workspace_id": "workspace-2",
            "project_id": "project-1",
            "run_id": "run-1",
            "attempt_id": "attempt-1",
            "storage_ref": second.storage_ref,
            "digest": second.digest,
        },
    )

    with pytest.raises(ValueError, match="different evidence artifact"):
        store.record(
            workspace_id="workspace-1",
            project_id="project-1",
            run_id="run-1",
            attempt_id="attempt-1",
            artifact=second,
        )
    with pytest.raises(ValueError, match="bound"):
        store.list_evidence_references(max_references=0)


def test_query_evidence_store_does_not_assign_legacy_rows_to_a_workspace(tmp_path: Path) -> None:
    database = tmp_path / "legacy.db"
    connection = sqlite3.connect(database)
    try:
        connection.execute(
            "CREATE TABLE de_query_evidence_refs ("
            "project_id TEXT NOT NULL, run_id TEXT NOT NULL, attempt_id TEXT NOT NULL,"
            "storage_ref TEXT NOT NULL, digest TEXT NOT NULL,"
            "PRIMARY KEY(project_id,run_id,attempt_id))"
        )
        connection.execute(
            "INSERT INTO de_query_evidence_refs VALUES (?,?,?,?,?)",
            ("project-1", "run-1", "attempt-1", "artifact://sha256/" + "a" * 64, "a" * 64),
        )
        connection.commit()
    finally:
        connection.close()

    store = SqliteQueryEvidenceReferenceStore(database)

    assert (
        store.get_evidence_reference(
            workspace_id="workspace-1",
            project_id="project-1",
            run_id="run-1",
            attempt_id="attempt-1",
        )
        is None
    )
    assert store.list_evidence_references()[0]["workspace_id"] == "__legacy_unscoped__"
    with pytest.raises(ValueError, match="bounded"):
        store.get_evidence_reference(
            workspace_id="__legacy_unscoped__",
            project_id="project-1",
            run_id="run-1",
            attempt_id="attempt-1",
        )
