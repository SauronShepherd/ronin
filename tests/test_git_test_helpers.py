from __future__ import annotations

import os
from pathlib import Path

from tests.support.git import clean_git_environment, run_git


def test_clean_git_environment_removes_ambient_repository_overrides(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "foreign-git-dir"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.worktree")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(tmp_path / "foreign-worktree"))

    environment = clean_git_environment()

    assert "GIT_DIR" not in environment
    assert "GIT_CONFIG_COUNT" not in environment
    assert "GIT_CONFIG_KEY_0" not in environment
    assert "GIT_CONFIG_VALUE_0" not in environment
    assert environment["GIT_CONFIG_GLOBAL"] == os.devnull
    assert environment["GIT_CONFIG_NOSYSTEM"] == "1"

    repository = tmp_path / "repository"
    repository.mkdir()
    assert run_git(repository, "init", "-q") == ""
    assert (repository / ".git").exists()
