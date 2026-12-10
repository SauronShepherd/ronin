from __future__ import annotations

import json
from pathlib import Path

from tools.qualification_receipt_audit import audit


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
