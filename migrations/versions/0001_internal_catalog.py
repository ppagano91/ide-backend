"""Create the internal IDE catalog.

Revision ID: 0001_internal_catalog
Revises:
Create Date: 2026-10-30

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_internal_catalog"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create the eight internal catalog tables."""
    op.create_table(
        "data_source",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=256), nullable=False),
        sa.Column("host", sa.String(length=256), nullable=False),
        sa.Column("port", sa.Integer(), server_default=sa.text("5432"), nullable=False),
        sa.Column("database_name", sa.String(length=256), nullable=False),
        sa.Column("username", sa.String(length=256), nullable=False),
        sa.Column("credential_reference", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.false(), nullable=False),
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
        sa.UniqueConstraint("name", name="uq_data_source_name"),
        sa.CheckConstraint("port >= 1 AND port <= 65535", name="ck_data_source_port"),
    )
    op.create_table(
        "geoserver_instance",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=256), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("credential_reference", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column(
            "availability_status",
            sa.String(length=32),
            server_default=sa.text("'UNKNOWN'"),
            nullable=False,
        ),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.UniqueConstraint("name", name="uq_geoserver_instance_name"),
        sa.UniqueConstraint("base_url", name="uq_geoserver_instance_base_url"),
        sa.CheckConstraint(
            "availability_status IN ('AVAILABLE', 'UNAVAILABLE', 'UNKNOWN')",
            name="ck_geoserver_instance_availability_status",
        ),
    )
    op.create_table(
        "geonetwork_instance",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("name", sa.String(length=256), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("credential_reference", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column(
            "availability_status",
            sa.String(length=32),
            server_default=sa.text("'UNKNOWN'"),
            nullable=False,
        ),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.UniqueConstraint("name", name="uq_geonetwork_instance_name"),
        sa.UniqueConstraint("base_url", name="uq_geonetwork_instance_base_url"),
        sa.CheckConstraint(
            "availability_status IN ('AVAILABLE', 'UNAVAILABLE', 'UNKNOWN')",
            name="ck_geonetwork_instance_availability_status",
        ),
    )
    op.create_table(
        "data_resource",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("schema_name", sa.String(length=64), nullable=False),
        sa.Column("object_name", sa.String(length=64), nullable=False),
        sa.Column("object_type", sa.String(length=32), nullable=False),
        sa.Column("display_srid", sa.Integer(), nullable=True),
        sa.Column("is_active", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column(
            "validation_status",
            sa.String(length=32),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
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
            ["data_source.id"],
            name="fk_data_resource_source_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "source_id",
            "schema_name",
            "object_name",
            name="uq_data_resource_identity",
        ),
        sa.CheckConstraint(
            "object_type IN ('TABLE', 'VIEW', 'MATERIALIZED_VIEW')",
            name="ck_data_resource_object_type",
        ),
        sa.CheckConstraint(
            "validation_status IN ('PENDING', 'VALID', 'NOT_FOUND', 'ERROR')",
            name="ck_data_resource_validation_status",
        ),
        sa.CheckConstraint(
            "display_srid IS NULL OR display_srid > 0",
            name="ck_data_resource_display_srid",
        ),
    )
    op.create_table(
        "data_resource_column",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("resource_id", sa.BigInteger(), nullable=False),
        sa.Column("column_name", sa.String(length=64), nullable=False),
        sa.Column("display_names", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("display_order", sa.Integer(), nullable=True),
        sa.Column("is_visible", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("is_editable", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("is_required", sa.Boolean(), nullable=True),
        sa.Column(
            "is_primary_geometry",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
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
            ["resource_id"],
            ["data_resource.id"],
            name="fk_data_resource_column_resource_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "resource_id",
            "column_name",
            name="uq_data_resource_column_name",
        ),
        sa.CheckConstraint(
            "display_order IS NULL OR display_order > 0",
            name="ck_data_resource_column_display_order",
        ),
        sa.CheckConstraint(
            "display_names IS NULL OR jsonb_typeof(display_names) = 'object'",
            name="ck_data_resource_column_display_names",
        ),
    )
    op.create_index(
        "uq_data_resource_column_primary_geometry",
        "data_resource_column",
        ["resource_id"],
        unique=True,
        postgresql_where=sa.text("is_primary_geometry"),
    )
    op.create_table(
        "dataset",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("resource_id", sa.BigInteger(), nullable=False),
        sa.Column("code", sa.String(length=128), nullable=False),
        sa.Column("name", sa.String(length=256), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'INACTIVE'"),
            nullable=False,
        ),
        sa.Column(
            "visibility",
            sa.String(length=32),
            server_default=sa.text("'PRIVATE'"),
            nullable=False,
        ),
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
            ["resource_id"],
            ["data_resource.id"],
            name="fk_dataset_resource_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("code", name="uq_dataset_code"),
        sa.UniqueConstraint("resource_id", name="uq_dataset_resource_id"),
        sa.CheckConstraint("status IN ('ACTIVE', 'INACTIVE')", name="ck_dataset_status"),
        sa.CheckConstraint(
            "visibility IN ('PUBLIC', 'PRIVATE')",
            name="ck_dataset_visibility",
        ),
    )
    op.create_table(
        "dataset_publication",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("dataset_id", sa.BigInteger(), nullable=False),
        sa.Column("geoserver_id", sa.BigInteger(), nullable=False),
        sa.Column("workspace_name", sa.String(length=256), nullable=False),
        sa.Column("layer_name", sa.String(length=256), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column(
            "validation_status",
            sa.String(length=32),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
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
            ["dataset_id"],
            ["dataset.id"],
            name="fk_dataset_publication_dataset_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["geoserver_id"],
            ["geoserver_instance.id"],
            name="fk_dataset_publication_geoserver_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "geoserver_id",
            "workspace_name",
            "layer_name",
            name="uq_dataset_publication_layer",
        ),
        sa.CheckConstraint(
            "validation_status IN ('PENDING', 'VALID', 'NOT_FOUND', 'ERROR')",
            name="ck_dataset_publication_validation_status",
        ),
    )
    op.create_index(
        "ix_dataset_publication_dataset_id",
        "dataset_publication",
        ["dataset_id"],
        unique=False,
    )
    op.create_table(
        "dataset_metadata",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True, nullable=False),
        sa.Column("dataset_id", sa.BigInteger(), nullable=False),
        sa.Column("geonetwork_id", sa.BigInteger(), nullable=False),
        sa.Column("record_uuid", sa.String(length=128), nullable=False),
        sa.Column("is_primary", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column(
            "validation_status",
            sa.String(length=32),
            server_default=sa.text("'PENDING'"),
            nullable=False,
        ),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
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
            ["dataset_id"],
            ["dataset.id"],
            name="fk_dataset_metadata_dataset_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["geonetwork_id"],
            ["geonetwork_instance.id"],
            name="fk_dataset_metadata_geonetwork_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint(
            "geonetwork_id",
            "record_uuid",
            name="uq_dataset_metadata_record",
        ),
        sa.CheckConstraint(
            "validation_status IN ('PENDING', 'VALID', 'NOT_FOUND', 'ERROR')",
            name="ck_dataset_metadata_validation_status",
        ),
    )
    op.create_index(
        "ix_dataset_metadata_dataset_id",
        "dataset_metadata",
        ["dataset_id"],
        unique=False,
    )
    op.create_index(
        "uq_dataset_metadata_primary_record",
        "dataset_metadata",
        ["dataset_id"],
        unique=True,
        postgresql_where=sa.text("is_primary"),
    )


def downgrade() -> None:
    """Drop the internal catalog tables."""
    op.drop_index("uq_dataset_metadata_primary_record", table_name="dataset_metadata")
    op.drop_index("ix_dataset_metadata_dataset_id", table_name="dataset_metadata")
    op.drop_table("dataset_metadata")
    op.drop_index("ix_dataset_publication_dataset_id", table_name="dataset_publication")
    op.drop_table("dataset_publication")
    op.drop_table("dataset")
    op.drop_index(
        "uq_data_resource_column_primary_geometry",
        table_name="data_resource_column",
    )
    op.drop_table("data_resource_column")
    op.drop_table("data_resource")
    op.drop_table("geonetwork_instance")
    op.drop_table("geoserver_instance")
    op.drop_table("data_source")
