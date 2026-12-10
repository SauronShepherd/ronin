from __future__ import annotations

from tools.version_matrix import collect


def test_current_version_matrix_is_single_and_alpha_bound() -> None:
    values = collect(__import__("pathlib").Path(__file__).resolve().parents[1])
    assert len(set(values.values())) == 1
    assert values["VERSION"].startswith("0.1.0a")
