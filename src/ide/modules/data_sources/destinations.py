"""Deployment allow-list for external PostgreSQL destinations.

Only literal IP addresses are accepted. Hostnames are rejected so a DNS
change cannot redirect a connection after the policy check. The allow-list
is deployment configuration, not a value supplied by an API caller.
"""

from __future__ import annotations

import ipaddress
import re
from ipaddress import IPv4Address, IPv6Address

_IPV4_TARGET = re.compile(r"^([^:]+):(\d+)$")
_IPV6_TARGET = re.compile(r"^\[([^\]]+)\]:(\d+)$")
_LOOPBACK_NAMES = frozenset({"localhost"})


class DestinationNotAllowed(Exception):
    """The host and port are not an authorized literal address."""


def canonical_ip(value: str) -> IPv4Address | IPv6Address:
    """Return one numeric address, or reject names and alternate spellings."""
    text = value.strip()
    if text == "" or any(character.isspace() for character in text) or text.endswith("."):
        raise DestinationNotAllowed
    try:
        parsed = ipaddress.ip_address(text)
    except ValueError as exc:
        raise DestinationNotAllowed from exc
    if isinstance(parsed, IPv6Address) and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    if parsed.is_unspecified or parsed.is_multicast:
        raise DestinationNotAllowed
    return parsed


def parse_allowed_targets(entries: tuple[str, ...]) -> frozenset[tuple[str, int]]:
    """Parse ``ip:port`` and ``[ipv6]:port`` entries into canonical targets."""
    allowed: set[tuple[str, int]] = set()
    for entry in entries:
        allowed.add(_parse_entry(entry))
    return frozenset(allowed)


def same_database_server(source_ip: str, internal_host: str) -> bool:
    """Return whether both values identify the server that holds the catalog."""
    if source_ip.casefold() == internal_host.casefold():
        return True
    source_loopback = _is_loopback(source_ip)
    internal_loopback = _is_loopback(internal_host)
    if source_loopback and internal_loopback:
        return True
    try:
        internal_ip = canonical_ip(internal_host)
    except DestinationNotAllowed:
        return False
    return str(internal_ip) == source_ip


class DestinationPolicy:
    """Allow only configured IP and port pairs."""

    def __init__(self, allowed: frozenset[tuple[str, int]]) -> None:
        self._allowed = allowed

    @classmethod
    def from_entries(cls, entries: tuple[str, ...]) -> DestinationPolicy:
        return cls(parse_allowed_targets(entries))

    def authorize(self, host: str, port: int) -> str:
        """Return the canonical IP when the pair is on the allow-list."""
        address = str(canonical_ip(host))
        if (address, port) not in self._allowed:
            raise DestinationNotAllowed
        return address


def _parse_entry(entry: str) -> tuple[str, int]:
    text = entry.strip()
    matched = _IPV6_TARGET.fullmatch(text) or _IPV4_TARGET.fullmatch(text)
    if matched is None:
        raise ValueError("A data source target must be ip:port or [ipv6]:port.")
    address = str(canonical_ip(matched.group(1)))
    port = int(matched.group(2))
    if port < 1 or port > 65535:
        raise ValueError("A data source target port is outside 1-65535.")
    return address, port


def _is_loopback(value: str) -> bool:
    if value.casefold() in _LOOPBACK_NAMES:
        return True
    try:
        return canonical_ip(value).is_loopback
    except DestinationNotAllowed:
        return False
