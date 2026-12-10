"""Synchronize observed source metadata in the Public v1 ledgers."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARKDOWN = ROOT / "docs/product/PUBLIC_V1_IMPLEMENTATION_STATUS.md"
MACHINE = ROOT / "docs/product/public-v1-status.json"
MATRIX = ROOT / "docs/product/PUBLIC_V1_CAPABILITY_MATRIX.md"
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")
HEAD_PATTERN = re.compile(r"(?m)^(\*\*Observed source head:\*\* `)[0-9a-f]{40}(` \()[^)]+(\)\.)$")
MATRIX_PATTERN = re.compile(
    r"(?m)^(\*\*Observed source baseline:\*\* `)[0-9a-f]{40}(` \()[^)]+(\).*)$"
)
MAX_LEDGER_AGE_COMMITS = 10


def _git_environment() -> dict[str, str]:
    """Run Git independently of ambient repository/configuration overrides."""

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


def _read_observed() -> tuple[str, str]:
    machine = json.loads(MACHINE.read_text(encoding="utf-8"))
    markdown = MARKDOWN.read_text(encoding="utf-8")
    match = HEAD_PATTERN.search(markdown)
    if match is None:
        raise ValueError("human ledger must contain one observed source head")
    return machine["observed_main_sha"], match.group(0).split("`")[1]


def synchronize(sha: str, observed_at: str) -> None:
    if not SHA_PATTERN.fullmatch(sha):
        raise ValueError("sha must be a 40-character lowercase hexadecimal Git SHA")
    datetime.fromisoformat(observed_at.replace("Z", "+00:00"))
    machine = json.loads(MACHINE.read_text(encoding="utf-8"))
    if machine.get("schema_version") != 1:
        raise ValueError("unsupported Public v1 ledger schema")
    markdown = MARKDOWN.read_text(encoding="utf-8")
    matrix = MATRIX.read_text(encoding="utf-8")
    updated, count = HEAD_PATTERN.subn(
        rf"\g<1>{sha}\g<2>{observed_at[:10]}\g<3>", markdown, count=1
    )
    if count != 1:
        raise ValueError("human ledger must contain one observed source head")
    updated_matrix, matrix_count = MATRIX_PATTERN.subn(
        rf"\g<1>{sha}\g<2>{observed_at[:10]}\g<3>", matrix, count=1
    )
    if matrix_count != 1:
        raise ValueError("capability matrix must contain one observed source baseline")
    machine["observed_main_sha"] = sha
    machine["observed_at"] = observed_at
    MACHINE.write_text(json.dumps(machine, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    MARKDOWN.write_text(updated, encoding="utf-8")
    MATRIX.write_text(updated_matrix, encoding="utf-8")


def check(reference_sha: str | None = None) -> None:
    machine_sha, markdown_sha = _read_observed()
    if machine_sha != markdown_sha:
        raise SystemExit("Public v1 status ledgers disagree on observed source SHA")
    reference_name = "HEAD" if reference_sha is None else "reference"
    if reference_sha is None:
        event_name = os.environ.get("GITHUB_EVENT_NAME")
        event_path = os.environ.get("GITHUB_EVENT_PATH")
        if event_name == "pull_request" and event_path:
            try:
                event = json.loads(Path(event_path).read_text(encoding="utf-8"))
                reference_sha = event["pull_request"]["base"]["sha"]
            except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
                raise SystemExit(
                    "pull request event has no valid base SHA for status check"
                ) from exc
            reference_name = "pull request base"
        else:
            branch = subprocess.run(
                ["git", "branch", "--show-current"],  # noqa: S607 - fixed Git executable
                cwd=ROOT,
                env=_git_environment(),
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            if branch and branch != "main":
                main_ref = subprocess.run(
                    ["git", "rev-parse", "--verify", "refs/remotes/origin/main"],  # noqa: S607
                    cwd=ROOT,
                        env=_git_environment(),
                    capture_output=True,
                    text=True,
                )
                if main_ref.returncode == 0:
                    reference_sha = main_ref.stdout.strip()
                    reference_name = "origin/main"
            if reference_sha is None:
                reference_sha = subprocess.run(  # noqa: S603, S607 - fixed Git executable
                    ["git", "rev-parse", "HEAD"],  # noqa: S607
                    cwd=ROOT,
                    env=_git_environment(),
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
    if not SHA_PATTERN.fullmatch(reference_sha):
        raise SystemExit("Git returned an invalid status reference SHA")
    distance = subprocess.run(  # noqa: S603, S607 - fixed Git executable and validated SHA inputs
        [  # noqa: S607 - fixed Git executable and validated SHA inputs
            "git",
            "rev-list",
            "--count",
            "--no-merges",
            f"{machine_sha}..{reference_sha}",
        ],
        cwd=ROOT,
        env=_git_environment(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    ancestor = subprocess.run(  # noqa: S603, S607 - fixed Git executable and validated SHA inputs
        ["git", "merge-base", "--is-ancestor", machine_sha, reference_sha],  # noqa: S607
        cwd=ROOT,
        env=_git_environment(),
        capture_output=True,
        text=True,
    )
    if machine_sha != reference_sha and (
        ancestor.returncode != 0 or not distance.isdigit() or int(distance) > MAX_LEDGER_AGE_COMMITS
    ):
        raise SystemExit(
            f"status ledger is stale: records {machine_sha[:12]}, "
            f"{reference_name} is {reference_sha[:12]} "
            f"({distance} commits behind)"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sha", nargs="?")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--reference-sha")
    parser.add_argument(
        "--observed-at",
        default=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    args = parser.parse_args()
    if args.check:
        check(args.reference_sha)
        return 0
    if args.sha is None:
        parser.error("sha is required unless --check is used")
    synchronize(args.sha, args.observed_at)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
