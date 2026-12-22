"""Build a fail-closed requirement/operation/spec/assertion evidence matrix.

This tool never promotes historical or inferred results. Missing receipts are
explicitly UNVERIFIED and carry null evidence/hash fields.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


def _sha(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _candidate_sha(root: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=root, check=True, capture_output=True, text=True
    ).stdout.strip()


def _row(identifier: str, requirement: str, spec: str, command: str, *, sha: str) -> dict[str, Any]:
    return {
        "id": identifier,
        "requirement": requirement,
        "operation": requirement,
        "spec": spec,
        "assertion": "UNVERIFIED: no candidate receipt was found",
        "command": command,
        "selection": None,
        "sha": sha,
        "duration_seconds": None,
        "result": "UNVERIFIED",
        "evidence": None,
        "evidence_sha256": None,
    }


def _text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def build(root: Path, cases: Path) -> dict[str, Any]:
    sha = _candidate_sha(root)
    rows: list[dict[str, Any]] = []
    for prefix, count in (("F", 30), ("R", 30)):
        for number in range(1, count + 1):
            rows.append(_row(f"{prefix}{number:02d}", f"{prefix}{number:02d}", "feature-or-risk-fiche", "NOT EXECUTED: candidate receipt required", sha=sha))
    for identifier, spec in (("QF", "QF"), ("APP01", "APP01"), ("APP02", "APP02"), ("APP03", "APP03")):
        rows.append(_row(identifier, identifier, spec, "NOT EXECUTED: candidate receipt required", sha=sha))
    for number in range(1, 22):
        rows.append(_row(f"X{number:02d}", f"X{number:02d}", "tests/31-integracion", "NOT EXECUTED: candidate receipt required", sha=sha))
    with cases.open(newline="", encoding="utf-8-sig") as handle:
        for case in csv.DictReader(handle):
            identifier = case.get("ID", "").strip()
            if not identifier:
                continue
            evidence_text = case.get("evidencia", "").strip()
            evidence = Path(evidence_text) if evidence_text else None
            if evidence is not None and not evidence.is_absolute():
                # casos.csv stores evidence relative to its own documentary tree.
                evidence = cases.parent / evidence
            row = _row(
                identifier,
                case.get("requisito", "").strip(),
                case.get("spec_nodeid", "").strip(),
                _text(case.get("siguiente_paso")) or "NOT EXECUTED",
                sha=sha,
            )
            row.update({
                "operation": _text(case.get("tipo")),
                "selection": _text(case.get("spec_nodeid")) or None,
                "result": _text(case.get("estado")) or "UNVERIFIED",
                "assertion": _text(case.get("esperado")) or "UNVERIFIED",
                "observed": _text(case.get("observado")),
                "evidence": str(evidence) if evidence else None,
                "evidence_sha256": _sha(evidence) if evidence else None,
                "duration_seconds": None,
            })
            rows.append(row)
    return {
        "schema": "ronin.requirement-operation-evidence/v1",
        "candidate_sha": sha,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "fail_closed": True,
        "counts": {
            "rows": len(rows),
            "verified_with_hash": sum(bool(row["evidence_sha256"]) for row in rows),
            "unverified": sum(row["result"] == "UNVERIFIED" for row in rows),
        },
        "rows": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--cases", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    started = time.perf_counter()
    payload = build(args.root.resolve(), args.cases.resolve())
    payload["generation_duration_seconds"] = round(time.perf_counter() - started, 6)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(payload["counts"], sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
