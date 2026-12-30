"""Outbound address policy for native web access.

A fetch is only allowed to a *global* address. That refuses loopback, the
private ranges, link-local (169.254.169.254 being the cloud metadata endpoint),
CGNAT, multicast and unspecified, in both IPv4 and IPv6, including IPv6 forms
that embed a private IPv4 (``::ffff:127.0.0.1``, the 6to4 relay, NAT64).

Resolve-then-connect is a TOCTOU window, so the address the socket *actually*
reached is checked too (``refuse_connected``): that is what a DNS-rebinding
page cannot beat. Failing closed when the connected address cannot be read is
deliberate — an unchecked fetch is the thing this module exists to stop.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Any, Collection, Optional
from urllib.parse import urlsplit

FETCH_PORTS = frozenset({80, 443, 8080, 8443})

# Names that never leave the machine, whatever they resolve to.
NON_PUBLIC_NAMES = frozenset(
    {
        "localhost",
        "instance-data",
        "metadata",
        "metadata.google.internal",
    }
)
_NON_PUBLIC_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")

# NAT64 well-known prefix: it embeds a v4 address that ipaddress calls global
# when the embedded address is checked on its own.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _global_address(text: str) -> Optional[str]:
    """None if `text` is a global unicast address, else the reason it is not."""
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return f"{text!r} is not an address"
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return _global_address(str(mapped))
    if ip.version == 6 and ip in _NAT64:
        return f"{ip} is a NAT64 address (it stands for an IPv4 address)"
    if ip.version == 6 and getattr(ip, "sixtofour", None) is not None:
        return f"{ip} is a 6to4 address (it stands for an IPv4 address)"
    if ip.is_multicast:
        return f"{ip} is a multicast address"
    if not ip.is_global:
        return f"{ip} is not a public address"
    return None


def refuse_url(
    url: str, ports: Collection[int] = FETCH_PORTS
) -> tuple[Optional[str], Optional[str]]:
    """(url, None) if this URL may be fetched, else (None, reason)."""
    try:
        parts = urlsplit(url)
    except ValueError as e:
        return None, f"the address could not be read ({e})"
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None, f"{scheme or 'that'} is not http or https"
    if parts.username or parts.password:
        return None, "the address carries a user name or password"
    host = (parts.hostname or "").strip().lower()
    if not host:
        return None, "the address names no host"
    port = parts.port or (443 if scheme == "https" else 80)
    if port not in ports:
        return None, f"port {port} is not one a page is served on"

    if host in NON_PUBLIC_NAMES or host.endswith(_NON_PUBLIC_SUFFIXES):
        return None, f"{host} names this machine or a private network"
    if "." not in host and ":" not in host:
        return None, f"{host!r} is a bare host name, not an address on the internet"

    # A literal address skips DNS; anything else is resolved and every answer
    # must be public — one private answer refuses the whole name.
    try:
        literal = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        literal = None
    if literal is not None:
        reason = _global_address(str(literal))
        return (None, reason) if reason else (url, None)

    try:
        answers = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        return None, f"{host} does not resolve ({e.strerror or e})"
    except OSError as e:
        return None, f"{host} does not resolve ({e})"
    if not answers:
        return None, f"{host} does not resolve"
    for answer in answers:
        reason = _global_address(answer[4][0])
        if reason:
            return None, f"{host} resolves to it: {reason}"
    return url, None


def _server_addr(response: Any) -> Optional[str]:
    try:
        stream = response.extensions["network_stream"]
        addr = stream.get_extra_info("server_addr")
    except (AttributeError, KeyError, TypeError):
        return None
    if not addr:
        return None
    return str(addr[0]) if isinstance(addr, (tuple, list)) else str(addr)


def refuse_connected(response: Any) -> Optional[str]:
    """None if the socket reached a public address, else the reason it is not.

    This is the authoritative check: `refuse_url` looked at what DNS said, and
    a rebinding page answers differently between that lookup and the connect.
    """
    addr = _server_addr(response)
    if addr is None:
        return "the address actually connected to could not be read"
    return _global_address(addr)
