"""Stable GeoServer identifiers derived from catalog codes."""

import re

_REMOTE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,62}$")
_EXISTING = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,255}$")
_UNSAFE = re.compile(r"[^A-Za-z0-9_]+")


class PublicationNameRejected(Exception):
    """The remote name is not a safe GeoServer identifier."""


def remote_name(value: str) -> str:
    """Return a GeoServer name or reject an unsafe identifier."""
    text = value.strip()
    if _REMOTE.fullmatch(text) is None:
        raise PublicationNameRejected
    return text


def existing_name(value: str) -> str:
    """Return an existing GeoServer name that is safe to place in a REST path."""
    text = value.strip()
    if _EXISTING.fullmatch(text) is None:
        raise PublicationNameRejected
    return text


def derived_name(value: str) -> str:
    """Build a stable identifier from a dataset code or object name."""
    cleaned = _UNSAFE.sub("_", value.strip()).strip("_")
    if cleaned == "" or cleaned[0].isdigit():
        cleaned = f"layer_{cleaned}" if cleaned else "layer"
    return remote_name(cleaned[:63])
