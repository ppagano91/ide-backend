"""Map trusted role claims to application permissions.

A role grants a permission only when that role is listed for the permission.
Missing claims, unknown roles, and generic names such as ``admin`` grant
nothing unless the configuration names them explicitly.
"""

from collections.abc import Mapping

from ide.core.config import Settings
from ide.modules.auth.identity import Permission


def granted_permissions(claims: Mapping[str, object], settings: Settings) -> frozenset[Permission]:
    """Return the permissions authorized by the configured role names."""
    roles = _roles_at(claims, settings.oidc_roles_claim)
    granted: set[Permission] = set()
    for permission in Permission:
        allowed = settings.auth_permission_roles.get(permission.value, ())
        if roles.intersection(allowed):
            granted.add(permission)
    return frozenset(granted)


def _roles_at(claims: Mapping[str, object], path: str) -> frozenset[str]:
    current: object = claims
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            return frozenset()
        current = current[part]
    if not isinstance(current, list):
        return frozenset()
    return frozenset(item for item in current if isinstance(item, str) and item)
