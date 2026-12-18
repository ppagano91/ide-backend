"""Resolve effective permissions after the identity provider has authenticated."""

from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.orm import Session, sessionmaker

from ide.modules.access.repository import AccessRepository
from ide.modules.auth.identity import Permission


@dataclass(frozen=True, slots=True)
class AccessGrant:
    """Catalog decision for one authenticated identity."""

    user_id: int
    active: bool
    permissions: frozenset[Permission]


class AccessDirectory(Protocol):
    """Look up or provision the catalog user and return effective permissions."""

    def resolve(
        self,
        *,
        issuer: str,
        subject: str,
        display_name: str | None,
        email: str | None,
        roles: frozenset[str] = frozenset(),
    ) -> AccessGrant:
        """Return the grant for this identity. New users receive no profiles."""


class PostgresAccessDirectory:
    """Provision the catalog user and read active profile permissions."""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def resolve(
        self,
        *,
        issuer: str,
        subject: str,
        display_name: str | None,
        email: str | None,
        roles: frozenset[str] = frozenset(),
    ) -> AccessGrant:
        del roles
        session = self._session_factory()
        try:
            repository = AccessRepository(session)
            user = repository.provision(
                issuer=issuer,
                subject=subject,
                display_name=display_name,
                email=email,
            )
            permissions = (
                repository.effective_permissions(user.id) if user.is_active else frozenset()
            )
            session.commit()
            return AccessGrant(user_id=user.id, active=user.is_active, permissions=permissions)
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
