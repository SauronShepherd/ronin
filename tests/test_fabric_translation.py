from __future__ import annotations

import json

import pytest
from studio_migration import translate_notebook_items


def test_fabric_notebook_item_translates_and_other_items_are_reported() -> None:
    result = translate_notebook_items(
        '{"id":"fabric-1","name":"Fabric flow","items":['
        '{"id":"nb-1","type":"notebook","path":"/Workspace/nb"},'
        '{"id":"pipe-1","type":"pipeline"}]}',
        source_version="2026",
    )
    assert result.workflow.pipeline.nodes[0].operator.name == "notebook.run"
    assert {item.status for item in result.report.objects} == {"translated", "unsupported"}


def test_fabric_invalid_notebook_path_is_reported_without_a_target_node() -> None:
    result = translate_notebook_items(
        json.dumps(
            {
                "id": "fabric-1",
                "items": [
                    {"id": "bad", "type": "notebook", "path": "/Jobs/../secret"},
                    {"id": "good", "type": "notebook", "path": "/Jobs/transform"},
                ],
            }
        )
    )

    assert [node.instance_key for node in result.workflow.pipeline.nodes] == ["good"]
    invalid = next(item for item in result.report.objects if item.source_id == "bad")
    assert invalid.status == "unsupported"
    assert "safe" in invalid.notes[0]


def test_fabric_credential_parameters_are_not_copied_into_portable_workflow() -> None:
    credential_value = "top-secret-value"
    result = translate_notebook_items(
        json.dumps(
            {
                "id": "fabric-1",
                "items": [
                    {
                        "id": "secret-notebook",
                        "type": "notebook",
                        "path": "/Jobs/secret",
                        "parameters": {"password": credential_value},
                    },
                    {"id": "safe-notebook", "type": "notebook", "path": "/Jobs/safe"},
                ],
            }
        )
    )

    assert [node.instance_key for node in result.workflow.pipeline.nodes] == ["safe-notebook"]
    assert credential_value not in result.workflow.to_json()
    assert credential_value not in result.report.to_json()
    blocked = next(item for item in result.report.objects if item.source_id == "secret-notebook")
    assert blocked.status == "unsupported"
    assert "credential material" in blocked.notes[0]


def test_fabric_rejects_non_text_project_metadata() -> None:
    with pytest.raises(ValueError, match="project_id or id"):
        translate_notebook_items('{"id": 7, "items": []}')
