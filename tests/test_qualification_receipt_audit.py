from __future__ import annotations

import json
from pathlib import Path

import pytest

import tools.qualification_receipt_audit as receipt_audit
from tools.qualification_receipt_audit import audit, build_archive_manifest


def test_reference_requires_the_declared_path_type(tmp_path: Path) -> None:
    result = receipt_audit.AuditResult()
    receipt = tmp_path / "receipt.json"
    receipt.touch()
    for field, good, wrong in (
        ("evidence.live_directory", ".", receipt.name),
        ("evidence.junit.path", receipt.name, "."),
    ):
        for reference in (good, wrong, "missing"):
            receipt_audit._record_reference(result, receipt, field, reference, tmp_path)
        assert [r["reference"] for r in result.broken_references if r["field"] == field] == [
            wrong,
            "missing",
        ]


def test_audit_is_fail_closed_for_invalid_json_and_legacy_receipts(tmp_path: Path) -> None:
    root = tmp_path / "docs" / "qualification" / "daily"
    root.mkdir(parents=True)
    (root / "legacy.json").write_text('{"status":"PASS"}', encoding="utf-8")
    (root / "broken.json").write_text("{", encoding="utf-8")

    result = audit(tmp_path)

    assert result.analyzed == 2
    assert result.valid == 0
    assert result.invalid == 2
    assert result.counts["legacy_without_schema"] == 1
    assert result.counts["json_invalid"] == 1


def test_audit_accepts_a_self_contained_daily_receipt(tmp_path: Path) -> None:
    root = tmp_path / "docs" / "qualification" / "daily"
    root.mkdir(parents=True)
    commit = "a" * 40
    receipt = {
        "schema": "ronin.daily-receipt/v1",
        "phase": "D01",
        "date": "2026-12-10",
        "status": "PASS",
        "candidate_sha": commit,
        "implementation_commit_sha": commit,
        "evidence": "evidence.json",
        "handoff": "handoff.md",
    }
    (root / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    (tmp_path / "evidence.json").write_text("{}", encoding="utf-8")
    (tmp_path / "handoff.md").write_text("handoff", encoding="utf-8")

    result = audit(tmp_path)

    assert result.invalid == 1
    assert result.unresolved_shas


def test_archive_manifest_is_derived_and_never_promotes_invalid_receipts(tmp_path: Path) -> None:
    root = tmp_path / "docs" / "qualification" / "candidates"
    root.mkdir(parents=True)
    receipt = root / "candidate.json"
    receipt.write_text('{"schema":"ronin.candidate-receipt/v1"}', encoding="utf-8")

    manifest = build_archive_manifest(tmp_path)

    assert manifest["schema"] == "ronin.qualification-receipt-archive/v1"
    assert manifest["retention_status"] == "proposed_pending_maintainer_approval"
    assert manifest["audit"]["invalid"] == 1
    assert manifest["entries"][0]["classification"] == "candidate_invalid"
    assert manifest["entries"][0]["receipt_sha256"]


def test_audit_can_scope_current_candidates_without_downgrading_strict_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "docs" / "qualification"
    (root / "daily").mkdir(parents=True)
    (root / "candidates").mkdir()
    (root / "daily" / "legacy.json").write_text('{"status":"PASS"}', encoding="utf-8")
    commit = "a" * 40
    candidate = {
        "schema": "ronin.candidate-receipt/v1",
        "phase": "P14",
        "status": "PASS",
        "execution_date": "2026-12-15",
        "repository": {"candidate_source_sha": commit},
    }
    (root / "candidates" / "candidate.json").write_text(json.dumps(candidate), encoding="utf-8")
    monkeypatch.setattr(receipt_audit, "_git_resolves", lambda _repo, _sha: True)

    strict = audit(tmp_path)
    candidates = audit(tmp_path, scope="candidates")

    assert strict.invalid == 1
    assert candidates.analyzed == 1
    assert candidates.valid == 1
    assert candidates.invalid == 0


def test_audit_rejects_unknown_scope(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unsupported qualification scope"):
        audit(tmp_path, scope="release")
