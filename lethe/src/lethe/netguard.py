"""Stops hosted tenants from pointing Lethe at internal addresses (SSRF).

In hosted mode, every URL a tenant configures (store URLs, webhook stores,
alert webhooks, Postgres hosts) must be https and resolve only to public IP
addresses. Checked when a connection is first made, not only at config time,
so a DNS name can't be pointed somewhere internal after it was accepted.
TODO: pin the resolved IP for the connection itself to close the DNS-rebinding window.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit


class BlockedAddress(ValueError):
    pass


def _check_ip(ip: str, host: str) -> None:
    addr = ipaddress.ip_address(ip.split("%", 1)[0])
    if (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved or addr.is_multicast
            or addr.is_unspecified or (addr.version == 6 and addr.ipv4_mapped
                                       and not addr.ipv4_mapped.is_global)):
        raise BlockedAddress(f"{host} resolves to a non-public address ({addr}), which hosted tenants can't use")


def check_host(host: str, port: int | None = None) -> None:
    if not host:
        raise BlockedAddress("missing host")
    try:
        _check_ip(host, host)  # a literal IP
        return
    except ValueError as exc:
        if isinstance(exc, BlockedAddress):
            raise
    try:
        infos = socket.getaddrinfo(host, port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise BlockedAddress(f"cannot resolve {host}") from exc
    for info in infos:
        _check_ip(info[4][0], host)


def check_url(url: str, allow_http: bool = False) -> None:
    parts = urlsplit(url)
    if parts.scheme not in (("https", "http") if allow_http else ("https",)):
        raise BlockedAddress(f"{url!r}: only https URLs are allowed")
    check_host(parts.hostname or "", parts.port)


class NetGuard:
    """Per-tenant policy: unrestricted for config-file tenants, strict for hosted ones."""

    def __init__(self, enabled: bool, allow_http: bool = False):
        self.enabled = enabled
        self.allow_http = allow_http

    def url(self, url: str) -> None:
        if self.enabled:
            check_url(url, self.allow_http)

    def host(self, host: str, port: int | None = None) -> None:
        if self.enabled:
            check_host(host, port)


OPEN = NetGuard(enabled=False)
