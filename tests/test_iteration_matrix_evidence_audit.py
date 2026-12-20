import json
from pathlib import Path

from tools.iteration_matrix_evidence_audit import audit


def test_checkpoint_key_is_accepted(tmp_path: Path):
    matrix = tmp_path / "matrix.json"
    matrix.write_text(
        json.dumps({"reviews": [{"iteration": 1, "feature": 1, "evidence": "checkpoint.ok"}]})
    )
    assert audit(matrix, tmp_path) == []


def test_missing_artifact_is_reported(tmp_path: Path):
    matrix = tmp_path / "matrix.json"
    matrix.write_text(
        json.dumps(
            {"reviews": [{"iteration": 1, "feature": 1, "evidence": "evidence/missing.log"}]}
        )
    )
    assert audit(matrix, tmp_path)[0]["evidence"] == "evidence/missing.log"
