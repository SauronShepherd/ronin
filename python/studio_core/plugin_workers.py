"""Provider-neutral protocol contracts for isolated plugin workers."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


MAX_WORKER_PAYLOAD_BYTES = 16 * 1024 * 1024
MAX_WORKER_HEARTBEAT_SECONDS = 5 * 60
MAX_WORKER_EXECUTION_TIMEOUT_SECONDS = 24 * 60 * 60


class WorkerProtocolError(ValueError):
    """Invalid worker handshake or message."""


class WorkerErrorCode(StrEnum):
    TRANSIENT = "transient"
    PERMANENT = "permanent"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"
    PROTOCOL = "protocol"
    RESOURCE_LIMIT = "resource_limit"


@dataclass(frozen=True, slots=True)
class WorkerLimits:
    max_payload_bytes: int = 1024 * 1024
    heartbeat_seconds: int = 15
    execution_timeout_seconds: int = 3600

    def validate(self) -> None:
        limits = (
            self.max_payload_bytes,
            self.heartbeat_seconds,
            self.execution_timeout_seconds,
        )
        if any(not isinstance(value, int) or isinstance(value, bool) for value in limits):
            raise WorkerProtocolError("worker limits must be integers")
        if any(value < 1 for value in limits[:2]):
            raise WorkerProtocolError("worker payload and heartbeat limits must be positive")
        if self.execution_timeout_seconds < 1:
            raise WorkerProtocolError("worker execution timeout must be positive")
        if self.execution_timeout_seconds < self.heartbeat_seconds:
            raise WorkerProtocolError("execution timeout must cover heartbeat interval")
        if self.max_payload_bytes > MAX_WORKER_PAYLOAD_BYTES:
            raise WorkerProtocolError("worker payload limit exceeds host maximum")
        if self.heartbeat_seconds > MAX_WORKER_HEARTBEAT_SECONDS:
            raise WorkerProtocolError("worker heartbeat interval exceeds host maximum")
        if self.execution_timeout_seconds > MAX_WORKER_EXECUTION_TIMEOUT_SECONDS:
            raise WorkerProtocolError("worker execution timeout exceeds host maximum")


@dataclass(frozen=True, slots=True)
class WorkerHandshake:
    protocol: str
    plugin_id: str
    plugin_version: str
    capabilities: tuple[str, ...] = ()
    limits: WorkerLimits = WorkerLimits()

    def validate(self, *, expected_protocol: str = "1.0") -> None:
        if self.protocol != expected_protocol:
            raise WorkerProtocolError(
                f"unsupported worker protocol {self.protocol}; expected {expected_protocol}"
            )
        if (
            not isinstance(self.plugin_id, str)
            or not self.plugin_id.strip()
            or not isinstance(self.plugin_version, str)
            or not self.plugin_version.strip()
        ):
            raise WorkerProtocolError("worker handshake requires plugin identity")
        if any(
            not isinstance(capability, str)
            or not capability.strip()
            or capability != capability.strip()
            for capability in self.capabilities
        ):
            raise WorkerProtocolError("worker handshake has invalid capabilities")
        if len(set(self.capabilities)) != len(self.capabilities):
            raise WorkerProtocolError("worker handshake has duplicate capabilities")
        self.limits.validate()


@dataclass(frozen=True, slots=True)
class WorkerMessage:
    kind: str
    request_id: str
    payload: dict[str, Any] = field(default_factory=dict)

    def validate(self, *, limits: WorkerLimits) -> None:
        limits.validate()
        if self.kind not in {"execute", "heartbeat", "cancel", "result", "error"}:
            raise WorkerProtocolError(f"unsupported worker message kind: {self.kind}")
        if (
            not isinstance(self.request_id, str)
            or not self.request_id.strip()
            or not isinstance(self.payload, dict)
        ):
            raise WorkerProtocolError("worker message requires request_id and payload")
        import json

        try:
            encoded = json.dumps(self.payload, separators=(",", ":")).encode("utf-8")
        except (TypeError, ValueError, OverflowError) as exc:
            raise WorkerProtocolError("worker message payload must be JSON serializable") from exc
        if len(encoded) > limits.max_payload_bytes:
            raise WorkerProtocolError("worker message exceeds payload limit")


@dataclass(frozen=True, slots=True)
class WorkerError:
    code: WorkerErrorCode
    message: str
    retryable: bool

    def validate(self) -> None:
        if not self.message or self.message != self.message.strip():
            raise WorkerProtocolError("worker error message must be trimmed")
        if self.retryable != (self.code is WorkerErrorCode.TRANSIENT):
            raise WorkerProtocolError("worker retryability does not match error code")


__all__ = (
    "WorkerError",
    "WorkerErrorCode",
    "WorkerHandshake",
    "WorkerLimits",
    "WorkerMessage",
    "WorkerProtocolError",
    "MAX_WORKER_EXECUTION_TIMEOUT_SECONDS",
    "MAX_WORKER_HEARTBEAT_SECONDS",
    "MAX_WORKER_PAYLOAD_BYTES",
)
