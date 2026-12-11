from __future__ import annotations

import pytest

from studio_migration import translate_code_recipes


def test_dataiku_code_recipes_translate_and_opaque_recipe_is_reported() -> None:
    result = translate_code_recipes(
        '{"id":"dataiku-1","recipes":['
        '{"id":"py-1","type":"python","source":"print(1)"},'
        '{"id":"sql-1","type":"sql","source":"select 1"},'
        '{"id":"visual-1","type":"visual"}]}',
    )
    assert {node.operator.name for node in result.workflow.pipeline.nodes} == {
        "code.python",
        "sql.query",
    }
    assert {item.status for item in result.report.objects} == {"translated", "unsupported"}


def test_dataiku_translation_preserves_explicit_flow_dependencies() -> None:
    document = (
        '{"id":"dataiku-1","recipes":['
        '{"id":"sink","type":"python","source":"write()",'
        '"inputs":["dataset-out"]},'
        '{"id":"source","type":"sql","source":"select 1",'
        '"outputs":["dataset-out"]}]}'
    )

    first = translate_code_recipes(document)
    second = translate_code_recipes(document)
    nodes = {node.instance_key: node for node in first.workflow.pipeline.nodes}

    assert first.workflow.to_json() == second.workflow.to_json()
    assert len(first.workflow.pipeline.edges) == 1
    edge = first.workflow.pipeline.edges[0]
    assert edge.source == nodes["source"].id
    assert edge.target == nodes["sink"].id
    assert nodes["source"].origin.view == "imported"
    assert first.report.importer_version == "ronin-dataiku-0.2"


def test_dataiku_translation_rejects_ambiguous_dependencies_and_credentials() -> None:
    with pytest.raises(ValueError, match="unknown dependency"):
        translate_code_recipes(
            '{"id":"dataiku-1","recipes":[{"id":"py","type":"python",'
            '"source":"print(1)","depends_on":["missing"]}]}'
        )

    with pytest.raises(ValueError, match="credential material"):
        translate_code_recipes(
            '{"id":"dataiku-1","recipes":[{"id":"py","type":"python",'
            '"source":"password = \'plain-secret\'"}]}'
        )
