"""Authenticated caller.

``subject`` is the stable ``sub`` claim. ``display_name`` is only a presentation
label taken from the verified token. It is not an identifier and it is not stored.
"""

from dataclasses import dataclass
from enum import StrEnum


class Permission(StrEnum):
    """Functional permission stored in the internal catalog."""

    DATA_SOURCES_MANAGE = "data_sources:manage"
    DATA_RESOURCES_DISCOVER = "data_resources:discover"
    DATA_RESOURCES_MANAGE = "data_resources:manage"
    DATASETS_MANAGE = "datasets:manage"
    USERS_MANAGE = "users:manage"
    PROFILES_MANAGE = "profiles:manage"
    GEOSERVER_MANAGE = "geoserver:manage"
    PUBLICATIONS_MANAGE = "publications:manage"


ADMIN_PERMISSIONS = frozenset({Permission.USERS_MANAGE, Permission.PROFILES_MANAGE})


@dataclass(frozen=True, slots=True)
class AuthenticatedUser:
    """Caller proven by a verified access token.

    ``permissions`` stay empty until the catalog resolves the user's profiles.
    Identity claims never grant a functional permission by themselves.
    """

    subject: str
    issuer: str
    permissions: frozenset[Permission]
    display_name: str | None = None
    email: str | None = None
    active: bool = True
    roles: frozenset[str] = frozenset()
