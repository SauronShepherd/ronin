"""Run fail-closed release evidence mutations against isolated bundle copies."""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable


def _run(args: list[str]) -> tuple[int, str]:
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    return result.returncode, (result.stdout + result.stderr).strip()


def _load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def campaign(source: Path, expected_commit: str) -> list[dict[str, Any]]:
    outcomes: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="ronin-release-negative-") as temporary:
        root = Path(temporary)
        shutil.copytree(source, root / "bundle")
        base = root / "bundle"

        def case(name: str, mutate: Callable[[Path], None], command: list[str], expected: str) -> None:
            target = root / name
            shutil.copytree(base, target)
            mutate(target)
            code, output = _run(command(target) if callable(command) else command)
            outcomes.append({"case": name, "exit_code": code, "expected_cause": expected, "output": output})
            if code == 0 or expected.lower() not in output.lower():
                raise RuntimeError(f"negative case {name} did not fail specifically: {output}")

        verify = lambda target: ["python", "-m", "tools.verify_release_artifacts", "--root", str(target), "--bundle", str(target / "security.json")]
        case("wheel-altered", lambda t: (t / "receipts/ronin_studio.whl").write_bytes((t / "receipts/ronin_studio.whl").read_bytes() + b"altered"), lambda t: ["python", "-m", "tools.verify_release_artifacts", "--root", str(t), "--bundle", str(t / "artifact-identity.json")], "digest mismatch")
        case("digest-altered", lambda t: _alter_digest(t / "security.json"), verify, "digest mismatch")
        case("receipt-removed", lambda t: (t / "receipts/gitleaks.json").unlink(), verify, "missing or not a regular file")
        case("commit-mixed", lambda t: _alter_commit(t / "sbom.json"), ["python", "-m", "tools.aggregate_release_evidence", str(root / "commit-mixed/security.json"), str(root / "commit-mixed/sbom.json"), "--output", str(root / "commit-mixed/out.json"), "--verdict-output", str(root / "commit-mixed/verdict.json"), "--profile", "local_mvp_required", "--expected-commit", expected_commit], "all evidence records")
        case("image-mixed", lambda t: (t / "receipts/trivy-image.json").write_text("different image\n", encoding="utf-8"), lambda t: ["python", "-m", "tools.verify_release_artifacts", "--root", str(t), "--bundle", str(t / "sbom.json")], "digest mismatch")
        case("manifest-incomplete", lambda t: (t / "security.json").write_text(json.dumps({"schema": "ronin.release-evidence/v1"}), encoding="utf-8"), verify, "records must be")
        case("reference-outside-root", lambda t: _outside_reference(t), verify, "confined")
    return outcomes


def _alter_digest(path: Path) -> None:
    payload = _load(path)
    payload["records"][0]["artifact_digests"]["receipts/gitleaks.json"] = "0" * 64
    path.write_text(json.dumps(payload), encoding="utf-8")


def _alter_commit(path: Path) -> None:
    payload = _load(path)
    payload["commit"] = "0" * 40
    for record in payload["records"]:
        record["commit"] = "0" * 40
    path.write_text(json.dumps(payload), encoding="utf-8")


def _outside_reference(path: Path) -> None:
    payload = _load(path / "security.json")
    payload["records"][0]["artifacts"] = ["../outside.txt"]
    payload["records"][0]["artifact_digests"] = {"../outside.txt": "0" * 64}
    path.joinpath("security.json").write_text(json.dumps(payload), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--expected-commit", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = campaign(args.bundle.resolve(), args.expected_commit)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"cases": len(result), "all_rejected": True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
