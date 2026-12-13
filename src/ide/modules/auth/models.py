"""Persistent browser sessions and one-time login transactions.

Access tokens and refresh tokens are ciphertext. The cookie value and the
PKCE verifier are not stored in the clear.
"""

from datetime import datetime

from sqlalchemy import BigInteger, DateTime, Identity, LargeBinary, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ide.core.database import Base, in_catalog


class AuthTransaction(Base):
    """A short-lived Authorization Code request. The row is deleted on use."""

    __tablename__ = "auth_transaction"
    __table_args__ = in_catalog(
        UniqueConstraint("state_hash", name="uq_auth_transaction_state_hash"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    state_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    nonce_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    code_verifier_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class AuthSession(Base):
    """One browser session. The cookie holds the key; this row holds its hash."""

    __tablename__ = "auth_session"
    __table_args__ = in_catalog(
        UniqueConstraint("key_hash", name="uq_auth_session_key_hash"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    subject: Mapped[str] = mapped_column(String(256), nullable=False)
    issuer: Mapped[str] = mapped_column(String(512), nullable=False)
    csrf_token: Mapped[str] = mapped_column(String(128), nullable=False)
    access_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    refresh_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    id_token_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    access_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
