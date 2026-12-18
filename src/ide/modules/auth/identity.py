"""Authenticated caller.

``subject`` is the stable ``sub`` claim. ``display_name`` is only a presentation
label taken from the verified token. It is not an identifier and it is not stored.
"""

from dataclasses import dataclass
from enum import StrEnum


class Permission(StrEnum):
    """Application permission granted only by an explicit role mapping."""

    DATA_SOURCES_MANAGE = "data_sources:manage"
    DATA_RESOURCES_DISCOVER = "data_resources:discover"
    DATA_RESOURCES_MANAGE = "data_resources:manage"
    DATASETS_MANAGE = "datasets:manage"


@dataclass(frozen=True, slots=True)
class AuthenticatedUser:
    """Caller proven by a verified access token."""

    subject: str
    issuer: str
    permissions: frozenset[Permission]
    display_name: str | None = None
