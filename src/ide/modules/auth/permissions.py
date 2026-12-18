"""Read role claims from a verified token.

Roles are identity data. They do not grant functional permissions. The catalog
is the only source of those permissions.
"""

from collections.abc import Mapping

from ide.core.config import Settings


def token_roles(claims: Mapping[str, object], settings: Settings) -> frozenset[str]:
    """Return the role names present at the configured claim path."""
    return _roles_at(claims, settings.oidc_roles_claim)


def _roles_at(claims: Mapping[str, object], path: str) -> frozenset[str]:
    current: object = claims
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return frozenset()
        current = current[part]
    if not isinstance(current, list):
        return frozenset()
    return frozenset(item for item in current if isinstance(item, str) and item)
