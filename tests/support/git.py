"""Deterministic Git helpers for tests.

The qualification environment can inject ``GIT_*`` configuration variables.
Tests that create temporary repositories must not inherit those repository or
configuration overrides, and failures should retain enough stderr to diagnose
the exact Git invocation.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path


def clean_git_environment() -> dict[str, str]:
    """Return an environment with ambient Git configuration disabled."""

    environment = os.environ.copy()
    for name in tuple(environment):
        if name.startswith("GIT_") or name in {"GCM_INTERACTIVE", "SSH_ASKPASS"}:
            environment.pop(name, None)
    environment.update(
        {
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GCM_INTERACTIVE": "Never",
        }
    )
    return environment


def run_git(path: Path, *args: str) -> str:
    """Run Git in ``path`` with a clean environment and useful diagnostics."""

    executable = shutil.which("git") or "git"
    result = subprocess.run(  # noqa: S603 - fixed executable and arguments
        (executable, "-C", str(path), *args),
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        env=clean_git_environment(),
    )
    return result.stdout.strip()
