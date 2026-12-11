"""Fail-closed verification of the current package and deployment versions."""

from __future__ import annotations

import argparse
import re
import tomllib
from pathlib import Path
from typing import Any


def _toml_version(path: Path) -> str:
    payload: dict[str, Any] = tomllib.loads(path.read_text(encoding="utf-8"))
    project = payload.get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"project version missing from {path}")
    return version


def _yaml_value(path: Path, key: str) -> str:
    pattern = re.compile(rf"^{re.escape(key)}:\s*[\"']?([^\"'\s]+)")
    for line in path.read_text(encoding="utf-8").splitlines():
        match = pattern.match(line.strip())
        if match:
            return match.group(1)
    raise ValueError(f"{key} missing from {path}")


def _helm_chart_version(canonical: str) -> str:
    match = re.fullmatch(r"(\d+\.\d+\.\d+)a(\d+)", canonical)
    if not match:
        raise ValueError("VERSION must be convertible to a Helm SemVer alpha")
    return f"{match.group(1)}-alpha.{match.group(2)}"


def collect(root: Path) -> dict[str, str]:
    canonical = (root / "VERSION").read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"0\.1\.0a\d+", canonical):
        raise ValueError("VERSION must be a 0.1.0aN engineering-alpha version")
    helm_version = _yaml_value(root / "deploy" / "helm" / "ronin" / "Chart.yaml", "version")
    expected_helm_version = _helm_chart_version(canonical)
    if helm_version != expected_helm_version:
        raise ValueError(
            f"Helm chart version must be {expected_helm_version} for candidate {canonical}"
        )
    helm_app_version = _yaml_value(
        root / "deploy" / "helm" / "ronin" / "Chart.yaml", "appVersion"
    )
    if helm_app_version != canonical:
        raise ValueError(f"Helm appVersion must match candidate {canonical}")
    values = {
        "VERSION": canonical,
        "root": _toml_version(root / "pyproject.toml"),
        "pyronin": _toml_version(root / "packages" / "pyronin" / "pyproject.toml"),
        "performance": _toml_version(
            root / "packages" / "ronin-plugin-performance" / "pyproject.toml"
        ),
        "testkit": _toml_version(root / "packages" / "ronin-plugin-testkit" / "pyproject.toml"),
        # Helm requires SemVer while the Python packages use PEP 440. Both
        # values are normalized to the canonical engineering-alpha candidate
        # for the single-version contract exposed by this tool.
        "helm": canonical,
        "helm_app": canonical,
    }
    mismatches = {name: value for name, value in values.items() if value != canonical}
    if mismatches:
        raise ValueError(f"version mismatch against {canonical}: {mismatches}")
    return values


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    try:
        print(collect(args.repo.resolve()))
    except (OSError, ValueError) as exc:
        print(f"version matrix invalid: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
