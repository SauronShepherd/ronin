import argparse
import os
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
EXPECTED_CLIENT_ERRORS = (
    BrokenPipeError,
    ConnectionAbortedError,
    ConnectionResetError,
    FileNotFoundError,
)


class ConcurrentStaticServer(ThreadingHTTPServer):
    # Chromium fans out module and stylesheet requests when a page loads.
    request_queue_size = 128

    def handle_error(self, request, client_address):
        _error_type, error, _traceback = sys.exc_info()
        if isinstance(error, EXPECTED_CLIENT_ERRORS):
            return
        super().handle_error(request, client_address)


class QuietStaticHandler(SimpleHTTPRequestHandler):
    def log_message(self, _format, *_args):
        pass


def requested_port(argv=None):
    parser = argparse.ArgumentParser(description="Serve Ronin's static Studio files")
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("RONIN_STATIC_PORT", "0")),
        help="TCP port to bind; 0 asks the OS for an ephemeral port",
    )
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    return args.port


if __name__ == "__main__":
    handler = partial(QuietStaticHandler, directory=str(REPOSITORY_ROOT))
    with ConcurrentStaticServer(("127.0.0.1", requested_port()), handler) as server:
        server.daemon_threads = True
        print(
            f"Ronin static server listening on http://127.0.0.1:{server.server_port}/web/",
            flush=True,
        )
        server.serve_forever()
