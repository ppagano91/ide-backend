"""Session persistence. PostgreSQL is the process store; memory is for tests.

A restarted process reads the same rows. Concurrent refreshes lock one session
so two requests cannot rotate the same refresh token.
"""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from ide.modules.auth.models import AuthSession, AuthTransaction


@dataclass
class StoredTransaction:
    """One unused login. The verifier ciphertext is bound to ``state_hash``."""

    state_hash: str
    nonce_hash: str
    code_verifier_ciphertext: bytes
    expires_at: datetime


@dataclass
class StoredSession:
    """One browser session. Token fields are ciphertext, not provider tokens."""

    key_hash: str
    subject: str
    issuer: str
    csrf_token: str
    access_ciphertext: bytes
    refresh_ciphertext: bytes
    id_token_ciphertext: bytes
    access_expires_at: datetime
    expires_at: datetime
    revoked: bool


class AuthRepository(Protocol):
    """Store login transactions and browser sessions."""

    def save_transaction(self, item: StoredTransaction) -> None:
        """Insert one unused login."""

    def take_transaction(self, state_hash: str) -> StoredTransaction | None:
        """Return and delete one login. An expired row is discarded."""

    def save_session(self, item: StoredSession) -> None:
        """Insert one session."""

    def lock_session(self, key_hash: str) -> Iterator[StoredSession | None]:
        """Yield one session while preventing a second refresh."""


class MemoryAuthRepository:
    """Process-local store. Two services can share one instance across a restart."""

    def __init__(self) -> None:
        self.transactions: dict[str, StoredTransaction] = {}
        self.sessions: dict[str, StoredSession] = {}
        self._guard = threading.Lock()
        self._session_locks: dict[str, threading.Lock] = {}

    def save_transaction(self, item: StoredTransaction) -> None:
        with self._guard:
            self.transactions[item.state_hash] = item

    def take_transaction(self, state_hash: str) -> StoredTransaction | None:
        with self._guard:
            item = self.transactions.pop(state_hash, None)
        if item is None or item.expires_at <= datetime.now(UTC):
            return None
        return item

    def save_session(self, item: StoredSession) -> None:
        with self._guard:
            self.sessions[item.key_hash] = item

    @contextmanager
    def lock_session(self, key_hash: str) -> Iterator[StoredSession | None]:
        with self._guard:
            lock = self._session_locks.setdefault(key_hash, threading.Lock())
        with lock:
            yield self.sessions.get(key_hash)


class PostgresAuthRepository:
    """Read and write ``ide_catalog`` session rows. Each call uses its own transaction."""

    def __init__(self, factory: sessionmaker[Session]) -> None:
        self._factory = factory

    def save_transaction(self, item: StoredTransaction) -> None:
        with self._factory() as db, db.begin():
            db.add(
                AuthTransaction(
                    state_hash=item.state_hash,
                    nonce_hash=item.nonce_hash,
                    code_verifier_ciphertext=item.code_verifier_ciphertext,
                    expires_at=item.expires_at,
                    created_at=datetime.now(UTC),
                )
            )

    def take_transaction(self, state_hash: str) -> StoredTransaction | None:
        with self._factory() as db, db.begin():
            row = db.execute(
                select(AuthTransaction).where(AuthTransaction.state_hash == state_hash)
            ).scalar_one_or_none()
            if row is None:
                return None
            item = StoredTransaction(
                state_hash=row.state_hash,
                nonce_hash=row.nonce_hash,
                code_verifier_ciphertext=bytes(row.code_verifier_ciphertext),
                expires_at=row.expires_at,
            )
            db.delete(row)
        if item.expires_at <= datetime.now(UTC):
            return None
        return item

    def save_session(self, item: StoredSession) -> None:
        now = datetime.now(UTC)
        with self._factory() as db, db.begin():
            db.add(_session_row(item, now))

    @contextmanager
    def lock_session(self, key_hash: str) -> Iterator[StoredSession | None]:
        db = self._factory()
        try:
            with db.begin():
                row = db.execute(
                    select(AuthSession).where(AuthSession.key_hash == key_hash).with_for_update()
                ).scalar_one_or_none()
                stored = None if row is None else _session_from_row(row)
                yield stored
                if row is not None and stored is not None:
                    _apply_session(row, stored)
        finally:
            db.close()


def _session_row(item: StoredSession, now: datetime) -> AuthSession:
    return AuthSession(
        key_hash=item.key_hash,
        subject=item.subject,
        issuer=item.issuer,
        csrf_token=item.csrf_token,
        access_ciphertext=item.access_ciphertext,
        refresh_ciphertext=item.refresh_ciphertext,
        id_token_ciphertext=item.id_token_ciphertext,
        access_expires_at=item.access_expires_at,
        expires_at=item.expires_at,
        revoked_at=now if item.revoked else None,
        created_at=now,
        updated_at=now,
    )


def _session_from_row(row: AuthSession) -> StoredSession:
    return StoredSession(
        key_hash=row.key_hash,
        subject=row.subject,
        issuer=row.issuer,
        csrf_token=row.csrf_token,
        access_ciphertext=bytes(row.access_ciphertext),
        refresh_ciphertext=bytes(row.refresh_ciphertext),
        id_token_ciphertext=bytes(row.id_token_ciphertext),
        access_expires_at=row.access_expires_at,
        expires_at=row.expires_at,
        revoked=row.revoked_at is not None,
    )


def _apply_session(row: AuthSession, item: StoredSession) -> None:
    row.subject = item.subject
    row.issuer = item.issuer
    row.csrf_token = item.csrf_token
    row.access_ciphertext = item.access_ciphertext
    row.refresh_ciphertext = item.refresh_ciphertext
    row.id_token_ciphertext = item.id_token_ciphertext
    row.access_expires_at = item.access_expires_at
    row.expires_at = item.expires_at
    row.revoked_at = datetime.now(UTC) if item.revoked else None
    row.updated_at = datetime.now(UTC)
