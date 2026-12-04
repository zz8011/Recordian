"""Mechanical outbound privacy & classification gate for lexicon entries.

Entries carry a sensitivity tier (public < internal < confidential < owner_only).
Local owned services (loopback, RFC1918 LAN, Tailscale CGNAT, local in-process
models) may receive entries up to ``owner_only``. Any external/public endpoint
is mechanically restricted to ``public`` entries only — never relies on prompts.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
from urllib.parse import urlparse

from .schema import CLASSIFICATION_RANK, LexiconEntry, classification_rank

_LOCAL_ONLY_PROVIDERS = frozenset({"qwen-asr", "local", "llamacpp"})
_TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")


def endpoint_locality(endpoint: str | None) -> str:
    """Classify an endpoint as ``local``, ``lan_or_tailnet``, or ``external``.

    Empty endpoints default to ``local`` (used for local CLI / in-process tools
    such as ``jev`` with default local plumb.json). Malformed or unrecognized
    remote hosts fail closed as ``external``.
    """
    raw = str(endpoint or "").strip()
    if not raw:
        return "local"
    if raw.startswith(("/", "unix://")):
        return "local"

    candidate = raw if "://" in raw else f"http://{raw}"
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return "external"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return "external"
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        return "local"
    if host.endswith((".local", ".lan", ".internal", ".ts.net")):
        return "lan_or_tailnet"

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "external"

    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_unspecified or ip.is_multicast or ip.is_link_local:
        return "external"
    if ip.is_loopback:
        return "local"
    if ip.is_private or (isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_NET):
        return "lan_or_tailnet"
    return "external"


def max_allowed_classification(provider: str | None, endpoint: str | None = "") -> str:
    """Return the strictest lexicon classification allowed for ``(provider, endpoint)``."""
    prov = str(provider or "").strip().lower()
    if prov in _LOCAL_ONLY_PROVIDERS:
        return "owner_only"
    loc = endpoint_locality(endpoint)
    if loc in {"local", "lan_or_tailnet"}:
        return "owner_only"
    return "public"


def filter_entries_for_endpoint(
    entries: Iterable[LexiconEntry],
    *,
    provider: str | None,
    endpoint: str | None = "",
    explicit_max_classification: str | None = None,
) -> list[LexiconEntry]:
    """Filter entries so no entry exceeds the endpoint's mechanical privacy ceiling."""
    ceiling = max_allowed_classification(provider, endpoint)
    ceiling_rank = classification_rank(ceiling)
    if explicit_max_classification:
        exp = explicit_max_classification.strip().lower()
        if exp in CLASSIFICATION_RANK:
            ceiling_rank = min(ceiling_rank, CLASSIFICATION_RANK[exp])
        else:
            # Unknown explicit limit fails closed to public.
            ceiling_rank = min(ceiling_rank, CLASSIFICATION_RANK["public"])
    return [entry for entry in entries if classification_rank(entry.classification) <= ceiling_rank]
