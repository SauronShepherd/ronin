"""Strict, fail-closed audit of the historical qualification receipt corpus."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ARCHIVE_SCHEMA = "ronin.qualification-receipt-archive/v1"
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
    is_directory = field.startswith("evidence.") and field.endswith("directory")
    exists = candidate.is_dir() if is_directory else candidate.is_file()
    if not exists:
        result.broken_references.append({"file": str(path), "field": field, "reference": value})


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


def audit(repo: Path, *, scope: str = "all") -> AuditResult:
    """Audit receipts in the selected qualification scope.

    ``all`` remains the strict historical audit used by the existing release
    diagnostics.  The narrower scopes make it possible to validate a current
    candidate or family corpus without treating retained historical daily
    records as current release evidence.
    """
    if scope not in {"all", "candidates", "families", "daily"}:
        raise ValueError(f"unsupported qualification scope: {scope}")
    root = repo / "docs" / "qualification"
    if scope != "all":
        root = root / scope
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


def build_archive_manifest(
    repo: Path, *, audit_result: AuditResult | None = None
) -> dict[str, Any]:
    """Build a derived, non-authoritative manifest without changing receipts."""
    repo = repo.resolve()
    try:
        source_repository_sha = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],  # noqa: S607 - fixed Git executable
            cwd=repo,
            capture_output=True,
            check=True,
            text=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        source_repository_sha = None
    if not SHA_RE.fullmatch(source_repository_sha or ""):
        source_repository_sha = None
    qualification_root = repo / "docs" / "qualification"
    result = audit_result or audit(repo)
    invalid_reasons = {item["file"]: item["reason"] for item in result.invalid_files}
    broken_by_file: dict[str, list[str]] = {}
    for item in result.broken_references:
        broken_by_file.setdefault(item["file"], []).append(
            f"broken reference {item['field']}: {item['reference']}"
        )
    unresolved_by_file: dict[str, list[str]] = {}
    for item in result.unresolved_shas:
        unresolved_by_file.setdefault(item["file"], []).append(
            f"unresolved SHA {item['field']}: {item['sha']}"
        )

    entries: list[dict[str, Any]] = []
    candidates_root = qualification_root / "candidates"
    for path in sorted(qualification_root.rglob("*.json")):
        raw = path.read_bytes()
        relative = path.relative_to(repo).as_posix()
        file_key = str(path)
        parsed: dict[str, Any] | None = None
        parse_reason: str | None = None
        try:
            value = json.loads(raw.decode("utf-8"))
            if isinstance(value, dict):
                parsed = value
            else:
                parse_reason = "top-level JSON value must be an object"
        except (UnicodeError, json.JSONDecodeError) as exc:
            parse_reason = str(exc)

        schema = parsed.get("schema") if parsed else None
        candidate_sha = None
        if parsed:
            if isinstance(parsed.get("candidate_sha"), str):
                candidate_sha = parsed["candidate_sha"]
            elif isinstance(parsed.get("implementation_commit_sha"), str):
                candidate_sha = parsed["implementation_commit_sha"]
            elif isinstance(parsed.get("repository"), dict):
                source_sha = parsed["repository"].get("candidate_source_sha")
                if isinstance(source_sha, str):
                    candidate_sha = source_sha
        date = None
        if parsed:
            for key in ("execution_date", "date"):
                if isinstance(parsed.get(key), str):
                    date = parsed[key]
                    break

        reasons = []
        if parse_reason:
            reasons.append(parse_reason)
        if file_key in invalid_reasons:
            reasons.append(invalid_reasons[file_key])
        reasons.extend(broken_by_file.get(file_key, []))
        reasons.extend(unresolved_by_file.get(file_key, []))
        is_candidate = candidates_root in path.parents
        if parse_reason:
            classification = "corrupt_receipt"
        elif not isinstance(schema, str) or not schema:
            classification = "legacy_without_schema"
        elif schema not in ACCEPTED_SCHEMAS:
            classification = "unsupported_schema"
        elif is_candidate and reasons:
            classification = "candidate_invalid"
        elif is_candidate:
            classification = "candidate_valid"
        elif reasons:
            classification = "historical_unverified"
        else:
            classification = "historical_valid"
        entries.append(
            {
                "path": relative,
                "receipt_sha256": hashlib.sha256(raw).hexdigest(),
                "size": len(raw),
                "schema": schema if isinstance(schema, str) else None,
                "candidate_or_source_sha": candidate_sha,
                "date": date,
                "classification": classification,
                "reason": "; ".join(dict.fromkeys(reasons)) or None,
            }
        )
    return {
        "schema": ARCHIVE_SCHEMA,
        "source_repository_sha": source_repository_sha,
        "retention_status": "proposed_pending_maintainer_approval",
        "source_scope": "docs/qualification/**/*.json",
        "audit": {
            "analyzed": result.analyzed,
            "valid": result.valid,
            "invalid": result.invalid,
            "counts": dict(sorted(result.counts.items())),
            "broken_references": len(result.broken_references),
            "unresolved_shas": len(result.unresolved_shas),
        },
        "entries": entries,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument(
        "--scope",
        choices=("all", "candidates", "families", "daily"),
        default="all",
        help="receipt corpus to audit; the default audits all retained history",
    )
    parser.add_argument(
        "--archive-manifest",
        type=Path,
        help="write a derived archive manifest; this never changes audit exit status",
    )
    args = parser.parse_args(argv)
    result = audit(args.repo.resolve(), scope=args.scope)
    payload = result.as_dict()
    if args.archive_manifest:
        args.archive_manifest.parent.mkdir(parents=True, exist_ok=True)
        args.archive_manifest.write_text(
            json.dumps(
                build_archive_manifest(args.repo.resolve(), audit_result=result),
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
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
