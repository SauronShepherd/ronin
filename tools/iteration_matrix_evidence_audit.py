"""Audit whether each iteration-matrix row points to recoverable evidence."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def audit(matrix: Path, root: Path) -> list[dict[str, Any]]:
    rows = json.loads(matrix.read_text(encoding="utf-8"))["reviews"]
    missing = []
    for row in rows:
        evidence = str(row.get("evidence", ""))
        if evidence.startswith("checkpoint."):
            continue
        candidate = Path(evidence.replace("%TEMP%", str(root / "evidence")))
        if not candidate.is_absolute():
            candidate = root / candidate
        if not candidate.exists():
            missing.append(
                {"iteration": row["iteration"], "feature": row["feature"], "evidence": evidence}
            )
    return missing


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("matrix", type=Path)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args()
    missing = audit(args.matrix, args.root)
    print(json.dumps({"missing_count": len(missing), "missing": missing}, indent=2))
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
