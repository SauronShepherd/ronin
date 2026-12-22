"""Meta-tests preventing simulated fixtures from being reported as product tests."""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _python_tests() -> list[Path]:
    return [
        path
        for base in (ROOT / "tests", ROOT / "web-tests")
        for path in base.rglob("*")
        if path.is_file()
        and path.suffix in {".py", ".mjs"}
        and "node_modules" not in path.parts
        and ".venv" not in path.parts
    ]


def test_product_test_tree_has_no_machine_absolute_case_inventory() -> None:
    offenders: list[str] = []
    forbidden_unix = "C:/" + "ANGEL/Personal/Ronin"
    forbidden_windows = "C:" + "\\ANGEL\\Personal\\Ronin"
    for path in _python_tests():
        text = path.read_text(encoding="utf-8", errors="replace")
        if forbidden_unix in text or forbidden_windows in text:
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"tests must not depend on a developer machine path: {offenders}"


def test_execution_suites_do_not_assert_document_status_as_execution() -> None:
    offenders: list[str] = []
    for base in (ROOT / "tests" / "integration", ROOT / "tests" / "e2e", ROOT / "web-tests"):
        for path in base.rglob("*"):
            if (
                not path.is_file()
                or path.suffix not in {".py", ".mjs"}
                or "node_modules" in path.parts
                or ".venv" in path.parts
            ):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if "PENDIENTE" in text and ("read_text" in text or "Path(" in text):
                offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, f"execution suites must not qualify Markdown status markers: {offenders}"


def test_obsolete_simulated_composition_tests_are_not_restored() -> None:
    forbidden = {
        "tests/test_app01_sales_composition.py",
        "tests/test_app02_app03_composition.py",
        "tests/test_x_case_inventory.py",
    }
    present = {
        str(path.relative_to(ROOT)) for path in (ROOT / "tests").rglob("*") if path.is_file()
    }
    assert not (forbidden & present), "obsolete simulated composition tests were restored"
