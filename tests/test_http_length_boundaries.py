from __future__ import annotations

from email.message import Message

import pytest
from studio_server.http import _Handler, _submit_project


def test_project_name_accepts_declared_256_character_boundary() -> None:
    value = "p" * 256

    assert _submit_project({"project": value}) == value


def test_project_name_rejects_one_character_over_declared_boundary() -> None:
    with pytest.raises(ValueError, match="at most 256"):
        _submit_project({"project": "p" * 257})


def test_http_request_readers_reject_transfer_encoding() -> None:
    handler = object.__new__(_Handler)
    handler.headers = Message()
    handler.headers["Transfer-Encoding"] = "chunked"
    handler.headers["Content-Length"] = "1"

    with pytest.raises(ValueError, match="Transfer-Encoding"):
        handler._read_json()
    with pytest.raises(ValueError, match="Transfer-Encoding"):
        handler._read_bytes(max_bytes=1)
