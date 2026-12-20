"""Detect feature-review rows whose command does not name its canonical surface."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

EXPECTED = {
    1: ("execution", "durable", "worker", "resource"),
    2: ("workspace", "source", "git", "artifact", "store"),
    3: ("connector", "ingestion", "bundle", "workflow"),
    4: ("lakehouse", "sql", "catalog", "ownership", "diagnostics"),
    5: ("engineering", "studio", "cli", "operator"),
    6: ("scheduler", "workflow", "connector", "registry", "capability"),
    7: ("catalog", "lineage", "control-plane", "contract", "reference"),
    8: ("ontology", "knowledge", "data-engineering"),
    9: ("graph", "rql", "translation"),
    10: ("quality", "contract", "artifact", "qualification"),
    11: ("ml", "mlops", "backend", "deployment"),
    12: ("semantic", "dashboard", "scheduler", "plugin", "event"),
    13: ("stream", "realtime", "durable", "recovery"),
    14: ("observability", "finops", "external", "execution"),
    15: ("security", "audit", "governance", "govern"),
    16: ("deployment", "operations", "migration"),
    17: ("bundle", "portability", "ml", "runtime"),
    18: ("migration", "studio", "observability", "quality"),
    19: ("fabric", "notebook", "portability"),
    20: ("databricks", "security", "policy"),
    21: ("foundry", "aip", "performance"),
    22: ("dataiku", "plugin", "runtime", "worker"),
    23: ("cloud", "floci", "observability"),
    24: ("govern", "synthetic"),
    25: ("performance", "perf", "license", "container"),
    26: ("cli", "sdk", "api", "openapi", "route"),
    27: ("plugin", "pro", "testkit", "audit"),
    28: ("web", "browser", "ui", "studio"),
    29: ("public", "publication", "package", "release", "status"),
    30: ("qualification", "release", "test", "artifact", "installed", "smoke"),
}


def audit(path: Path) -> list[dict[str, Any]]:
    rows = json.loads(path.read_text(encoding="utf-8"))["reviews"]
    suspects = []
    for row in rows:
        command = str(row.get("command", "")).lower()
        if not any(token in command for token in EXPECTED[int(row["feature"])]):
            suspects.append(
                {
                    "iteration": row["iteration"],
                    "feature": row["feature"],
                    "command": row.get("command", ""),
                }
            )
    return suspects


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("matrix", type=Path)
    args = parser.parse_args()
    suspects = audit(args.matrix)
    print(
        json.dumps(
            {"suspect_count": len(suspects), "suspects": suspects}, indent=2, ensure_ascii=False
        )
    )
    return 1 if suspects else 0


if __name__ == "__main__":
    raise SystemExit(main())
