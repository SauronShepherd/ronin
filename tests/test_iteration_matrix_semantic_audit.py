import json
from pathlib import Path

from tools.iteration_matrix_semantic_audit import audit


def test_canonical_command_is_accepted(tmp_path: Path):
    p = tmp_path / "matrix.json"
    p.write_text(
        json.dumps(
            {"reviews": [{"iteration": 1, "feature": 22, "command": "pytest dataiku translation"}]}
        )
    )
    assert audit(p) == []


def test_wrong_surface_is_reported(tmp_path: Path):
    p = tmp_path / "matrix.json"
    p.write_text(
        json.dumps(
            {"reviews": [{"iteration": 1, "feature": 20, "command": "pytest plugin runtime"}]}
        )
    )
    assert audit(p) == [{"iteration": 1, "feature": 20, "command": "pytest plugin runtime"}]
