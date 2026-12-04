from __future__ import annotations

import asyncio
import sys

import pytest
from studio_kernel import CancellationToken
from studio_runners.container import AsyncioCommandRunner


def test_broken_stdin_reaps_process(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Stdin:
        def write(self, _data: bytes) -> None:
            return None

        async def drain(self) -> None:
            raise BrokenPipeError("child closed stdin")

        def close(self) -> None:
            return None

    class _Stdout:
        async def read(self, _limit: int) -> bytes:
            await asyncio.Event().wait()
            return b""

    class _Process:
        def __init__(self) -> None:
            self.stdin = _Stdin()
            self.stdout = _Stdout()
            self.returncode: int | None = None
            self.killed = False
            self.reaped = False
            self._done = asyncio.Event()

        async def wait(self) -> int:
            await self._done.wait()
            self.reaped = True
            return -9

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9
            self._done.set()

    process = _Process()
    cleanup_calls: list[tuple[str, ...]] = []

    async def fake_create_subprocess_exec(*_args: str, **_kwargs: object) -> _Process:
        return process

    async def fake_cleanup(_self: AsyncioCommandRunner, args: tuple[str, ...]) -> None:
        cleanup_calls.append(args)

    monkeypatch.setattr(
        "studio_runners.container.asyncio.create_subprocess_exec", fake_create_subprocess_exec
    )
    monkeypatch.setattr(AsyncioCommandRunner, "_cleanup", fake_cleanup)

    cleanup_args = ("docker", "rm", "-f", "ronin-test")
    with pytest.raises(BrokenPipeError, match="child closed stdin"):
        asyncio.run(
            AsyncioCommandRunner().run(
                ("docker", "run"),
                input_text="x" * 1024,
                cancellation=CancellationToken(),
                timeout_seconds=60.0,
                cancellation_args=cleanup_args,
            )
        )

    assert cleanup_calls == [cleanup_args]
    assert process.killed is True
    assert process.reaped is True


def test_cleanup_retries_and_verifies_docker_resource_absence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _CleanupProcess:
        def __init__(self, returncode: int) -> None:
            self.returncode = returncode

        async def wait(self) -> int:
            return self.returncode

        def kill(self) -> None:
            return None

    processes = [_CleanupProcess(0), _CleanupProcess(0)]
    verifications = iter(
        (
            (False, 0, "resource_still_present"),
            (True, 1, "resource_absent"),
        )
    )

    async def fake_create_subprocess_exec(*_args: str, **_kwargs: object) -> _CleanupProcess:
        return processes.pop(0)

    async def fake_verify(
        _self: AsyncioCommandRunner, _args: tuple[str, ...], _target: str
    ) -> tuple[bool, int, str]:
        return next(verifications)

    monkeypatch.setattr(
        "studio_runners.container.asyncio.create_subprocess_exec", fake_create_subprocess_exec
    )
    monkeypatch.setattr(AsyncioCommandRunner, "_verify_docker_absent", fake_verify)

    observation = asyncio.run(
        AsyncioCommandRunner(poll_seconds=0.001, cleanup_retries=2)._cleanup(
            ("docker", "rm", "-f", "ronin-test")
        )
    )

    assert observation.status == "verified"
    assert observation.attempts == 2
    assert observation.returncodes == (0, 0)
    assert observation.inspection_returncodes == (0, 1)
    assert observation.verified_absent is True
    assert observation.verification == "resource_absent"


def test_cleanup_fails_after_bounded_retries_when_resource_remains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _CleanupProcess:
        returncode = 1

        async def wait(self) -> int:
            return 1

        def kill(self) -> None:
            return None

    async def fake_create_subprocess_exec(*_args: str, **_kwargs: object) -> _CleanupProcess:
        return _CleanupProcess()

    async def fake_verify(
        _self: AsyncioCommandRunner, _args: tuple[str, ...], _target: str
    ) -> tuple[bool, int, str]:
        return False, 0, "resource_still_present"

    monkeypatch.setattr(
        "studio_runners.container.asyncio.create_subprocess_exec", fake_create_subprocess_exec
    )
    monkeypatch.setattr(AsyncioCommandRunner, "_verify_docker_absent", fake_verify)

    observation = asyncio.run(
        AsyncioCommandRunner(poll_seconds=0.001, cleanup_retries=2)._cleanup(
            ("docker", "rm", "-f", "ronin-test")
        )
    )

    assert observation.status == "failed"
    assert observation.attempts == 3
    assert observation.returncodes == (1, 1, 1)
    assert observation.inspection_returncodes == (0, 0, 0)
    assert observation.verified_absent is False


def test_truncation_keeps_prefix() -> None:
    outcome = asyncio.run(
        AsyncioCommandRunner(max_output_bytes=100).run(
            (sys.executable, "-c", "print('x' * 500, end='')"),
            input_text="",
            cancellation=CancellationToken(),
            timeout_seconds=2.0,
            cancellation_args=(sys.executable, "-c", "pass"),
        )
    )

    assert outcome.returncode == 0
    assert outcome.output.startswith("x" * 20)
    assert outcome.output.endswith("[OUTPUT TRUNCATED]")
    assert len(outcome.output) <= 100


def test_data_protocol_captures_clean_stdout_and_preserves_json_bytes() -> None:
    outcome = asyncio.run(
        AsyncioCommandRunner(
            discard_stderr=True,
            redact_output=False,
            strict_output_utf8=True,
        ).run(
            (
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('diagnostic\\n'); "
                'sys.stdout.write(\'{"password":"secret-value"}\')',
            ),
            input_text="",
            cancellation=CancellationToken(),
            timeout_seconds=2.0,
            cancellation_args=(sys.executable, "-c", "pass"),
        )
    )

    assert outcome.returncode == 0
    assert outcome.output == '{"password":"secret-value"}'


def test_data_protocol_rejects_invalid_utf8() -> None:
    runner = AsyncioCommandRunner(redact_output=False, strict_output_utf8=True)

    with pytest.raises(UnicodeDecodeError):
        runner._format_output(b"\xff", truncated=False)
