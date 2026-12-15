"""Provider-neutral execution instrumentation over the telemetry store contract."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from time import monotonic
from typing import TypeVar

from studio_orchestrator import Instant

from .contracts import MetricPoint, TelemetryEvent
from .redaction import redact_sensitive_text

T = TypeVar("T")
_MAX_ERROR_LENGTH = 1024
_MAX_OPERATION_BYTES = 256


def _safe_error(error: Exception) -> str:
    detail = redact_sensitive_text(str(error)).replace("\r", " ").replace("\n", " ").strip()
    if not detail:
        return "execution failed"
    if len(detail) > _MAX_ERROR_LENGTH:
        return detail[: _MAX_ERROR_LENGTH - 3] + "..."
    return detail


def _record_safely(callback: Callable[..., object], payload: object) -> None:
    """Keep telemetry failures from changing the operation's control flow."""

    with suppress(Exception):
        callback(payload)


def instrument_execution(
    operation: str,
    action: Callable[[], T],
    *,
    record_metric: Callable[[MetricPoint], object],
    record_event: Callable[[TelemetryEvent], object],
    observed_at: Instant,
) -> T:
    """Execute an action and emit success/failure telemetry at one boundary."""
    if (
        not isinstance(operation, str)
        or not operation
        or operation != operation.strip()
        or "\n" in operation
        or "\r" in operation
        or "\x00" in operation
        or len(operation.encode("utf-8")) > _MAX_OPERATION_BYTES
    ):
        raise ValueError("operation must be non-empty, trimmed, and at most 256 bytes")
    observed = Instant(observed_at)
    started = monotonic()
    try:
        result = action()
    except Exception as exc:
        _record_safely(
            record_event,
            TelemetryEvent(
                f"execution.{operation}.failed",
                "error",
                observed,
                _safe_error(exc),
                (("operation", operation),),
            ),
        )
        raise
    elapsed_ms = min(int((monotonic() - started) * 1000), 86_400_000)
    _record_safely(
        record_metric,
        MetricPoint(
            f"execution.{operation}.duration_ms",
            float(elapsed_ms),
            "milliseconds",
            "gauge",
            observed,
            (("operation", operation), ("status", "succeeded")),
        ),
    )
    return result


__all__ = ["instrument_execution"]
