"""HTTP delivery adapter for the provider-neutral OpenLineage transport."""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import math
import socket
import ssl
from collections.abc import Callable, Mapping
from contextlib import closing
from functools import partial
from typing import Any, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPHandler,
    HTTPRedirectHandler,
    HTTPSHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)

from studio_core import OpenLineageTransportError, validate_openlineage_event
from studio_core.canonical_json import encode as encode_canonical_json
from studio_core.openlineage import JsonValue


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, *_args: object, **_kwargs: object) -> None:
        return None


def _resolved_addresses(
    hostname: str,
    port: int,
    *,
    allow_private_network: bool,
) -> tuple[str, ...]:
    try:
        addresses = tuple(
            sorted(
                {
                    ipaddress.ip_address(info[4][0]).compressed
                    for info in socket.getaddrinfo(
                        hostname,
                        port,
                        type=socket.SOCK_STREAM,
                    )
                }
            )
        )
    except (OSError, ValueError) as exc:
        raise OSError("OpenLineage hostname could not be resolved safely") from exc
    if not addresses or (
        not allow_private_network
        and any(not ipaddress.ip_address(address).is_global for address in addresses)
    ):
        raise OSError("OpenLineage hostname resolves to a non-public network")
    return addresses


def _open_without_redirects(
    request: Request,
    timeout: float,
    *,
    allow_private_network: bool = False,
) -> http.client.HTTPResponse:
    parsed = urlsplit(request.full_url)
    hostname = parsed.hostname
    if not hostname:
        raise OSError("OpenLineage endpoint requires a hostname")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses = _resolved_addresses(
        hostname,
        port,
        allow_private_network=allow_private_network,
    )
    tls_context = ssl.create_default_context()

    class _PinnedHTTPConnection(http.client.HTTPConnection):
        def connect(self) -> None:
            last_error: OSError | None = None
            for address in addresses:
                try:
                    self.sock = socket.create_connection((address, port), timeout=self.timeout)
                    return
                except OSError as exc:
                    last_error = exc
            if last_error is not None:
                raise last_error
            raise OSError("OpenLineage hostname has no connectable addresses")

    class _PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self) -> None:
            last_error: OSError | None = None
            for address in addresses:
                try:
                    sock = socket.create_connection((address, port), timeout=self.timeout)
                    try:
                        self.sock = tls_context.wrap_socket(sock, server_hostname=self.host)
                    except OSError as exc:
                        sock.close()
                        raise exc
                    return
                except OSError as exc:
                    last_error = exc
            if last_error is not None:
                raise last_error
            raise OSError("OpenLineage hostname has no connectable addresses")

    class _PinnedHTTPHandler(HTTPHandler):
        def http_open(self, req: Request) -> http.client.HTTPResponse:
            return self.do_open(_PinnedHTTPConnection, req)

    class _PinnedHTTPSHandler(HTTPSHandler):
        def https_open(self, req: Request) -> http.client.HTTPResponse:
            return self.do_open(_PinnedHTTPSConnection, req)

    opener: OpenerDirector = build_opener(
        ProxyHandler({}),
        _RejectRedirects(),
        _PinnedHTTPHandler(),
        _PinnedHTTPSHandler(),
    )
    return cast(http.client.HTTPResponse, opener.open(request, timeout=timeout))


class HttpOpenLineageSink:
    """Secure, bounded HTTP sink; transport retries remain in the core wrapper."""

    def __init__(
        self,
        endpoint: str,
        *,
        timeout_seconds: float = 5.0,
        allow_private_network: bool = False,
        opener: Callable[..., object] | None = None,
    ):
        try:
            if not isinstance(endpoint, str):
                raise ValueError("OpenLineage endpoint must use a valid HTTP(S) URL")
            parsed = urlsplit(endpoint)
            hostname = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise ValueError("OpenLineage endpoint must use a valid HTTP(S) URL") from exc
        if (
            parsed.scheme not in {"https", "http"}
            or not parsed.netloc
            or not hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise ValueError(
                "OpenLineage endpoint must be an absolute HTTP(S) URL "
                "without credentials or fragment"
            )
        if port is not None and not 1 <= port <= 65535:
            raise ValueError("OpenLineage endpoint port must be between 1 and 65535")
        if not isinstance(allow_private_network, bool):
            raise ValueError("OpenLineage allow_private_network must be boolean")
        if parsed.scheme == "http" and not allow_private_network:
            raise ValueError(
                "OpenLineage HTTP endpoints must use HTTPS unless allow_private_network is enabled"
            )
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not _is_finite_timeout(timeout_seconds)
            or timeout_seconds <= 0
            or timeout_seconds > 60
        ):
            raise ValueError("OpenLineage timeout must be between 0 and 60 seconds")
        self._endpoint = endpoint
        self._timeout_seconds = timeout_seconds
        self._opener = opener or partial(
            _open_without_redirects,
            allow_private_network=allow_private_network,
        )

    def publish(self, event: Mapping[str, JsonValue]) -> None:
        validate_openlineage_event(event)
        body = encode_canonical_json(dict(event))
        event_digest = hashlib.sha256(body).hexdigest()
        request = Request(  # noqa: S310 - endpoint scheme was validated above
            self._endpoint,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Ronin-Event-Digest": event_digest,
            },
        )
        try:
            response = self._opener(request, timeout=self._timeout_seconds)
            with closing(cast(Any, response)):
                status = int(getattr(response, "status", 200))
        except (HTTPError, URLError, OSError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            raise OpenLineageTransportError("OpenLineage endpoint request failed") from exc
        except OpenLineageTransportError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalize provider/network details
            raise OpenLineageTransportError("OpenLineage endpoint request failed") from exc
        if not 200 <= status < 300:
            raise OpenLineageTransportError("OpenLineage endpoint returned a non-success status")


__all__ = ("HttpOpenLineageSink",)


def _is_finite_timeout(value: int | float) -> bool:
    try:
        return math.isfinite(value)
    except OverflowError:
        return False
