"""Correlation and regression primitives for Performance Studio."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .guardrails import safe_identifier

_ASSET_FIELDS = (
    "id",
    "file_count",
    "bytes",
    "average_file_bytes",
    "min_file_bytes",
    "max_file_bytes",
    "truncated",
    "partial",
    "max_files",
    "max_depth",
)
_RUNTIME_FIELDS = ("id", "runtime", "version")


def _project(value: Mapping[str, Any], fields: tuple[str, ...]) -> dict[str, Any]:
    result = {field: value[field] for field in fields if field in value}
    if "id" in result:
        result["id"] = safe_identifier(result["id"])
    for field in ("runtime", "version"):
        if field in result:
            result[field] = safe_identifier(result[field])
    return result


def correlate(run: Mapping[str, Any]) -> dict[str, Any]:
    """Attach asset/runtime context to each stage without inventing lineage."""
    raw_assets = run.get("assets", [])
    raw_runtimes = run.get("runtimes", [])
    assets = {
        safe_identifier(a.get("id", a.get("path", ""))): _project(a, _ASSET_FIELDS)
        for a in (raw_assets if isinstance(raw_assets, (list, tuple)) else [])
        if isinstance(a, Mapping)
    }
    runtimes = {
        safe_identifier(r.get("id", r.get("runtime", ""))): _project(r, _RUNTIME_FIELDS)
        for r in (raw_runtimes if isinstance(raw_runtimes, (list, tuple)) else [])
        if isinstance(r, Mapping)
    }
    rows = []
    stages = run.get("stages", [])
    for stage in stages if isinstance(stages, (list, tuple)) else []:
        if not isinstance(stage, Mapping):
            continue
        raw_asset_ids = stage.get("asset_ids", [])
        asset_ids = [
            safe_identifier(x)
            for x in raw_asset_ids
            if x is not None
        ] if isinstance(raw_asset_ids, (list, tuple)) else []
        runtime_id = stage.get("runtime_id")
        raw_method_ids = stage.get("method_ids", [])
        rows.append(
            {
                "stage_id": safe_identifier(stage.get("id")),
                "asset_ids": asset_ids,
                "assets": [assets[x] for x in asset_ids if x in assets],
                "runtime_id": safe_identifier(runtime_id) if runtime_id is not None else None,
                "runtime": (
                    runtimes.get(safe_identifier(runtime_id))
                    if runtime_id is not None
                    else None
                ),
                "method_ids": [
                    safe_identifier(x) for x in raw_method_ids if x is not None
                ] if isinstance(raw_method_ids, (list, tuple)) else [],
            }
        )
    return {
        "schema": "ronin.performance-correlation/v1",
        "run_id": safe_identifier(run["run_id"]) if run.get("run_id") is not None else None,
        "rows": rows,
    }


def compare_runs(
    current: Mapping[str, Any],
    baseline: Mapping[str, Any],
    *,
    duration_regression: float = 0.20,
    shuffle_regression: float = 0.25,
) -> dict[str, Any]:
    """Compare stage aggregates and emit explainable regressions."""
    old = {str(s.get("id")): s for s in baseline.get("stages", []) if isinstance(s, Mapping)}
    changes = []
    for stage in current.get("stages", []):
        if not isinstance(stage, Mapping) or str(stage.get("id")) not in old:
            continue
        previous = old[str(stage.get("id"))]
        duration_old = float(previous.get("duration_ms", 0) or 0)
        duration_new = float(stage.get("duration_ms", 0) or 0)
        shuffle_old = float(previous.get("shuffle_read_bytes", 0) or 0) + float(
            previous.get("shuffle_write_bytes", 0) or 0
        )
        shuffle_new = float(stage.get("shuffle_read_bytes", 0) or 0) + float(
            stage.get("shuffle_write_bytes", 0) or 0
        )
        duration_delta = round(duration_new / duration_old - 1, 6) if duration_old else None
        shuffle_delta = round(shuffle_new / shuffle_old - 1, 6) if shuffle_old else None
        if (duration_delta is not None and duration_delta >= duration_regression) or (
            shuffle_delta is not None and shuffle_delta >= shuffle_regression
        ):
            changes.append(
                {
                    "stage_id": safe_identifier(stage.get("id")),
                    "duration_delta": duration_delta,
                    "shuffle_delta": shuffle_delta,
                    "baseline_duration_ms": duration_old,
                    "current_duration_ms": duration_new,
                }
            )
    return {
        "schema": "ronin.performance-regression/v1",
        "run_id": safe_identifier(current["run_id"]) if current.get("run_id") is not None else None,
        "baseline_run_id": safe_identifier(baseline["run_id"])
        if baseline.get("run_id") is not None
        else None,
        "regressions": changes,
        "has_regressions": bool(changes),
    }
