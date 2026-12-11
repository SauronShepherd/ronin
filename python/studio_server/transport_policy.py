"""Compatibility exports for Ronin's shared transport policy."""

from __future__ import annotations

import ipaddress

from studio_core.transport_policy import (
    BIND_POLICIES,
    BindPolicy,
    allows_plaintext_non_loopback,
    parse_bind_policy,
)


def is_loopback_host(hostname: str | None) -> bool:
    """Return whether a literal URL/server host is an explicit loopback target."""
    if hostname is None:
        return False
    if hostname.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(hostname).is_loopback
    except ValueError:
        return False


def require_plaintext_bind_allowed(hostname: str | None, policy: BindPolicy) -> None:
    """Fail closed when the built-in plaintext server targets a non-loopback host."""
    if is_loopback_host(hostname) or allows_plaintext_non_loopback(policy):
        return
    raise ValueError(
        "Ronin's built-in server is plaintext HTTP; non-loopback binding requires "
        "RONIN_BIND_POLICY=container-internal for the supported private Compose "
        "bridge, or RONIN_BIND_POLICY=insecure-plaintext-network for an explicit "
        "trusted development network. Use an external TLS terminator for remote access."
    )


__all__ = (
    "BIND_POLICIES",
    "BindPolicy",
    "allows_plaintext_non_loopback",
    "is_loopback_host",
    "parse_bind_policy",
    "require_plaintext_bind_allowed",
)
