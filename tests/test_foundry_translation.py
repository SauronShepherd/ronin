from __future__ import annotations

import pytest

from studio_migration import translate_python_functions


def test_foundry_python_function_translates_and_opaque_function_is_reported() -> None:
    result = translate_python_functions(
        '{"id":"foundry-1","functions":['
        '{"id":"fn-1","source":"return 1"},'
        '{"id":"fn-2","actionType":"proprietary"}]}',
    )
    assert result.workflow.pipeline.nodes[0].operator.name == "code.python"
    assert {item.status for item in result.report.objects} == {"translated", "unsupported"}


def test_foundry_translation_is_order_independent_and_rejects_non_python_sources() -> None:
    first = translate_python_functions(
        '{"id":"foundry-1","functions":['
        '{"id":"fn-b","source":"return 2"},'
        '{"id":"fn-a","source":"return 1"},'
        '{"id":"fn-ts","language":"typescript","source":"return 3"},'
        '{"id":"fn-agent","type":"agent","source":"return 4"}]}',
        source_version="2026.1",
    )
    second = translate_python_functions(
        '{"id":"foundry-1","functions":['
        '{"id":"fn-ts","language":"typescript","source":"return 3"},'
        '{"id":"fn-agent","type":"agent","source":"return 4"},'
        '{"id":"fn-a","source":"return 1"},'
        '{"id":"fn-b","source":"return 2"}]}',
        source_version="2026.1",
    )

    assert first.workflow.to_json() == second.workflow.to_json()
    assert first.report.digest == second.report.digest
    assert first.report.objects[-1].source_id == "fn-ts"
    assert first.report.objects[-1].status == "unsupported"


@pytest.mark.parametrize(
    ("document", "message"),
    [
        (
            '{"id":"foundry-1","functions":['
            '{"id":"fn-1","source":"return 1"},'
            '{"id":"fn-1","source":"return 2"}]}',
            "unique",
        ),
        (
            '{"id":"foundry-1","name":{},"functions":'
            '[{"id":"fn-1","source":"return 1"}]}',
            "project name",
        ),
        (
            '{"id":"foundry-1","functions":[{"id":"fn-1","source":"api_key=\\"secret\\""},'
            '{"id":"fn-2","source":"return 1"}]}',
            "credential material",
        ),
    ],
)
def test_foundry_translation_fails_closed_on_ambiguous_or_secret_inputs(
    document: str, message: str
) -> None:
    if message == "credential material":
        result = translate_python_functions(document)
        finding = next(item for item in result.report.objects if item.source_id == "fn-1")
        assert finding.status == "unsupported"
        assert message in finding.notes[0]
    else:
        with pytest.raises(ValueError, match=message):
            translate_python_functions(document)
