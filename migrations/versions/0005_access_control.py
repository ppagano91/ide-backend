"""Store users, profiles, and functional permissions in the internal catalog.

Revision ID: 0005_access_control
Revises: 0004_auth_sessions
Create Date: 2026-12-18

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_access_control"
down_revision: str | Sequence[str] | None = "0004_auth_sessions"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PERMISSIONS = (
    ("data_sources:manage", "Administrar conexiones"),
    ("data_resources:discover", "Consultar recursos"),
    ("data_resources:manage", "Administrar recursos"),
    ("datasets:manage", "Administrar datasets"),
    ("users:manage", "Administrar usuarios"),
    ("profiles:manage", "Administrar perfiles"),
)


def upgrade() -> None:
    """Add authorization tables. New users receive no profile."""
    op.create_table(
        "app_user",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("issuer", sa.String(length=512), nullable=False),
        sa.Column("subject", sa.String(length=256), nullable=False),
        sa.Column("display_name", sa.String(length=256), nullable=True),
        sa.Column("email", sa.String(length=256), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("issuer", "subject", name="uq_app_user_issuer_subject"),
        sa.CheckConstraint("char_length(subject) > 0", name="ck_app_user_subject"),
        sa.CheckConstraint("char_length(issuer) > 0", name="ck_app_user_issuer"),
        schema="ide_catalog",
    )
    op.create_table(
        "access_profile",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("code", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=256), nullable=False),
        sa.Column("description", sa.String(length=512), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.UniqueConstraint("code", name="uq_access_profile_code"),
        sa.CheckConstraint(
            "code ~ '^[a-z][a-z0-9_-]{0,127}$'",
            name="ck_access_profile_code",
        ),
        schema="ide_catalog",
    )
    op.create_table(
        "permission",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("code", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.UniqueConstraint("code", name="uq_permission_code"),
        schema="ide_catalog",
    )
    op.create_table(
        "user_profile",
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("profile_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["ide_catalog.app_user.id"],
            name="fk_user_profile_user_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["profile_id"],
            ["ide_catalog.access_profile.id"],
            name="fk_user_profile_profile_id",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("user_id", "profile_id"),
        sa.UniqueConstraint("user_id", "profile_id", name="uq_user_profile_pair"),
        schema="ide_catalog",
    )
    op.create_table(
        "profile_permission",
        sa.Column("profile_id", sa.BigInteger(), nullable=False),
        sa.Column("permission_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["profile_id"],
            ["ide_catalog.access_profile.id"],
            name="fk_profile_permission_profile_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["permission_id"],
            ["ide_catalog.permission.id"],
            name="fk_profile_permission_permission_id",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("profile_id", "permission_id"),
        sa.UniqueConstraint("profile_id", "permission_id", name="uq_profile_permission_pair"),
        schema="ide_catalog",
    )
    op.create_index(
        "ix_user_profile_profile_id",
        "user_profile",
        ["profile_id"],
        schema="ide_catalog",
    )
    op.create_index(
        "ix_profile_permission_permission_id",
        "profile_permission",
        ["permission_id"],
        schema="ide_catalog",
    )
    permission = sa.table(
        "permission",
        sa.column("code", sa.String),
        sa.column("name", sa.String),
        schema="ide_catalog",
    )
    op.bulk_insert(
        permission,
        [{"code": code, "name": name} for code, name in _PERMISSIONS],
    )


def downgrade() -> None:
    """Remove authorization tables. Browser sessions stay in place."""
    op.drop_index(
        "ix_profile_permission_permission_id",
        table_name="profile_permission",
        schema="ide_catalog",
    )
    op.drop_index("ix_user_profile_profile_id", table_name="user_profile", schema="ide_catalog")
    op.drop_table("profile_permission", schema="ide_catalog")
    op.drop_table("user_profile", schema="ide_catalog")
    op.drop_table("permission", schema="ide_catalog")
    op.drop_table("access_profile", schema="ide_catalog")
    op.drop_table("app_user", schema="ide_catalog")
