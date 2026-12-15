"""Content-addressed evidence persistence for pipeline worker results."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Protocol

from studio_query_engine import QueryEvidence, QueryStatus
from studio_storage import ArtifactRef

_MAX_EVIDENCE_BYTES = 8 * 1024 * 1024


class EvidenceStore(Protocol):
    def put_bytes(
        self, *, role: str, data: bytes, media_type: str | None = None
    ) -> ArtifactRef: ...


def _encode_bounded_evidence(payload: Mapping[str, object]) -> bytes:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    if len(encoded) > _MAX_EVIDENCE_BYTES:
        raise ValueError(
            f"evidence payload exceeds the {_MAX_EVIDENCE_BYTES}-byte limit"
        )
    return encoded


def persist_pipeline_evidence(
    store: EvidenceStore,
    *,
    project_id: str,
    run_id: str,
    output: Mapping[str, object],
    evidence: Mapping[str, object],
) -> ArtifactRef:
    if not project_id.strip() or not run_id.strip():
        raise ValueError("project_id and run_id must be non-empty")
    payload = {
        "version": "data-engineering.evidence.v1",
        "project_id": project_id,
        "run_id": run_id,
        "output": dict(output),
        "evidence": dict(evidence),
    }
    encoded = _encode_bounded_evidence(payload)
    return store.put_bytes(
        role=f"data-engineering/{project_id}/{run_id}/preview-evidence.json",
        data=encoded,
        media_type="application/json",
    )


def persist_query_engine_evidence(
    store: EvidenceStore,
    *,
    workspace_id: str,
    project_id: str,
    run_id: str,
    attempt_id: str,
    query_evidence: QueryEvidence,
    status: QueryStatus,
    output: Mapping[str, object] | None = None,
) -> ArtifactRef:
    """Persist provider metadata without retaining SQL or credential material."""

    identifiers = (workspace_id, project_id, run_id, attempt_id)
    if any(
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or any(char in value for char in "\r\n\x00")
        or len(value) > 512
        for value in identifiers
    ):
        raise ValueError(
            "workspace_id, project_id, run_id, and attempt_id must be bounded single-line text"
        )
    payload = {
        "version": "data-engineering.query-engine-evidence.v1",
        "workspace_id": workspace_id,
        "project_id": project_id,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "status": {
            "state": status.state,
            "message": status.message,
            "provider_query_id": status.provider_query_id,
        },
        "query_evidence": query_evidence.to_payload(),
        "output": dict(output or {}),
    }
    encoded = _encode_bounded_evidence(payload)
    return store.put_bytes(
        role=(
            f"data-engineering/{workspace_id}/{project_id}/{run_id}/"
            f"{attempt_id}/query-evidence.json"
        ),
        data=encoded,
        media_type="application/json",
    )


__all__ = ("EvidenceStore", "persist_pipeline_evidence", "persist_query_engine_evidence")
