from __future__ import annotations

from pathlib import Path

import tests


def test_repository_local_tests_package_wins_external_name_collision() -> None:
    expected = Path(__file__).with_name("__init__.py").resolve()
    assert Path(tests.__file__).resolve() == expected
