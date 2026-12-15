"""(Phase 3 S7): refuse connections aimed at internal addresses.

A connection's host or URL is supplied by an administrator; the app then connects to it (OData/SaaS over HTTP,
object-storage endpoints, SFTP, database hosts). Without a check it can be pointed at the cloud metadata service
(169.254.169.254), at loopback, or at the internal network -- and an allowed external URL can 302 the app onto one of
those. This module resolves the host and refuses any private / loopback / link-local / reserved address.

An operator can allowlist a specific internal host for a legitimately internal data source via
BYOD_ALLOW_INTERNAL_HOSTS (comma-separated host names or IPs).
"""
from __future__ import annotations

import ipaddress
import os
import socket
from typing import List
from urllib.parse import urlparse


class BlockedAddressError(ValueError):
    """A host or URL that points at an internal / non-public address (or a scheme we will not fetch)."""


def _allowlist() -> set:
    return {h.strip().lower() for h in (os.environ.get("BYOD_ALLOW_INTERNAL_HOSTS") or "").split(",") if h.strip()}


def _resolve(host: str) -> List[str]:
    """Every IP a host resolves to (both families). Separated out so tests can stub it."""
    out = []
    for fam, _, _, _, sockaddr in socket.getaddrinfo(host, None):
        out.append(sockaddr[0])
    return out


def _ip_is_public(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip.split("%")[0])  # drop any zone id
    except ValueError:
        return False
    # carrier-grade NAT (100.64.0.0/10) is not flagged private by ipaddress but is internal -- refuse it too
    if addr.version == 4 and addr in ipaddress.ip_network("100.64.0.0/10"):
        return False
    # IPv4-mapped IPv6 (::ffff:10.0.0.1) -- unwrap and re-check
    if addr.version == 6 and getattr(addr, "ipv4_mapped", None) is not None:
        return _ip_is_public(str(addr.ipv4_mapped))
    # everything that is not a normal routable public address is refused
    return not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_multicast
                or addr.is_reserved or addr.is_unspecified)


def check_host(host: str) -> None:
    """Raise BlockedAddressError unless `host` is a public address (or explicitly allowlisted)."""
    h = (host or "").strip().lower().strip("[]")
    if not h:
        raise BlockedAddressError("No host given.")
    if h in _allowlist():
        return
    # a literal IP: check it directly
    try:
        ipaddress.ip_address(h)
        ips = [h]
    except ValueError:
        try:
            ips = _resolve(h)
        except OSError:
            # a name that does not resolve is not an SSRF attack -- let the driver try and fail to connect. The point
            # of the guard is to refuse a name/IP that resolves to an INTERNAL address, which is checked below.
            return
    if not ips:
        return
    for ip in ips:
        if ip in _allowlist():
            continue
        if not _ip_is_public(ip):
            raise BlockedAddressError(
                f"'{host}' resolves to an internal address ({ip}), which connections may not use. If this is a "
                "legitimate internal data source, an administrator can allow it with BYOD_ALLOW_INTERNAL_HOSTS.")


def check_url(url: str) -> None:
    """Raise BlockedAddressError unless `url` is http(s) to a public host."""
    parsed = urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https"):
        raise BlockedAddressError("Only http:// and https:// URLs are allowed.")
    if not parsed.hostname:
        raise BlockedAddressError("The URL has no host.")
    check_host(parsed.hostname)


def guarded_session():
    """A requests.Session that re-checks the destination on every redirect, so an allowed URL cannot be redirected
    onto an internal address. The first request's URL should still be passed through check_url by the caller."""
    import requests

    class _GuardedSession(requests.Session):
        def send(self, request, **kwargs):  # noqa: D401
            check_url(request.url)                 # checked before the connection, and again for each redirect hop
            return super().send(request, **kwargs)

    s = _GuardedSession()
    s._ssrf_guarded = True
    return s
