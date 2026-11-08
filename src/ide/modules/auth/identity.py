"""Authenticated caller.

``subject`` is the stable ``sub`` claim. Display name and email are not
identifiers and are not retained.
"""

from dataclasses import dataclass
from enum import StrEnum


class Permission(StrEnum):
    """Application permission granted only by an explicit role mapping."""

    DATA_SOURCES_MANAGE = "data_sources:manage"
    DATA_RESOURCES_DISCOVER = "data_resources:discover"
    DATA_RESOURCES_MANAGE = "data_resources:manage"


@dataclass(frozen=True, slots=True)
class AuthenticatedUser:
    """Caller proven by a verified access token."""

    subject: str
    issuer: str
    permissions: frozenset[Permission]
