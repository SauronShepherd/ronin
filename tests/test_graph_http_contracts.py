from __future__ import annotations

import pytest
from studio_core import KnowledgeObjectRef
from studio_server.control_plane import _graph_ref


def test_graph_ref_decoder_preserves_canonical_key_pairs() -> None:
    assert _graph_ref("Person", [["id", "1"]]) == KnowledgeObjectRef(
        "Person", (("id", "1"),)
    )


@pytest.mark.parametrize(
    "key",
    [
        [],
        ["id"],
        [["id"]],
        [["id", 1]],
        [[1, "1"]],
        [["id", "1"], ["id", "2"]],
    ],
)
def test_graph_ref_decoder_rejects_malformed_or_ambiguous_keys(key: object) -> None:
    with pytest.raises(ValueError, match="graph key|unique"):
        _graph_ref("Person", key)

