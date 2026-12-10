"""Strict, fail-closed audit of the historical qualification receipt corpus."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ACCEPTED_SCHEMAS = {
    "ronin.candidate-receipt/v1",
    "ronin.daily-receipt/v1",
    "ronin.family-receipt/v1",
}
REQUIRED_FIELDS = {
    "ronin.candidate-receipt/v1": {"schema", "phase", "status", "execution_date", "repository"},
    "ronin.daily-receipt/v1": {
        "schema",
        "phase",
        "date",
        "status",
        "candidate_sha",
        "implementation_commit_sha",
        "evidence",
        "handoff",
    },
    "ronin.family-receipt/v1": {"schema"},
}


@dataclass
class AuditResult:
    analyzed: int = 0
    valid: int = 0
    invalid: int = 0
    counts: Counter[str] = field(default_factory=Counter)
    invalid_files: list[dict[str, str]] = field(default_factory=list)
    broken_references: list[dict[str, str]] = field(default_factory=list)
    unresolved_shas: list[dict[str, str]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "analyzed": self.analyzed,
            "valid": self.valid,
            "invalid": self.invalid,
            "counts": dict(sorted(self.counts.items())),
            "invalid_files": self.invalid_files,
            "broken_references": self.broken_references,
            "unresolved_shas": self.unresolved_shas,
        }


def _is_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA_RE.fullmatch(value))


def _git_resolves(repo: Path, sha: str) -> bool:
    git = shutil.which("git")
    if git is None:
        return False
    result = subprocess.run(  # noqa: S603
        [git, "-C", str(repo), "cat-file", "-e", f"{sha}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0


def _record_reference(result: AuditResult, path: Path, field: str, value: str, repo: Path) -> None:
    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = repo / candidate
    if not candidate.is_file():
        result.broken_references.append(
            {"file": str(path), "field": field, "reference": value}
        )


def _validate_receipt(path: Path, value: Any, repo: Path, result: AuditResult) -> str | None:
    if not isinstance(value, dict):
        return "top-level JSON value must be an object"
    schema = value.get("schema")
    if not isinstance(schema, str) or not schema:
        result.counts["legacy_without_schema"] += 1
        return "missing schema"
    if schema not in ACCEPTED_SCHEMAS:
        result.counts["schema_incorrect"] += 1
        return f"unsupported schema: {schema}"
    missing = sorted(REQUIRED_FIELDS[schema] - value.keys())
    if missing:
        return "missing required fields: " + ", ".join(missing)

    if schema == "ronin.candidate-receipt/v1":
        repository = value.get("repository")
        if not isinstance(repository, dict):
            return "repository must be an object"
        source_sha = repository.get("candidate_source_sha")
        if not isinstance(source_sha, str) or not _is_sha(source_sha):
            return "repository.candidate_source_sha must be a full SHA"
        if not _git_resolves(repo, source_sha):
            result.unresolved_shas.append(
                {"file": str(path), "field": "repository.candidate_source_sha", "sha": source_sha}
            )
            return "repository.candidate_source_sha does not resolve in repository"
        implementation = value.get("implementation")
        if isinstance(implementation, dict):
            code_sha = implementation.get("code_commit")
            if code_sha is not None and not _is_sha(code_sha):
                return "implementation.code_commit must be a full SHA when present"
        evidence = value.get("evidence")
        if isinstance(evidence, dict):
            for name, item in evidence.items():
                if isinstance(item, dict) and isinstance(item.get("path"), str):
                    _record_reference(result, path, f"evidence.{name}.path", item["path"], repo)
                elif name.endswith("directory") and isinstance(item, str):
                    _record_reference(result, path, f"evidence.{name}", item, repo)
    elif schema == "ronin.daily-receipt/v1":
        for field_name in ("candidate_sha", "implementation_commit_sha"):
            sha = value.get(field_name)
            if not isinstance(sha, str) or not _is_sha(sha):
                return f"{field_name} must be a full SHA"
            if not _git_resolves(repo, sha):
                result.unresolved_shas.append({"file": str(path), "field": field_name, "sha": sha})
                return f"{field_name} does not resolve in repository"
        for field_name in ("evidence", "handoff"):
            reference = value.get(field_name)
            if not isinstance(reference, str) or not reference.strip():
                return f"{field_name} must be a non-empty path"
            _record_reference(result, path, field_name, reference, repo)
    return None


def audit(repo: Path) -> AuditResult:
    root = repo / "docs" / "qualification"
    result = AuditResult()
    if not root.is_dir():
        result.counts["qualification_directory_missing"] += 1
        result.invalid = 1
        result.invalid_files.append({"file": str(root), "reason": "directory missing"})
        return result
    for path in sorted(root.rglob("*.json")):
        result.analyzed += 1
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            result.invalid += 1
            result.counts["json_invalid"] += 1
            result.invalid_files.append({"file": str(path), "reason": str(exc)})
            continue
        reason = _validate_receipt(path, value, repo, result)
        if reason is None:
            result.valid += 1
            result.counts["valid"] += 1
        else:
            result.invalid += 1
            result.counts["invalid"] += 1
            result.invalid_files.append({"file": str(path), "reason": reason})
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    result = audit(args.repo.resolve())
    payload = result.as_dict()
    if args.as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            json.dumps(
                {key: payload[key] for key in ("analyzed", "valid", "invalid", "counts")},
                indent=2,
                sort_keys=True,
            )
        )
        print(f"broken_references={len(result.broken_references)}")
        print(f"unresolved_shas={len(result.unresolved_shas)}")
    return (
        0
        if result.invalid == 0 and not result.broken_references and not result.unresolved_shas
        else 1
    )


if __name__ == "__main__":
    raise SystemExit(main())
