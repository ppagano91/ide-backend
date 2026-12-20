"""Allow-list and URL rules for registered GeoServer instances.

The host must be a literal IP already authorized for its port. Hostnames are
rejected so a later DNS change cannot redirect the request. Credentials, query
strings, and fragments are not accepted in the stored URL.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from ide.modules.data_sources.destinations import DestinationNotAllowed, DestinationPolicy

_PATH = re.compile(r"^(/[A-Za-z0-9._~-]+)*$")


def normalize_base_url(value: str, policy: DestinationPolicy) -> str:
    """Return a canonical base URL or reject a destination outside the policy."""
    text = value.strip()
    if text == "" or any(character.isspace() for character in text):
        raise DestinationNotAllowed
    parts = urlsplit(text)
    if parts.scheme not in {"http", "https"}:
        raise DestinationNotAllowed
    if parts.username is not None or parts.password is not None:
        raise DestinationNotAllowed
    if parts.query or parts.fragment or parts.hostname is None:
        raise DestinationNotAllowed
    port = parts.port or (443 if parts.scheme == "https" else 80)
    address = policy.authorize(parts.hostname, port)
    path = parts.path.rstrip("/")
    if path and (".." in path or "//" in path or _PATH.fullmatch(path) is None):
        raise DestinationNotAllowed
    host = f"[{address}]" if ":" in address else address
    default_port = 443 if parts.scheme == "https" else 80
    netloc = host if port == default_port else f"{host}:{port}"
    return f"{parts.scheme}://{netloc}{path}"
