"""Create the first administrator from an explicit issuer and subject.

This command is not an HTTP endpoint. It refuses to run when another active
administrator already exists, and it is idempotent for the same identity.
"""

from __future__ import annotations

import argparse
import sys

from ide.core.config import get_settings
from ide.core.database import get_session_factory
from ide.modules.access.models import AccessProfile
from ide.modules.access.repository import AccessRepository
from ide.modules.auth.identity import Permission

ADMIN_PROFILE_CODE = "administrator"

_PERMISSION_NAMES = {
    Permission.DATA_SOURCES_MANAGE: "Administrar conexiones",
    Permission.DATA_RESOURCES_DISCOVER: "Consultar recursos",
    Permission.DATA_RESOURCES_MANAGE: "Administrar recursos",
    Permission.DATASETS_MANAGE: "Administrar datasets",
    Permission.USERS_MANAGE: "Administrar usuarios",
    Permission.PROFILES_MANAGE: "Administrar perfiles",
    Permission.GEOSERVER_MANAGE: "Administrar GeoServer",
    Permission.PUBLICATIONS_MANAGE: "Publicar datasets",
}


class BootstrapRefused(Exception):
    """The first administrator cannot be created under the current catalog state."""


def bootstrap_administrator(repository: AccessRepository, *, issuer: str, subject: str) -> str:
    """Ensure one administrator. Return ``created`` or ``unchanged``."""
    _seed_permissions(repository)
    profile = _administrator_profile(repository)
    admins = repository.active_admin_ids()
    user = repository.find_identity(issuer, subject)
    if admins and (user is None or user.id not in admins):
        raise BootstrapRefused("An active administrator already exists.")
    if user is None:
        user = repository.provision(
            issuer=issuer,
            subject=subject,
            display_name=None,
            email=None,
        )
    user.is_active = True
    repository.assign_profile(user.id, profile.id)
    repository.commit()
    if user.id in admins:
        return "unchanged"
    return "created"


def _seed_permissions(repository: AccessRepository) -> None:
    from ide.modules.access.models import PermissionRow

    for permission, name in _PERMISSION_NAMES.items():
        if repository.get_permission(permission.value) is None:
            repository._session.add(PermissionRow(code=permission.value, name=name))
    repository._session.flush()


def _administrator_profile(repository: AccessRepository) -> AccessProfile:
    profile = repository.find_profile_code(ADMIN_PROFILE_CODE)
    if profile is None:
        profile = AccessProfile(
            code=ADMIN_PROFILE_CODE,
            name="Administrador",
            description=None,
            is_active=True,
        )
        repository.add_profile(profile)
    profile.is_active = True
    for permission in Permission:
        row = repository.get_permission(permission.value)
        if row is not None:
            repository.assign_permission(profile.id, row.id)
    repository._session.flush()
    return profile


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Create the first IDE administrator.")
    parser.add_argument("--issuer", required=True)
    parser.add_argument("--subject", required=True)
    args = parser.parse_args(argv)
    issuer = args.issuer.strip()
    subject = args.subject.strip()
    if not issuer or not subject or len(issuer) > 512 or len(subject) > 256:
        print("Issuer and subject are required.", file=sys.stderr)
        return 2
    get_settings.cache_clear()
    session = get_session_factory()()
    try:
        result = bootstrap_administrator(AccessRepository(session), issuer=issuer, subject=subject)
    except BootstrapRefused as exc:
        session.rollback()
        print(str(exc), file=sys.stderr)
        return 1
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
