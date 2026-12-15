"""Bounded, redacted preparation of untrusted Performance Studio input."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

SCHEMA = "ronin.performance-run/v1"


@dataclass(frozen=True, slots=True)
class PerformanceLimits:
    """Limits applied before analysis or report correlation."""

    max_stages: int = 10_000
    max_tasks_per_stage: int = 10_000
    max_assets: int = 10_000
    max_runtimes: int = 1_000
    max_relationships: int = 10_000
    max_text_chars: int = 256

    def __post_init__(self) -> None:
        if any(
            not isinstance(value, int) or isinstance(value, bool) or value < 1
            for value in (
                self.max_stages,
                self.max_tasks_per_stage,
                self.max_assets,
                self.max_runtimes,
                self.max_relationships,
                self.max_text_chars,
            )
        ):
            raise ValueError("performance input limits must be positive integers")


DEFAULT_LIMITS = PerformanceLimits()

_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(\b(?:access[_-]?key|api[_-]?key|authorization|credential|password|passwd|"
    r"secret|token)\b\s*[:=]\s*)([^\s,;}&]+)"
)
_BEARER = re.compile(r"(?i)(\bbearer\s+)([^\s,;]+)")
_URL_USERINFO = re.compile(r"(?i)(https?://)([^/@\s]+):([^/@\s]+)@")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def redact_text(value: Any, *, limit: int = DEFAULT_LIMITS.max_text_chars) -> str:
    """Return bounded text with common credential material removed."""

    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("text limit must be a positive integer")
    if value is None:
        return ""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return "[redacted]"
    text = _CONTROL_CHARS.sub(" ", str(value)).strip()
    text = _URL_USERINFO.sub(r"\1[redacted]@", text)
    text = _SECRET_ASSIGNMENT.sub(r"\1[redacted]", text)
    text = _BEARER.sub(r"\1[redacted]", text)
    if len(text) > limit:
        return f"{text[: limit - 1]}…"
    return text


def safe_identifier(value: Any, *, fallback: str = "unknown", limit: int = 256) -> str:
    """Return a stable display identifier without copying path-like secrets."""

    text = redact_text(value, limit=limit)
    if not text:
        return fallback
    if "/" in text or "\\" in text:
        text = text.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return text or fallback


def nonnegative_float(value: Any, *, field: str, default: float | None = None) -> float | None:
    """Coerce a metric while rejecting values that cannot be represented safely."""

    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a finite non-negative number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} must be a finite non-negative number") from exc
    if not math.isfinite(number) or number < 0:
        raise ValueError(f"{field} must be a finite non-negative number")
    return number


def nonnegative_int(value: Any, *, field: str, default: int | None = None) -> int | None:
    """Coerce a count/byte value without accepting booleans or fractional values."""

    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a non-negative integer")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{field} must be a non-negative integer") from exc
    if not math.isfinite(number) or number < 0 or not number.is_integer():
        raise ValueError(f"{field} must be a non-negative integer")
    return int(number)


def _array(value: Any, *, field: str) -> Sequence[Any]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{field} must be an array")
    return value


def _bounded(values: Sequence[Any], limit: int) -> tuple[Sequence[Any], bool]:
    return values[:limit], len(values) > limit


def _safe_warnings(value: Any, *, limit: int) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [redact_text(item, limit=limit) for item in value[:100] if item is not None]


def _safe_metric_fields(
    value: Mapping[str, Any],
    *,
    fields: tuple[str, ...],
    integer_fields: tuple[str, ...],
    prefix: str,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for field in fields:
        if field not in value:
            continue
        if field in integer_fields:
            result[field] = nonnegative_int(value[field], field=f"{prefix}.{field}")
        else:
            result[field] = nonnegative_float(value[field], field=f"{prefix}.{field}")
    return result


def _sanitize_task(task: Any, *, index: int, stage_id: str) -> dict[str, Any] | None:
    if not isinstance(task, Mapping):
        return None
    result: dict[str, Any] = {}
    if "id" in task:
        result["id"] = safe_identifier(task["id"], fallback=f"task-{index}")
    if "duration_ms" in task:
        result["duration_ms"] = nonnegative_float(
            task["duration_ms"], field=f"stages[{stage_id}].tasks[{index}].duration_ms"
        )
    return result


def _sanitize_stage(
    stage: Any,
    *,
    index: int,
    limits: PerformanceLimits,
    warnings: list[str],
    redactions: dict[str, int],
) -> dict[str, Any] | None:
    if not isinstance(stage, Mapping):
        warnings.append(f"stages[{index}] was ignored because it is not an object")
        return None
    stage_id = safe_identifier(
        stage.get("id"), fallback=f"stage-{index}", limit=limits.max_text_chars
    )
    result: dict[str, Any] = {"id": stage_id}
    result.update(
        _safe_metric_fields(
            stage,
            fields=(
                "duration_ms",
                "shuffle_read_bytes",
                "shuffle_write_bytes",
                "spill_memory_bytes",
                "spill_disk_bytes",
                "gc_time_ms",
                "method_count",
                "task_count",
            ),
            integer_fields=(
                "shuffle_read_bytes",
                "shuffle_write_bytes",
                "spill_memory_bytes",
                "spill_disk_bytes",
                "method_count",
                "task_count",
            ),
            prefix=f"stages[{index}]",
        )
    )
    tasks = _array(stage.get("tasks"), field=f"stages[{index}].tasks")
    bounded_tasks, truncated = _bounded(tasks, limits.max_tasks_per_stage)
    if truncated:
        warnings.append(f"stage {stage_id} tasks were truncated at {limits.max_tasks_per_stage}")
    normalized_tasks = []
    for task_index, task in enumerate(bounded_tasks):
        normalized = _sanitize_task(task, index=task_index, stage_id=stage_id)
        if normalized is not None:
            normalized_tasks.append(normalized)
        else:
            warnings.append(
                f"stage {stage_id} task {task_index} was ignored because it is not an object"
            )
    if tasks:
        result["tasks"] = normalized_tasks
    for field in ("asset_ids", "method_ids"):
        values = _array(stage.get(field), field=f"stages[{index}].{field}")
        bounded_values, truncated = _bounded(values, limits.max_relationships)
        if truncated:
            warnings.append(
                f"stage {stage_id} {field} were truncated at {limits.max_relationships}"
            )
        result[field] = [
            safe_identifier(item, fallback="unknown", limit=limits.max_text_chars)
            for item in bounded_values
        ]
    if "runtime_id" in stage:
        result["runtime_id"] = safe_identifier(
            stage["runtime_id"], fallback="unknown", limit=limits.max_text_chars
        )
    allowed_fields = {
        "id",
        "duration_ms",
        "shuffle_read_bytes",
        "shuffle_write_bytes",
        "spill_memory_bytes",
        "spill_disk_bytes",
        "gc_time_ms",
        "method_count",
        "task_count",
        "tasks",
        "asset_ids",
        "method_ids",
        "runtime_id",
    }
    redactions["dropped_fields"] += sum(1 for field in stage if field not in allowed_fields)
    return result


def _sanitize_asset(
    asset: Any, *, index: int, limits: PerformanceLimits, redactions: dict[str, int]
) -> dict[str, Any] | None:
    if not isinstance(asset, Mapping):
        return None
    raw_id = asset.get("id", asset.get("path", f"asset-{index}"))
    result: dict[str, Any] = {
        "id": safe_identifier(
            raw_id, fallback=f"asset-{index}", limit=limits.max_text_chars
        )
    }
    result.update(
        _safe_metric_fields(
            asset,
            fields=(
                "file_count",
                "bytes",
                "average_file_bytes",
                "min_file_bytes",
                "max_file_bytes",
                "max_files",
                "max_depth",
            ),
            integer_fields=(
                "file_count",
                "bytes",
                "max_files",
                "max_depth",
            ),
            prefix=f"assets[{index}]",
        )
    )
    if "truncated" in asset:
        if not isinstance(asset["truncated"], bool):
            raise ValueError(f"assets[{index}].truncated must be a boolean")
        result["truncated"] = asset["truncated"]
    if "partial" in asset:
        if not isinstance(asset["partial"], bool):
            raise ValueError(f"assets[{index}].partial must be a boolean")
        result["partial"] = asset["partial"]
    if "path" in asset:
        redactions["path_fields_redacted"] += 1
    allowed_fields = {
        "id",
        "path",
        "file_count",
        "bytes",
        "average_file_bytes",
        "min_file_bytes",
        "max_file_bytes",
        "truncated",
        "partial",
        "max_files",
        "max_depth",
    }
    redactions["dropped_fields"] += sum(1 for field in asset if field not in allowed_fields)
    if "path" in asset:
        redactions["dropped_fields"] += 1
    return result


def _sanitize_runtime(
    runtime: Any, *, index: int, limits: PerformanceLimits, redactions: dict[str, int]
) -> dict[str, Any] | None:
    if not isinstance(runtime, Mapping):
        return None
    result: dict[str, Any] = {
        "id": safe_identifier(
            runtime.get("id", runtime.get("runtime", f"runtime-{index}")),
            fallback=f"runtime-{index}",
            limit=limits.max_text_chars,
        )
    }
    for field in ("runtime", "version"):
        if field in runtime:
            result[field] = redact_text(runtime[field], limit=limits.max_text_chars)
    redactions["dropped_fields"] += sum(
        1 for field in runtime if field not in {"id", "runtime", "version"}
    )
    return result


def sanitize_run(
    run: Mapping[str, Any], *, limits: PerformanceLimits = DEFAULT_LIMITS
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Allow-list and bound a normalized run before it reaches analysis/reporting."""

    if not isinstance(run, Mapping):
        raise ValueError("performance payload requires a run object")
    supplied_schema = run.get("schema")
    if supplied_schema is not None and supplied_schema != SCHEMA:
        raise ValueError("unsupported performance run schema")
    warnings = _safe_warnings(run.get("warnings"), limit=limits.max_text_chars)
    if supplied_schema is None:
        warnings.append("input schema was omitted; treated as ronin.performance-run/v1")
    if run.get("partial") is not None and not isinstance(run.get("partial"), bool):
        raise ValueError("performance run partial flag must be a boolean")
    redactions = {"dropped_fields": 0, "path_fields_redacted": 0}
    stages = _array(run.get("stages"), field="stages")
    assets = _array(run.get("assets"), field="assets")
    runtimes = _array(run.get("runtimes"), field="runtimes")
    bounded_stages, stages_truncated = _bounded(stages, limits.max_stages)
    bounded_assets, assets_truncated = _bounded(assets, limits.max_assets)
    bounded_runtimes, runtimes_truncated = _bounded(runtimes, limits.max_runtimes)
    if stages_truncated:
        warnings.append(f"stages were truncated at {limits.max_stages}")
    if assets_truncated:
        warnings.append(f"assets were truncated at {limits.max_assets}")
    if runtimes_truncated:
        warnings.append(f"runtimes were truncated at {limits.max_runtimes}")
    normalized_stages = []
    for index, value in enumerate(bounded_stages):
        stage = _sanitize_stage(
            value,
            index=index,
            limits=limits,
            warnings=warnings,
            redactions=redactions,
        )
        if stage is not None:
            normalized_stages.append(stage)
    normalized_assets = []
    for index, value in enumerate(bounded_assets):
        asset = _sanitize_asset(value, index=index, limits=limits, redactions=redactions)
        if asset is not None:
            normalized_assets.append(asset)
    normalized_runtimes = []
    for index, value in enumerate(bounded_runtimes):
        runtime = _sanitize_runtime(
            value, index=index, limits=limits, redactions=redactions
        )
        if runtime is not None:
            normalized_runtimes.append(runtime)
    normalized: dict[str, Any] = {
        "schema": SCHEMA,
        "stages": normalized_stages,
        "assets": normalized_assets,
        "runtimes": normalized_runtimes,
    }
    for field in ("run_id", "source"):
        if field in run:
            normalized[field] = (
                safe_identifier(run[field], limit=limits.max_text_chars)
                if field == "run_id"
                else redact_text(run[field], limit=limits.max_text_chars)
            )
    redactions["dropped_fields"] += sum(
        1
        for field in run
        if field
        not in {"schema", "run_id", "source", "stages", "assets", "runtimes", "warnings", "partial"}
    )
    partial = (
        bool(run.get("partial", False))
        or bool(warnings)
        or stages_truncated
        or assets_truncated
        or runtimes_truncated
    )
    metadata = {
        "partial": partial,
        "warnings": warnings[:100],
        "limits": {
            "max_stages": limits.max_stages,
            "max_tasks_per_stage": limits.max_tasks_per_stage,
            "max_assets": limits.max_assets,
            "max_runtimes": limits.max_runtimes,
            "max_relationships": limits.max_relationships,
            "stages_seen": len(stages),
            "stages_included": len(normalized_stages),
            "assets_seen": len(assets),
            "assets_included": len(normalized_assets),
            "runtimes_seen": len(runtimes),
            "runtimes_included": len(normalized_runtimes),
        },
        "redaction": {"mode": "allowlist", **redactions},
    }
    return normalized, metadata


__all__ = [
    "DEFAULT_LIMITS",
    "PerformanceLimits",
    "SCHEMA",
    "nonnegative_float",
    "nonnegative_int",
    "redact_text",
    "safe_identifier",
    "sanitize_run",
]
