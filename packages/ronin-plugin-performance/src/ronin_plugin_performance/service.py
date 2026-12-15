"""Application service exposed by the Performance Studio job contribution."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .analyzer import analyze_run
from .correlation import compare_runs, correlate
from .guardrails import sanitize_run
from .policy import PerformancePolicy


def analyze_performance(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Produce one complete, UI-ready report from current and optional baseline runs."""
    if not isinstance(payload, Mapping):
        raise ValueError("performance analysis request body must be an object")
    current = payload.get("run", payload)
    current, current_metadata = sanitize_run(current)
    result = analyze_run(current, PerformancePolicy.from_mapping(payload.get("policy")))
    result["correlation"] = correlate(current)
    baseline = payload.get("baseline")
    baseline_metadata = None
    if baseline is not None:
        baseline, baseline_metadata = sanitize_run(baseline)
        result["regression"] = compare_runs(current, baseline)
    else:
        result["regression"] = None
    warnings = list(current_metadata["warnings"])
    metadata_limits: dict[str, Any] = {"current": current_metadata["limits"]}
    dropped_fields = current_metadata["redaction"]["dropped_fields"]
    path_fields_redacted = current_metadata["redaction"]["path_fields_redacted"]
    if baseline_metadata is not None:
        warnings.extend(f"baseline: {warning}" for warning in baseline_metadata["warnings"])
        metadata_limits["baseline"] = baseline_metadata["limits"]
        dropped_fields += baseline_metadata["redaction"]["dropped_fields"]
        path_fields_redacted += baseline_metadata["redaction"]["path_fields_redacted"]
    result["analysis_metadata"] = {
        "partial": current_metadata["partial"]
        or bool(baseline_metadata and baseline_metadata["partial"]),
        "warnings": warnings[:100],
        "limits": metadata_limits,
        "redaction": {
            "mode": "allowlist",
            "dropped_fields": dropped_fields,
            "path_fields_redacted": path_fields_redacted,
        },
    }
    result["best_practices"] = [
        {
            "id": "partition-sizing",
            "title": "Size partitions from observed task and shuffle metrics",
            "when": "always",
            "source": "stage metrics",
        },
        {
            "id": "early-pruning",
            "title": "Filter and project before wide transformations",
            "when": "shuffle-pressure",
            "source": "shuffle metrics",
        },
        {
            "id": "file-compaction",
            "title": "Compact small files and avoid over-partitioned writes",
            "when": "small-files",
            "source": "asset metrics",
        },
        {
            "id": "runtime-overhead",
            "title": "Keep instrumentation bounded and inspect dropped snapshots",
            "when": "runtime telemetry",
            "source": "MadMamba/MadLava metadata",
        },
    ]
    return result


def analyze_http(*, body: object = None, **_: object) -> dict[str, Any]:
    """Adapt Ronin's route invocation envelope to the application service."""
    if not isinstance(body, Mapping):
        raise ValueError("performance analysis request body must be an object")
    return analyze_performance(body)
