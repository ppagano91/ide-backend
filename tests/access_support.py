"""Test authorization directory. Production resolves permissions from PostgreSQL."""

from ide.modules.access.directory import AccessGrant
from ide.modules.auth.identity import Permission


class RoleAccessDirectory:
    """Test double that mirrors the retired role map. Production does not use it."""

    def __init__(self, mapping: dict[str, tuple[str, ...]]) -> None:
        self.mapping = mapping

    def resolve(
        self,
        *,
        issuer: str,
        subject: str,
        display_name: str | None,
        email: str | None,
        roles: frozenset[str] = frozenset(),
    ) -> AccessGrant:
        del issuer, subject, display_name, email
        granted = {
            Permission(code)
            for code, allowed in self.mapping.items()
            if roles.intersection(allowed)
        }
        return AccessGrant(user_id=1, active=True, permissions=frozenset(granted))


class FixedAccessDirectory:
    """Grant one permission set to every authenticated identity."""

    def __init__(
        self,
        permissions: set[Permission] | frozenset[Permission],
        *,
        active: bool = True,
    ):
        self.permissions = frozenset(permissions)
        self.active = active
        self.calls = 0

    def use(
        self,
        permissions: set[Permission] | frozenset[Permission],
        *,
        active: bool = True,
    ) -> None:
        self.permissions = frozenset(permissions)
        self.active = active

    def resolve(
        self,
        *,
        issuer: str,
        subject: str,
        display_name: str | None,
        email: str | None,
        roles: frozenset[str] = frozenset(),
    ) -> AccessGrant:
        del issuer, subject, display_name, email, roles
        self.calls += 1
        return AccessGrant(
            user_id=1,
            active=self.active,
            permissions=self.permissions if self.active else frozenset(),
        )


def grant(application, *permissions: Permission, active: bool = True) -> FixedAccessDirectory:
    directory = FixedAccessDirectory(set(permissions), active=active)
    application.state.access_directory = directory
    return directory


def grant_roles(application, mapping: dict[str, tuple[str, ...]]) -> RoleAccessDirectory:
    directory = RoleAccessDirectory(mapping)
    application.state.access_directory = directory
    return directory
