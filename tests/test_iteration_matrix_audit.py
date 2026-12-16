from tools.iteration_matrix_audit import audit, expected_pairs


def _review(iteration: int, feature: int) -> dict[str, object]:
    return {
        "iteration": iteration,
        "feature": feature,
        "state": "COMPLETE",
        "commit": "deadbeef",
        "command": "pytest -q",
        "result": "passed",
        "evidence": "evidence.json",
    }


def test_matrix_requires_all_300_unique_pairs() -> None:
    result = audit({"reviews": [_review(1, 1)]})
    assert result["expected"] == 300
    assert result["unique"] == 1
    assert result["complete"] is False
    assert len(result["missing"]) == 299


def test_complete_matrix_passes() -> None:
    result = audit({"reviews": [_review(i, f) for i, f in expected_pairs()]})
    assert result["complete"] is True
    assert result["invalid"] == []


def test_duplicate_and_incomplete_entries_fail() -> None:
    result = audit({"reviews": [_review(1, 1), _review(1, 1)]})
    assert result["complete"] is False
    assert any("duplicate" in error for error in result["invalid"])
