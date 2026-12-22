"""Structural guard for the 55 MVP variants; it does not claim product coverage."""

from __future__ import annotations

import csv
import os
import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
DOCUMENT_ROOT = Path(os.environ.get("RONIN_DOCUMENT_ROOT", ""))
REGRESSION = DOCUMENT_ROOT / "tests" / "REGRESION-MVP.md"
CASES = DOCUMENT_ROOT / "tests" / "casos.csv"


def _require_document_root() -> None:
    if not REGRESSION.is_file() or not CASES.is_file():
        pytest.skip("RONIN_DOCUMENT_ROOT must point to the external Ronin documentation tree")


def _variants() -> list[tuple[str, str, str, str]]:
    _require_document_root()
    rows = []
    for line in REGRESSION.read_text(encoding="utf-8").splitlines():
        match = re.match(r"\|\[([^]]+)\]\(([^)]+)\)\|(.+)\|(.+)\|$", line)
        if match:
            rows.append(match.groups())
    return rows


def test_all_55_variants_have_independent_traceable_definitions() -> None:
    variants = _variants()
    assert len(variants) == 55
    identifiers = [row[0] for row in variants]
    assert len(set(identifiers)) == 55
    assert all(re.fullmatch(r"(?:F\d{2}|X\d{2}|APP0[1-3]|QF)-B", item) for item in identifiers)
    for _identifier, relative, perturbation, acceptance in variants:
        assert perturbation.strip()
        assert acceptance.strip()
        assert (REGRESSION.parent / relative).is_file(), relative


def test_risk_rows_are_individual_and_not_the_historical_aggregate() -> None:
    _require_document_root()
    with CASES.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    risk_ids = {row[0] for row in rows if row and re.fullmatch(r"R\d{2}-20261219-1", row[0])}
    assert risk_ids == {f"R{index:02d}-20261219-1" for index in range(1, 31)}
    aggregate = next(row for row in rows if row and row[0] == "R01-30-PY-1")
    assert aggregate[1] == "R01-R30"
    assert any("PASS" in field for field in aggregate)
    # The aggregate is an index only; individual rows are the traceability source.
    assert len(risk_ids) == 30
