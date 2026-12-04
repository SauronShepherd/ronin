import importlib.util
import socketserver
from pathlib import Path
from unittest.mock import patch

import pytest

STATIC_SERVER_PATH = Path(__file__).resolve().parents[1] / "web-tests" / "static_server.py"
SPEC = importlib.util.spec_from_file_location("ronin_static_server", STATIC_SERVER_PATH)
assert SPEC is not None
assert SPEC.loader is not None
static_server = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(static_server)


def test_requested_port_defaults_to_ephemeral(monkeypatch):
    monkeypatch.delenv("RONIN_STATIC_PORT", raising=False)

    assert static_server.requested_port([]) == 0


def test_requested_port_reads_environment(monkeypatch):
    monkeypatch.setenv("RONIN_STATIC_PORT", "43127")

    assert static_server.requested_port([]) == 43127


@pytest.mark.parametrize(
    "error_type",
    [BrokenPipeError, ConnectionAbortedError, ConnectionResetError, FileNotFoundError],
)
def test_expected_client_errors_are_silent(error_type):
    server = static_server.ConcurrentStaticServer(
        ("127.0.0.1", 0), static_server.QuietStaticHandler
    )
    try:
        with patch.object(socketserver.BaseServer, "handle_error") as fallback:
            try:
                raise error_type()
            except error_type:
                server.handle_error(None, None)
            fallback.assert_not_called()
    finally:
        server.server_close()


def test_unexpected_errors_keep_default_server_handling():
    server = static_server.ConcurrentStaticServer(
        ("127.0.0.1", 0), static_server.QuietStaticHandler
    )
    try:
        with patch.object(socketserver.BaseServer, "handle_error") as fallback:
            try:
                raise RuntimeError("unexpected handler failure")
            except RuntimeError:
                server.handle_error(None, None)
            fallback.assert_called_once_with(None, None)
    finally:
        server.server_close()


def test_server_binds_an_ephemeral_port():
    server = static_server.ConcurrentStaticServer(
        ("127.0.0.1", 0), static_server.QuietStaticHandler
    )
    try:
        assert server.server_port > 0
    finally:
        server.server_close()
