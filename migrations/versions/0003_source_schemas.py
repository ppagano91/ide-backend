"""Store the schemas each data source is allowed to discover.

Revision ID: 0003_source_schemas
Revises: 0002_catalog_schema
Create Date: 2026-11-10

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_source_schemas"
down_revision: str | Sequence[str] | None = "0002_catalog_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the per-source schema allow-list. Existing sources stay unrestricted-empty."""
    op.create_table(
        "data_source_schema",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("schema_name", sa.String(length=63), nullable=False),
        sa.Column("is_enabled", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["ide_catalog.data_source.id"],
            name="fk_data_source_schema_source_id",
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("source_id", "schema_name", name="uq_data_source_schema_name"),
        schema="ide_catalog",
    )


def downgrade() -> None:
    """Remove the schema allow-list. Registered resources are left in place."""
    op.drop_table("data_source_schema", schema="ide_catalog")
