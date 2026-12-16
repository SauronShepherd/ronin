"""Detect feature-review rows whose command does not name its canonical surface."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

EXPECTED = {
    1: ("execution", "durable", "worker"), 2: ("workspace", "source", "git"),
    3: ("connector", "ingestion"), 4: ("lakehouse", "sql"), 5: ("engineering", "studio"),
    6: ("scheduler", "workflow"), 7: ("catalog", "lineage"), 8: ("ontology", "knowledge"),
    9: ("graph", "rql"), 10: ("quality", "contract"), 11: ("ml", "mlops"),
    12: ("semantic", "dashboard"), 13: ("stream", "realtime"), 14: ("observability", "finops"),
    15: ("security", "audit", "governance"), 16: ("deployment", "operations"),
    17: ("bundle", "portability"), 18: ("migration", "studio"), 19: ("fabric",),
    20: ("databricks",), 21: ("foundry", "aip"), 22: ("dataiku",),
    23: ("cloud", "floci"), 24: ("govern", "synthetic"), 25: ("performance",),
    26: ("cli", "sdk", "api", "openapi"), 27: ("plugin", "pro"),
    28: ("web", "browser", "ui"), 29: ("public", "publication", "package"),
    30: ("qualification", "release", "test", "artifact"),
}

def audit(path: Path) -> list[dict]:
    rows = json.loads(path.read_text(encoding="utf-8"))["reviews"]
    suspects = []
    for row in rows:
        command = str(row.get("command", "")).lower()
        if not any(token in command for token in EXPECTED[int(row["feature"])]):
            suspects.append({"iteration": row["iteration"], "feature": row["feature"], "command": row.get("command", "")})
    return suspects

def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("matrix", type=Path)
    args = parser.parse_args()
    suspects = audit(args.matrix)
    print(json.dumps({"suspect_count": len(suspects), "suspects": suspects}, indent=2, ensure_ascii=False))
    return 1 if suspects else 0

if __name__ == "__main__":
    raise SystemExit(main())
