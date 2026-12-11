"""Bounded local observability buffer with payload redaction."""

from __future__ import annotations

import json
import math
import re
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from threading import Lock
from time import monotonic
from typing import Any
from uuid import uuid4

_MAX_RECORDS = 100_000
_MAX_TEXT_BYTES = 16_384
_MAX_ATTRIBUTE_BYTES = 65_536
_MAX_ATTRIBUTE_ITEMS = 64
_SENSITIVE = frozenset(
    {
        "authorization",
        "password",
        "passwd",
        "secret",
        "token",
        "credential",
        "api_key",
        "apikey",
        "private_key",
    }
)
_BEARER_PATTERN = re.compile(r"(?i)(\bbearer\s+)([^\s,;]+)")
_SECRET_ASSIGNMENT_PATTERN = re.compile(
    r"(?i)\b(authorization|password|passwd|secret|token|credential|api[_-]?key)\b"
    r"\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)"
)


def _safe_text(value: object, name: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or "\n" in value
        or "\r" in value
    ):
        raise ValueError(f"{name} must be non-empty and single-line")
    if "\x00" in value:
        raise ValueError(f"{name} must not contain NUL")
    if len(value.encode("utf-8")) > _MAX_TEXT_BYTES:
        raise ValueError(f"{name} exceeds the {_MAX_TEXT_BYTES}-byte limit")
    return value


def _finite_number(value: object, name: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise ValueError(f"{name} must be finite")
    try:
        converted = float(value)
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"{name} must be finite") from exc
    if not math.isfinite(converted):
        raise ValueError(f"{name} must be finite")
    return converted


def _redact_text(value: str) -> str:
    value = _BEARER_PATTERN.sub(lambda match: f"{match.group(1)}[REDACTED]", value)
    return _SECRET_ASSIGNMENT_PATTERN.sub(
        lambda match: f"{match.group(1)}=[REDACTED]", value
    )


def _sensitive_key(value: object) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", str(value).casefold()).strip("_")
    return normalized in _SENSITIVE or any(
        part in normalized.split("_") for part in _SENSITIVE
    )


def _redact(value: object) -> object:
    if isinstance(value, dict):
        return {
            str(key): "[REDACTED]" if _sensitive_key(key) else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _redacted_attributes(value: dict[str, object]) -> dict[str, object]:
    if len(value) > _MAX_ATTRIBUTE_ITEMS:
        raise ValueError("observability attributes exceed the item limit")
    redacted = _redact(value)
    if not isinstance(redacted, dict):
        raise TypeError("redacted attributes must remain an object")
    try:
        encoded = json.dumps(
            redacted,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("observability attributes must be JSON-compatible") from exc
    if len(encoded) > _MAX_ATTRIBUTE_BYTES:
        raise ValueError("observability attributes exceed the byte limit")
    return redacted


@dataclass(frozen=True, slots=True)
class LocalLogEntry:
    occurred_at: str
    level: str
    message: str
    plugin_id: str
    attributes: dict[str, object]


@dataclass(frozen=True, slots=True)
class LocalTraceSpan:
    started_at: str
    trace_id: str
    span_id: str
    operation: str
    plugin_id: str
    duration_ms: float
    attributes: dict[str, object]


@dataclass(frozen=True, slots=True)
class LocalMetric:
    observed_at: str
    name: str
    value: float
    plugin_id: str
    attributes: dict[str, object]


class LocalObservabilityBuffer:
    def __init__(self, *, max_records: int = 10_000) -> None:
        if (
            not isinstance(max_records, int)
            or isinstance(max_records, bool)
            or not 1 <= max_records <= _MAX_RECORDS
        ):
            raise ValueError(f"max_records must be an integer between 1 and {_MAX_RECORDS}")
        self._max_records = max_records
        self._logs: list[LocalLogEntry] = []
        self._traces: list[LocalTraceSpan] = []
        self._metrics: list[LocalMetric] = []
        self._lock = Lock()

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat().replace("+00:00", "Z")

    def log(
        self,
        level: str,
        message: str,
        plugin_id: str,
        attributes: dict[str, object] | None = None,
    ) -> None:
        if level not in {"debug", "info", "warning", "error"}:
            raise ValueError("invalid local log entry")
        message = _safe_text(message, "log message")
        plugin_id = _safe_text(plugin_id, "plugin_id")
        entry = LocalLogEntry(
            self._now(),
            level,
            _redact_text(message.strip()),
            plugin_id,
            _redacted_attributes(attributes or {}),
        )
        with self._lock:
            self._logs.append(entry)
            del self._logs[: max(0, len(self._logs) - self._max_records)]

    def trace(
        self,
        trace_id: str,
        span_id: str,
        operation: str,
        plugin_id: str,
        duration_ms: float,
        attributes: dict[str, object] | None = None,
    ) -> None:
        if not trace_id or not span_id:
            raise ValueError("invalid local trace span")
        trace_id = _safe_text(trace_id, "trace_id")
        span_id = _safe_text(span_id, "span_id")
        operation = _safe_text(operation, "trace operation")
        plugin_id = _safe_text(plugin_id, "plugin_id")
        duration_ms = _finite_number(duration_ms, "trace duration")
        if duration_ms < 0 or duration_ms > 86_400_000:
            raise ValueError("invalid local trace span")
        entry = LocalTraceSpan(
            self._now(),
            trace_id,
            span_id,
            operation.strip(),
            plugin_id,
            duration_ms,
            _redacted_attributes(attributes or {}),
        )
        with self._lock:
            self._traces.append(entry)
            del self._traces[: max(0, len(self._traces) - self._max_records)]

    def metric(
        self,
        name: str,
        value: float,
        plugin_id: str,
        attributes: dict[str, object] | None = None,
    ) -> None:
        name = _safe_text(name, "metric name")
        plugin_id = _safe_text(plugin_id, "plugin_id")
        value = _finite_number(value, "metric value")
        entry = LocalMetric(
            self._now(),
            name.strip(),
            float(value),
            plugin_id,
            _redacted_attributes(attributes or {}),
        )
        with self._lock:
            self._metrics.append(entry)
            del self._metrics[: max(0, len(self._metrics) - self._max_records)]

    def logs(self, *, limit: int = 100) -> tuple[dict[str, Any], ...]:
        limit = self._limit(limit)
        with self._lock:
            items = tuple(self._logs[-limit:])
        return tuple(asdict(item) for item in items)

    def traces(self, *, limit: int = 100) -> tuple[dict[str, Any], ...]:
        limit = self._limit(limit)
        with self._lock:
            items = tuple(self._traces[-limit:])
        return tuple(asdict(item) for item in items)

    def metrics(self, *, limit: int = 100) -> tuple[dict[str, Any], ...]:
        limit = self._limit(limit)
        with self._lock:
            items = tuple(self._metrics[-limit:])
        return tuple(asdict(item) for item in items)

    @staticmethod
    def _limit(limit: int) -> int:
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 1000:
            raise ValueError("observability limit must be between 1 and 1000")
        return limit


class LocalObservability:
    """Namespaced local telemetry facade intended for plugin consumers.

    The facade owns the plugin identity, so extensions cannot accidentally emit
    records attributed to another plugin. It deliberately has no exporter or
    network dependency; the host decides how the shared local buffer is read.
    """

    def __init__(self, plugin_id: str, buffer: LocalObservabilityBuffer) -> None:
        self.plugin_id = _safe_text(plugin_id, "plugin_id")
        self.buffer = buffer

    def log(
        self,
        level: str,
        message: str,
        attributes: dict[str, object] | None = None,
    ) -> None:
        self.buffer.log(level, message, self.plugin_id, attributes)

    def metric(
        self,
        name: str,
        value: float,
        attributes: dict[str, object] | None = None,
    ) -> None:
        self.buffer.metric(name, value, self.plugin_id, attributes)

    @contextmanager
    def span(
        self,
        operation: str,
        attributes: dict[str, object] | None = None,
    ) -> Any:
        trace_id = uuid4().hex
        span_id = uuid4().hex[:16]
        started = monotonic()
        try:
            yield trace_id, span_id
        except BaseException:
            try:
                self.buffer.trace(
                    trace_id,
                    span_id,
                    operation,
                    self.plugin_id,
                    (monotonic() - started) * 1000,
                    attributes,
                )
            except Exception:
                pass
            raise
        else:
            try:
                self.buffer.trace(
                    trace_id,
                    span_id,
                    operation,
                    self.plugin_id,
                    (monotonic() - started) * 1000,
                    attributes,
                )
            except Exception:
                pass
