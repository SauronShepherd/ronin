"""Emit a maintainer-ready packet for unresolved exact license reviews."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def build(inventory: Path, policy: Path) -> dict[str, Any]:
    inv = json.loads(inventory.read_text(encoding="utf-8"))
    pol = json.loads(policy.read_text(encoding="utf-8"))
    reviews = pol.get("reviews", {})
    unresolved = []
    for package in inv.get("packages", []):
        key = f"{package['package']}=={package['version']}"
        if key in reviews:
            continue
        unresolved.append(
            {
                "package": package["package"],
                "version": package["version"],
                "source": package.get("source"),
                "license": package.get("declared_license"),
                "declared_license_files": package.get("declared_license_files", []),
                "installed_legal_files": package.get("license_files", []),
                "evidence_sha256": package.get("evidence_sha256"),
                "decision": "pending",
            }
        )
    return {
        "schema": "ronin.license-review-packet/v1",
        "count": len(unresolved),
        "packages": unresolved,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.inventory, args.policy), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
