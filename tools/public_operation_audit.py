"""Reconcile the public OpenAPI operations with the static Studio surface scan.

This report is deliberately conservative: an operation is not API-only merely
because the scanner did not find a literal call. Unresolved operations remain a
release-blocking classification until a contract owner supplies evidence.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def classify(operation: str, source: str) -> tuple[str, str]:
    path = operation.split(" ", 1)[1]
    literal = path
    while "{" in literal:
        start = literal.index("{")
        end = literal.index("}", start)
        literal = literal[:start] + literal[end + 1 :]
    if source.find(literal.rstrip("/")) >= 0:
        return (
            "detection_incorrect_dynamic_or_normalization",
            "route prefix/literal occurs in Studio source; scanner needs dynamic-route evidence",
        )
    if (
        path.startswith("/v1/platform/")
        or path.startswith("/v1/data-engineering/")
        or path.endswith("/artifact")
        or path.startswith("/v1/cloud-studio/")
    ):
        return (
            "api_only_justified_candidate",
            "operational/backend or artifact endpoint; requires public-contract justification",
        )
    if path.startswith("/v1/synthetic-data-studio/"):
        return "ui_pending_candidate", "public Govern Studio family without static invocation evidence"
    return "unclassified_blocking", "no direct evidence for API-only, obsolete, excluded, or UI status"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("surface_report", type=Path)
    parser.add_argument("--source-root", type=Path, default=Path("web/js"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = json.loads(args.surface_report.read_text(encoding="utf-8"))
    source = "\n".join(p.read_text(encoding="utf-8") for p in args.source_root.rglob("*.js"))
    rows = []
    for item in report["operations"]:
        if item["classification"] == "studio_implemented":
            category, basis = "studio_implemented", "matched by static Studio invocation scan"
        else:
            category, basis = classify(item["operation"], source)
        rows.append({"operation": item["operation"], "classification": category, "basis": basis})
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["classification"]] = counts.get(row["classification"], 0) + 1
    output = {
        "schema_version": 1,
        "source_surface_report": str(args.surface_report),
        "published_operations": len(rows),
        "counts": counts,
        "release_rule": "unclassified_blocking is not a PASS and requires explicit evidence",
        "operations": rows,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(counts, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
