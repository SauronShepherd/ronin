"""Hardened local OCI/Docker execution behind the kernel executor boundary."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol, cast, runtime_checkable

from studio_kernel import (
    CancellationSignal,
    CellExecutionRequest,
    CellExecutionResult,
    ExecutionAttemptId,
    ExecutionEvidenceReference,
    ExecutorIsolation,
    redact_sensitive_text,
)

_IMMUTABLE_IMAGE = re.compile(r"^(?:[^\s]+@)?sha256:[0-9a-f]{64}$")
_CPU_LIMIT = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_MEMORY_LIMIT = re.compile(r"^[1-9][0-9]*[kKmMgG]$")
_CONTAINER_USER = re.compile(r"^[1-9][0-9]*:[1-9][0-9]*$")
_READ_CHUNK_BYTES = 64 * 1024
_TRUNCATED_OUTPUT = "[OUTPUT TRUNCATED]"
_CONTAINER_TMPFS = "/tmp:rw,noexec,nosuid,nodev,size=64m"  # noqa: S108
_CONTAINER_WORKDIR = "/tmp"  # noqa: S108
_RESOURCE_CONTROL_PREFIX = "RONIN_RESOURCE_V1\t"
_RESOURCE_CONTROL_MAX_BYTES = 16 * 1024
_RESOURCE_SCHEMA = "ronin.container-resource-observation/v1"
_MEASUREMENT_SCOPE = "observed_cgroup_usage_and_enforced_limits"
_RESOURCE_WRAPPER = r"""
exec 3>&2
exec 2>&1

read_v2_cpu() {
    usage=
    while IFS=" " read -r key value rest; do
        if [ "$key" = "usage_usec" ]; then
            usage=$value
        fi
    done < /sys/fs/cgroup/cpu.stat || return 1
    [ -n "$usage" ] || return 1
    printf "%s" "$usage"
}

read_value() {
    IFS= read -r value < "$1" || return 1
    [ -n "$value" ] || return 1
    printf "%s" "$value"
}

source_name=
scale=
cpu_start=
if [ -r /sys/fs/cgroup/cpu.stat ] && [ -r /sys/fs/cgroup/memory.peak ]; then
    cpu_start=$(read_v2_cpu) && source_name=cgroup_v2 && scale=1000000
elif [ -r /sys/fs/cgroup/cpuacct/cpuacct.usage ] \
    && [ -r /sys/fs/cgroup/memory/memory.max_usage_in_bytes ]; then
    cpu_start=$(read_value /sys/fs/cgroup/cpuacct/cpuacct.usage) \
        && source_name=cgroup_v1 \
        && scale=1000000000
fi

"$@" 3>&-
returncode=$?

cpu_end=
memory_peak=
if [ "$source_name" = cgroup_v2 ]; then
    cpu_end=$(read_v2_cpu) || cpu_end=
    memory_peak=$(read_value /sys/fs/cgroup/memory.peak) || memory_peak=
elif [ "$source_name" = cgroup_v1 ]; then
    cpu_end=$(read_value /sys/fs/cgroup/cpuacct/cpuacct.usage) || cpu_end=
    memory_peak=$(read_value /sys/fs/cgroup/memory/memory.max_usage_in_bytes) || memory_peak=
fi

if [ -n "$source_name" ] && [ -n "$cpu_start" ] && [ -n "$cpu_end" ] && [ -n "$memory_peak" ]; then
    printf "RONIN_RESOURCE_V1\tavailable\t%s\t%s\t%s\t%s\t%s\n" \
        "$source_name" "$cpu_start" "$cpu_end" "$scale" "$memory_peak" >&3
elif [ -z "$source_name" ]; then
    printf "RONIN_RESOURCE_V1\tunavailable\tcgroup_metrics_unavailable\n" >&3
else
    printf "RONIN_RESOURCE_V1\tunavailable\tfinal_cgroup_metrics_unavailable\n" >&3
fi
exec 3>&-
exit "$returncode"
""".strip()


def _require_single_line(value: str, name: str) -> None:
    if not value or value.strip() != value or "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError(f"{name} must be non-empty, trimmed, NUL-free, and single-line")


@dataclass(frozen=True, slots=True)
class ContainerExecutionLimits:
    """Explicit container ceilings; these are limits, not observed resource usage."""

    cpus: str = "1.0"
    memory: str = "512m"
    pids: int = 128
    nofile: int = 1024
    timeout_seconds: float = 300.0

    def __post_init__(self) -> None:
        if not _CPU_LIMIT.fullmatch(self.cpus) or float(self.cpus) <= 0:
            raise ValueError("container CPU limit must be a positive decimal")
        if not _MEMORY_LIMIT.fullmatch(self.memory):
            raise ValueError("container memory limit must include an explicit k/m/g Docker unit")
        if self.pids < 1:
            raise ValueError("container PID limit must be positive")
        if self.nofile < 1:
            raise ValueError("container nofile limit must be positive")
        if self.timeout_seconds <= 0:
            raise ValueError("container timeout must be positive")


@dataclass(frozen=True, slots=True)
class ContainerExecutorConfig:
    """Immutable local container execution configuration."""

    image: str
    limits: ContainerExecutionLimits = field(default_factory=ContainerExecutionLimits)
    engine: str = "docker"
    user: str = "65532:65532"
    command: tuple[str, ...] = ("python", "-I", "-")

    def __post_init__(self) -> None:
        _require_single_line(self.image, "container image")
        if not _IMMUTABLE_IMAGE.fullmatch(self.image):
            raise ValueError("container image must use an immutable sha256 digest or image id")
        _require_single_line(self.engine, "container engine")
        _require_single_line(self.user, "container user")
        if not _CONTAINER_USER.fullmatch(self.user):
            raise ValueError("container user must be an explicit non-root numeric uid:gid")
        if not self.command:
            raise ValueError("container command must not be empty")
        for argument in self.command:
            _require_single_line(argument, "container command argument")


@dataclass(frozen=True, slots=True)
class CleanupObservation:
    status: str
    attempts: int
    returncodes: tuple[int, ...]
    inspection_returncodes: tuple[int, ...]
    verified_absent: bool | None
    verification: str


@dataclass(frozen=True, slots=True)
class CommandOutcome:
    returncode: int
    output: str
    cancelled: bool
    timed_out: bool
    duration_ms: int
    control_output: str = ""
    started_unix_ns: int | None = None
    finished_unix_ns: int | None = None
    cleanup_status: str | None = None
    cleanup_attempts: int = 0
    cleanup_returncodes: tuple[int, ...] = ()
    cleanup_inspection_returncodes: tuple[int, ...] = ()
    cleanup_verified_absent: bool | None = None
    cleanup_verification: str | None = None


class CancellableCommandRunner(Protocol):
    async def run(
        self,
        args: tuple[str, ...],
        *,
        input_text: str,
        cancellation: CancellationSignal,
        timeout_seconds: float,
        cancellation_args: tuple[str, ...],
    ) -> CommandOutcome: ...


@runtime_checkable
class ResourceControlCommandRunner(CancellableCommandRunner, Protocol):
    async def run_with_control(
        self,
        args: tuple[str, ...],
        *,
        input_text: str,
        cancellation: CancellationSignal,
        timeout_seconds: float,
        cancellation_args: tuple[str, ...],
    ) -> CommandOutcome: ...


@dataclass(frozen=True, slots=True)
class AsyncioCommandRunner:
    """Awaitable subprocess runner with bounded redacted output and hard cancellation."""

    poll_seconds: float = 0.02
    cleanup_timeout_seconds: float = 5.0
    cleanup_retries: int = 2
    max_output_bytes: int = 8 * 1024 * 1024
    max_control_bytes: int = _RESOURCE_CONTROL_MAX_BYTES
    discard_stderr: bool = False
    redact_output: bool = True
    strict_output_utf8: bool = False

    def __post_init__(self) -> None:
        if self.poll_seconds <= 0 or self.cleanup_timeout_seconds <= 0 or self.cleanup_retries < 0:
            raise ValueError("command runner timeouts must be positive")
        if self.max_output_bytes < 1 or self.max_control_bytes < 1:
            raise ValueError("command runner output limits must be positive")

    async def run(
        self,
        args: tuple[str, ...],
        *,
        input_text: str,
        cancellation: CancellationSignal,
        timeout_seconds: float,
        cancellation_args: tuple[str, ...],
    ) -> CommandOutcome:
        return await self._run(
            args,
            input_text=input_text,
            cancellation=cancellation,
            timeout_seconds=timeout_seconds,
            cancellation_args=cancellation_args,
            capture_control=False,
        )

    async def run_with_control(
        self,
        args: tuple[str, ...],
        *,
        input_text: str,
        cancellation: CancellationSignal,
        timeout_seconds: float,
        cancellation_args: tuple[str, ...],
    ) -> CommandOutcome:
        return await self._run(
            args,
            input_text=input_text,
            cancellation=cancellation,
            timeout_seconds=timeout_seconds,
            cancellation_args=cancellation_args,
            capture_control=True,
        )

    async def _run(
        self,
        args: tuple[str, ...],
        *,
        input_text: str,
        cancellation: CancellationSignal,
        timeout_seconds: float,
        cancellation_args: tuple[str, ...],
        capture_control: bool,
    ) -> CommandOutcome:
        if not args or not cancellation_args:
            raise ValueError("execution and cancellation commands must be non-empty")
        started = time.monotonic()
        started_unix_ns = time.time_ns()
        stderr_target = (
            asyncio.subprocess.PIPE
            if capture_control
            else asyncio.subprocess.DEVNULL
            if self.discard_stderr
            else asyncio.subprocess.STDOUT
        )
        process = await asyncio.create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=stderr_target,
        )
        # The execution budget applies to the child after it has been
        # launched.  Process creation can transiently take several seconds
        # on a busy Windows host (for example while the event loop is
        # servicing other subprocess transports); charging that scheduling
        # delay to the child makes short commands fail closed as timeouts
        # even though they completed immediately once started.
        execution_started = time.monotonic()
        stdin = cast(asyncio.StreamWriter, process.stdin)
        stdout = cast(asyncio.StreamReader, process.stdout)
        output_task = asyncio.create_task(self._collect_stream(stdout, self.max_output_bytes))
        control_task: asyncio.Task[tuple[bytes, bool]] | None = None
        if capture_control:
            stderr = cast(asyncio.StreamReader, process.stderr)
            control_task = asyncio.create_task(self._collect_stream(stderr, self.max_control_bytes))
        wait_task = asyncio.create_task(process.wait())
        completed_normally = False
        cleanup_observation: CleanupObservation | None = None
        try:
            if input_text:
                stdin.write(input_text.encode())
                with contextlib.suppress(ConnectionResetError):
                    await stdin.drain()
                    # A short-lived command may exit before the input pipe is
                    # drained (notably on Windows); its stdout/stderr remain the
                    # authoritative outcome and are collected below.
                    pass
            stdin.close()
            cancelled = False
            timed_out = False
            needs_cleanup = False
            while not wait_task.done():
                cancelled = cancellation.is_cancelled
                # On Windows the Proactor event loop can deliver the process
                # wait callback substantially later than the child actually
                # exits when the host is under load (coverage and the full
                # suite make this particularly visible).  Poll the native
                # Popen handle as a fallback so a completed short command is
                # not mistaken for a timeout merely because its callback is
                # queued behind other subprocess transports.
                if self._poll_returncode(process) is not None:
                    break
                elapsed = time.monotonic() - execution_started
                timed_out = elapsed >= timeout_seconds
                if cancelled or timed_out:
                    needs_cleanup = True
                    break
                await asyncio.sleep(self.poll_seconds)
            if needs_cleanup:
                cleanup_observation = await self._cleanup(cancellation_args)
                if process.returncode is None:
                    process.kill()
            returncode = await asyncio.shield(wait_task)
            raw_output, truncated = await asyncio.shield(output_task)
            control_output = ""
            if control_task is not None:
                raw_control, control_truncated = await asyncio.shield(control_task)
                raw_output, control_output, control_loss = self._separate_control(
                    raw_output, raw_control, control_truncated
                )
                truncated = truncated or control_loss
            duration_ms = max(0, int((time.monotonic() - started) * 1000))
            output = self._format_output(raw_output, truncated)
            finished_unix_ns = time.time_ns()
            completed_normally = True
            return CommandOutcome(
                returncode,
                output,
                cancelled,
                timed_out,
                duration_ms,
                control_output,
                started_unix_ns,
                finished_unix_ns,
                cleanup_status=(
                    cleanup_observation.status if cleanup_observation is not None else None
                ),
                cleanup_attempts=(
                    cleanup_observation.attempts if cleanup_observation is not None else 0
                ),
                cleanup_returncodes=(
                    cleanup_observation.returncodes if cleanup_observation is not None else ()
                ),
                cleanup_inspection_returncodes=(
                    cleanup_observation.inspection_returncodes
                    if cleanup_observation is not None
                    else ()
                ),
                cleanup_verified_absent=(
                    cleanup_observation.verified_absent if cleanup_observation is not None else None
                ),
                cleanup_verification=(
                    cleanup_observation.verification if cleanup_observation is not None else None
                ),
            )
        finally:
            if not completed_normally:
                stream_tasks = (
                    (output_task,) if control_task is None else (output_task, control_task)
                )
                await self._reap_process(process, wait_task, stream_tasks, cancellation_args)

    @staticmethod
    def _poll_returncode(process: asyncio.subprocess.Process) -> int | None:
        """Return a completed child code even if asyncio's callback is delayed.

        ``asyncio.subprocess.Process.returncode`` is populated by the event-loop
        transport.  The Windows transport also keeps the underlying
        ``asyncio.windows_utils.Popen`` object, whose public ``poll`` method
        queries the native process handle directly.  Keep the transport access
        guarded so Unix and lightweight test doubles continue to use the
        portable ``returncode`` attribute only.
        """

        returncode = process.returncode
        if returncode is not None:
            return returncode
        # POSIX child watchers reap the native process themselves.  Calling
        # Popen.poll() here can race with that watcher: one side consumes the
        # wait status and asyncio reports the synthetic code 255 to the other.
        # The fallback is needed only for Windows' Proactor callback delay.
        if os.name != "nt":
            return None
        transport = getattr(process, "_transport", None)
        native_process = getattr(transport, "_proc", None)
        poll = getattr(native_process, "poll", None)
        if callable(poll):
            return cast(int | None, poll())
        return None

    def _separate_control(
        self,
        raw_output: bytes,
        raw_control: bytes,
        control_truncated: bool,
    ) -> tuple[bytes, str, bool]:
        if control_truncated:
            return raw_output + raw_control, "", True
        prefix = _RESOURCE_CONTROL_PREFIX.encode("utf-8")
        control_lines: list[bytes] = []
        diagnostics: list[bytes] = []
        for line in raw_control.splitlines(keepends=True):
            if line.startswith(prefix):
                control_lines.append(line)
            else:
                diagnostics.append(line)
        control_output = (
            b"".join(control_lines).decode("utf-8", errors="replace").replace("\r\n", "\n")
        )
        return raw_output + b"".join(diagnostics), control_output, False

    def _format_output(self, raw_output: bytes, truncated: bool) -> str:
        decoded = raw_output.decode(
            "utf-8", errors="strict" if self.strict_output_utf8 else "replace"
        )
        output = redact_sensitive_text(decoded) if self.redact_output else decoded
        if not truncated:
            return output
        if output != decoded:
            return _TRUNCATED_OUTPUT
        marker = f"\n{_TRUNCATED_OUTPUT}"
        if self.max_output_bytes <= len(marker):
            return _TRUNCATED_OUTPUT[: self.max_output_bytes]
        prefix_limit = self.max_output_bytes - len(marker)
        return output[:prefix_limit] + marker

    async def _reap_process(
        self,
        process: asyncio.subprocess.Process,
        wait_task: asyncio.Task[int],
        stream_tasks: tuple[asyncio.Task[tuple[bytes, bool]], ...],
        cancellation_args: tuple[str, ...],
    ) -> None:
        try:
            await self._cleanup(cancellation_args)
        finally:
            if process.returncode is None:
                process.kill()
            await asyncio.gather(wait_task, return_exceptions=True)
            for task in stream_tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*stream_tasks, return_exceptions=True)

    async def _reap_after_task_cancellation(
        self,
        process: asyncio.subprocess.Process,
        wait_task: asyncio.Task[int],
        stream_tasks: tuple[asyncio.Task[tuple[bytes, bool]], ...],
        cancellation_args: tuple[str, ...],
    ) -> None:
        await self._reap_process(process, wait_task, stream_tasks, cancellation_args)

    @staticmethod
    async def _collect_stream(stream: asyncio.StreamReader, limit: int) -> tuple[bytes, bool]:
        captured = bytearray()
        truncated = False
        while chunk := await stream.read(_READ_CHUNK_BYTES):
            remaining = max(0, limit - len(captured))
            captured.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated = True
        return bytes(captured), truncated

    @staticmethod
    def _docker_cleanup_target(args: tuple[str, ...]) -> str | None:
        if len(args) < 4 or args[1] != "rm" or args[2] not in {"-f", "--force"}:
            return None
        executable = Path(args[0]).name.casefold()
        if executable not in {"docker", "docker.exe"}:
            return None
        target = args[3]
        if target and all(part not in target for part in ("\x00", "\r", "\n")):
            return target
        return None

    async def _verify_docker_absent(
        self, args: tuple[str, ...], target: str
    ) -> tuple[bool, int | None, str]:
        inspect = await asyncio.create_subprocess_exec(
            args[0],
            "inspect",
            "--type",
            "container",
            target,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            inspection_returncode = await asyncio.wait_for(
                inspect.wait(), timeout=self.cleanup_timeout_seconds
            )
            stdout = cast(asyncio.StreamReader | None, inspect.stdout)
            output = (
                b""
                if stdout is None
                else await asyncio.wait_for(stdout.read(), timeout=self.cleanup_timeout_seconds)
            )
        except TimeoutError:
            inspect.kill()
            await inspect.wait()
            return False, inspect.returncode, "inspection_timeout"
        message = output.decode("utf-8", errors="replace").casefold()
        if inspection_returncode == 0:
            return False, inspection_returncode, "resource_still_present"
        if any(
            marker in message for marker in ("no such object", "no such container", "not found")
        ):
            return True, inspection_returncode, "resource_absent"
        return False, inspection_returncode, "inspection_failed"

    async def _cleanup(self, args: tuple[str, ...]) -> CleanupObservation:
        target = self._docker_cleanup_target(args)
        returncodes: list[int] = []
        inspection_returncodes: list[int] = []
        verification = "command_not_run"
        timed_out = False
        max_attempts = self.cleanup_retries + 1
        for attempt in range(1, max_attempts + 1):
            try:
                cleanup = await asyncio.create_subprocess_exec(
                    *args,
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
            except OSError:
                returncodes.append(-1)
                verification = "cleanup_spawn_failed"
                if attempt < max_attempts:
                    await asyncio.sleep(self.poll_seconds)
                    continue
                return CleanupObservation(
                    "failed",
                    attempt,
                    tuple(returncodes),
                    tuple(inspection_returncodes),
                    False if target is not None else None,
                    verification,
                )
            attempt_timed_out = False
            try:
                returncode = await asyncio.wait_for(
                    cleanup.wait(), timeout=self.cleanup_timeout_seconds
                )
            except TimeoutError:
                attempt_timed_out = True
                timed_out = True
                cleanup.kill()
                await cleanup.wait()
                returncode = cleanup.returncode if cleanup.returncode is not None else -1
            returncodes.append(returncode)
            if target is not None:
                verified, inspection_returncode, verification = await self._verify_docker_absent(
                    args, target
                )
                if inspection_returncode is not None:
                    inspection_returncodes.append(inspection_returncode)
                if verified:
                    return CleanupObservation(
                        "verified",
                        attempt,
                        tuple(returncodes),
                        tuple(inspection_returncodes),
                        True,
                        verification,
                    )
            elif not attempt_timed_out and returncode == 0:
                return CleanupObservation(
                    "completed",
                    attempt,
                    tuple(returncodes),
                    tuple(inspection_returncodes),
                    None,
                    "command_succeeded_no_resource_verifier",
                )
            if attempt < max_attempts:
                await asyncio.sleep(self.poll_seconds)
        return CleanupObservation(
            "timed_out" if timed_out else "failed",
            max_attempts,
            tuple(returncodes),
            tuple(inspection_returncodes),
            False if target is not None else None,
            verification,
        )


class ExecutionEvidenceStore(Protocol):
    def persist_json(
        self,
        kind: str,
        attempt_id: ExecutionAttemptId,
        cell: CellExecutionRequest,
        payload: dict[str, object],
    ) -> ExecutionEvidenceReference: ...


@dataclass(frozen=True, slots=True)
class LocalExecutionEvidenceStore:
    """File-fsynced local evidence store addressed through opaque local-evidence references."""

    root: Path

    def persist_json(
        self,
        kind: str,
        attempt_id: ExecutionAttemptId,
        cell: CellExecutionRequest,
        payload: dict[str, object],
    ) -> ExecutionEvidenceReference:
        if kind not in {"log", "resource"}:
            raise ValueError("local container evidence store supports log/resource evidence only")
        evidence_kind = cast(Literal["log", "resource"], kind)
        attempt_key = hashlib.sha256(str(attempt_id).encode()).hexdigest()[:24]
        cell_key = hashlib.sha256(str(cell.cell_id).encode()).hexdigest()[:24]
        directory = self.root / attempt_key / cell_key
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{kind}.json"
        temporary = directory / f".{kind}.json.tmp"
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(target)
        return ExecutionEvidenceReference(
            evidence_kind, f"local-evidence://{attempt_key}/{cell_key}/{kind}.json"
        )


def _unavailable_observation(outcome: CommandOutcome, reason: str) -> dict[str, object]:
    return {
        "schema": _RESOURCE_SCHEMA,
        "availability": "unavailable",
        "cpu_seconds": None,
        "memory_peak_bytes": None,
        "measurement_source": "unavailable",
        "measurement_window": {
            "started_unix_ns": outcome.started_unix_ns,
            "finished_unix_ns": outcome.finished_unix_ns,
        },
        "units": {"cpu_seconds": "seconds", "memory_peak_bytes": "bytes"},
        "unavailable_reason": reason,
    }


def _observed_resources(
    outcome: CommandOutcome, *, unavailable_reason: str | None = None
) -> dict[str, object]:
    if outcome.cancelled:
        return _unavailable_observation(outcome, "execution_cancelled_before_final_measurement")
    if outcome.timed_out:
        return _unavailable_observation(outcome, "execution_timed_out_before_final_measurement")
    if unavailable_reason is not None:
        return _unavailable_observation(outcome, unavailable_reason)

    lines = [line for line in outcome.control_output.splitlines() if line]
    if not lines:
        return _unavailable_observation(outcome, "resource_measurement_frame_missing")
    if len(lines) != 1 or not lines[0].startswith(_RESOURCE_CONTROL_PREFIX):
        return _unavailable_observation(outcome, "resource_measurement_frame_invalid")
    fields = lines[0].split("\t")
    if len(fields) == 3 and fields[1] == "unavailable":
        reason = fields[2]
        if reason not in {"cgroup_metrics_unavailable", "final_cgroup_metrics_unavailable"}:
            return _unavailable_observation(outcome, "resource_measurement_frame_invalid")
        return _unavailable_observation(outcome, reason)
    if len(fields) != 7 or fields[1] != "available":
        return _unavailable_observation(outcome, "resource_measurement_frame_invalid")

    source = fields[2]
    if source not in {"cgroup_v1", "cgroup_v2"}:
        return _unavailable_observation(outcome, "resource_measurement_frame_invalid")
    try:
        cpu_start = int(fields[3])
        cpu_end = int(fields[4])
        cpu_scale = int(fields[5])
        memory_peak = int(fields[6])
    except ValueError:
        return _unavailable_observation(outcome, "resource_measurement_frame_invalid")
    if (
        cpu_start < 0
        or cpu_end < cpu_start
        or cpu_scale not in {1_000_000, 1_000_000_000}
        or memory_peak <= 0
        or (source == "cgroup_v2" and cpu_scale != 1_000_000)
        or (source == "cgroup_v1" and cpu_scale != 1_000_000_000)
        or outcome.started_unix_ns is None
        or outcome.finished_unix_ns is None
        or outcome.finished_unix_ns < outcome.started_unix_ns
    ):
        return _unavailable_observation(outcome, "resource_measurement_frame_invalid")
    return {
        "schema": _RESOURCE_SCHEMA,
        "availability": "available",
        "cpu_seconds": round((cpu_end - cpu_start) / cpu_scale, 9),
        "memory_peak_bytes": memory_peak,
        "measurement_source": source,
        "measurement_window": {
            "started_unix_ns": outcome.started_unix_ns,
            "finished_unix_ns": outcome.finished_unix_ns,
        },
        "units": {"cpu_seconds": "seconds", "memory_peak_bytes": "bytes"},
        "unavailable_reason": None,
    }


@dataclass(slots=True)
class DockerContainerKernelExecutor:
    """Execute prepared Python cells in a hardened, immutable-image Docker container."""

    config: ContainerExecutorConfig
    attempt_id: ExecutionAttemptId
    evidence_store: ExecutionEvidenceStore
    runner: CancellableCommandRunner = field(default_factory=AsyncioCommandRunner)
    engine_path: str | None = None
    run_id: str | None = None

    @property
    def isolation(self) -> ExecutorIsolation:
        return ExecutorIsolation(
            "container",
            True,
            True,
            True,
            "tested",
            "ronin/docker-isolation",
            "1",
            self.config.image,
            "qualification://docker/real-adversarial-v1",
        )

    def _engine(self) -> str | None:
        if self.engine_path is not None:
            return self.engine_path
        return shutil.which(self.config.engine)

    def _container_name(self, cell: CellExecutionRequest) -> str:
        identity = f"{self.attempt_id}:{cell.cell_id}".encode()
        return "ronin-" + hashlib.sha256(identity).hexdigest()[:32]

    def _measurement_unavailable_reason(self) -> str | None:
        if self.config.limits.pids < 2:
            return "pids_limit_prevents_measurement_supervisor"
        if not isinstance(self.runner, ResourceControlCommandRunner):
            return "runner_control_channel_unavailable"
        return None

    def _docker_args(
        self,
        engine: str,
        cell: CellExecutionRequest,
        *,
        measurement_enabled: bool = True,
    ) -> tuple[str, ...]:
        limits = self.config.limits
        return (
            engine,
            "run",
            "--rm",
            "--name",
            self._container_name(cell),
            *(("--label", f"io.ronin.run-id={self.run_id}") if self.run_id is not None else ()),
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(limits.pids),
            "--memory",
            limits.memory,
            "--memory-swap",
            limits.memory,
            "--ulimit",
            f"nofile={limits.nofile}:{limits.nofile}",
            "--cpus",
            limits.cpus,
            "--user",
            self.config.user,
            "--tmpfs",
            _CONTAINER_TMPFS,
            "--workdir",
            _CONTAINER_WORKDIR,
            "-i",
            self.config.image,
            *(
                ("/bin/sh", "-c", _RESOURCE_WRAPPER, "--", *self.config.command)
                if measurement_enabled
                else self.config.command
            ),
        )

    async def execute(
        self,
        cell: CellExecutionRequest,
        cancellation: CancellationSignal,
    ) -> CellExecutionResult:
        if cancellation.is_cancelled:
            return CellExecutionResult(cell.cell_id, "cancelled")
        if cell.language.casefold() != "python":
            return CellExecutionResult(
                cell.cell_id, "failed", "kernel.container.language_unsupported"
            )
        engine = self._engine()
        if engine is None:
            return CellExecutionResult(
                cell.cell_id, "failed", "kernel.container.engine_unavailable"
            )
        name = self._container_name(cell)
        measurement_unavailable_reason = self._measurement_unavailable_reason()
        measurement_enabled = measurement_unavailable_reason is None
        args = self._docker_args(engine, cell, measurement_enabled=measurement_enabled)
        if measurement_enabled:
            control_runner = cast(ResourceControlCommandRunner, self.runner)
            outcome = await control_runner.run_with_control(
                args,
                input_text=cell.executable_source,
                cancellation=cancellation,
                timeout_seconds=self.config.limits.timeout_seconds,
                cancellation_args=(engine, "rm", "-f", name),
            )
        else:
            outcome = await self.runner.run(
                args,
                input_text=cell.executable_source,
                cancellation=cancellation,
                timeout_seconds=self.config.limits.timeout_seconds,
                cancellation_args=(engine, "rm", "-f", name),
            )
        log_ref = self.evidence_store.persist_json(
            "log",
            self.attempt_id,
            cell,
            {
                "container_name": name,
                "output": redact_sensitive_text(outcome.output),
                "returncode": outcome.returncode,
                "cleanup": {
                    "status": outcome.cleanup_status,
                    "attempts": outcome.cleanup_attempts,
                    "returncodes": list(outcome.cleanup_returncodes),
                    "inspection_returncodes": list(outcome.cleanup_inspection_returncodes),
                    "verified_absent": outcome.cleanup_verified_absent,
                    "verification": outcome.cleanup_verification,
                },
            },
        )
        resource_ref = self.evidence_store.persist_json(
            "resource",
            self.attempt_id,
            cell,
            {
                "container_name": name,
                "duration_ms": outcome.duration_ms,
                "limits": {
                    "cpus": self.config.limits.cpus,
                    "memory": self.config.limits.memory,
                    "memory_swap": self.config.limits.memory,
                    "pids": self.config.limits.pids,
                    "nofile": self.config.limits.nofile,
                },
                "observed": _observed_resources(
                    outcome, unavailable_reason=measurement_unavailable_reason
                ),
                "instrumentation": {
                    "measurement_supervisor_pids": 1 if measurement_enabled else 0,
                    "effective_container_pids_limit": self.config.limits.pids,
                },
                "execution_identity": {
                    "attempt_id": str(self.attempt_id),
                    "cell_id": str(cell.cell_id),
                    "runtime_image": self.config.image,
                },
                "measurement_scope": (
                    _MEASUREMENT_SCOPE
                    if measurement_enabled
                    else "duration_and_enforced_limits_only"
                ),
            },
        )
        evidence = (log_ref, resource_ref)
        if outcome.cleanup_status in {"failed", "timed_out"}:
            return CellExecutionResult(
                cell.cell_id,
                "failed",
                "kernel.container.cleanup_failed",
                evidence,
            )
        if outcome.cancelled:
            return CellExecutionResult(cell.cell_id, "cancelled", evidence=evidence)
        if outcome.timed_out:
            return CellExecutionResult(cell.cell_id, "failed", "kernel.container.timeout", evidence)
        if outcome.returncode != 0:
            return CellExecutionResult(
                cell.cell_id, "failed", "kernel.container.nonzero_exit", evidence
            )
        return CellExecutionResult(cell.cell_id, "succeeded", evidence=evidence)
