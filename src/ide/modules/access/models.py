"""Users, profiles, and functional permissions of the internal catalog."""

from __future__ import annotations

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    String,
    UniqueConstraint,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ide.core.database import CATALOG_SCHEMA, Base, in_catalog
from ide.core.timestamps import TimestampMixin


class AppUser(TimestampMixin, Base):
    """A person known by issuer and subject. Tokens and passwords are not stored."""

    __tablename__ = "app_user"
    __table_args__ = in_catalog(
        UniqueConstraint("issuer", "subject", name="uq_app_user_issuer_subject"),
        CheckConstraint("char_length(subject) > 0", name="ck_app_user_subject"),
        CheckConstraint("char_length(issuer) > 0", name="ck_app_user_issuer"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    issuer: Mapped[str] = mapped_column(String(512), nullable=False)
    subject: Mapped[str] = mapped_column(String(256), nullable=False)
    display_name: Mapped[str | None] = mapped_column(String(256))
    email: Mapped[str | None] = mapped_column(String(256))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=true())
    profiles: Mapped[list[AccessProfile]] = relationship(
        secondary=f"{CATALOG_SCHEMA}.user_profile",
        back_populates="users",
    )


class AccessProfile(TimestampMixin, Base):
    """A named set of functional permissions."""

    __tablename__ = "access_profile"
    __table_args__ = in_catalog(
        UniqueConstraint("code", name="uq_access_profile_code"),
        CheckConstraint("code ~ '^[a-z][a-z0-9_-]{0,127}$'", name="ck_access_profile_code"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    code: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[str | None] = mapped_column(String(512))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=true())
    users: Mapped[list[AppUser]] = relationship(
        secondary=f"{CATALOG_SCHEMA}.user_profile",
        back_populates="profiles",
    )
    permissions: Mapped[list[PermissionRow]] = relationship(
        secondary=f"{CATALOG_SCHEMA}.profile_permission",
        back_populates="profiles",
    )


class PermissionRow(Base):
    """One functional permission. The code is the stable identifier."""

    __tablename__ = "permission"
    __table_args__ = in_catalog(UniqueConstraint("code", name="uq_permission_code"))

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    profiles: Mapped[list[AccessProfile]] = relationship(
        secondary=f"{CATALOG_SCHEMA}.profile_permission",
        back_populates="permissions",
    )


class UserProfile(Base):
    """Assignment of one profile to one user."""

    __tablename__ = "user_profile"
    __table_args__ = in_catalog(Index("ix_user_profile_profile_id", "profile_id"))

    user_id: Mapped[int] = mapped_column(
        ForeignKey(
            f"{CATALOG_SCHEMA}.app_user.id",
            name="fk_user_profile_user_id",
            ondelete="RESTRICT",
        ),
        primary_key=True,
    )
    profile_id: Mapped[int] = mapped_column(
        ForeignKey(
            f"{CATALOG_SCHEMA}.access_profile.id",
            name="fk_user_profile_profile_id",
            ondelete="RESTRICT",
        ),
        primary_key=True,
    )


class ProfilePermission(Base):
    """Assignment of one permission to one profile."""

    __tablename__ = "profile_permission"
    __table_args__ = in_catalog(Index("ix_profile_permission_permission_id", "permission_id"))

    profile_id: Mapped[int] = mapped_column(
        ForeignKey(
            f"{CATALOG_SCHEMA}.access_profile.id",
            name="fk_profile_permission_profile_id",
            ondelete="RESTRICT",
        ),
        primary_key=True,
    )
    permission_id: Mapped[int] = mapped_column(
        ForeignKey(
            f"{CATALOG_SCHEMA}.permission.id",
            name="fk_profile_permission_permission_id",
            ondelete="RESTRICT",
        ),
        primary_key=True,
    )
