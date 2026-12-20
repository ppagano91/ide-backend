"""Record GeoServer publication details and the publications:manage permission.

Revision ID: 0007_dataset_publications
Revises: 0006_geoserver_instances
Create Date: 2026-12-20

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007_dataset_publications"
down_revision: str | Sequence[str] | None = "0006_geoserver_instances"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Keep datastore identity and grant publication only to administrator."""
    columns = (
        sa.Column("datastore_name", sa.String(length=256), nullable=True),
        sa.Column("feature_type_name", sa.String(length=256), nullable=True),
        sa.Column("native_name", sa.String(length=64), nullable=True),
        sa.Column("geometry_column", sa.String(length=64), nullable=True),
        sa.Column("geometry_type", sa.String(length=64), nullable=True),
        sa.Column("native_srid", sa.BigInteger(), nullable=True),
        sa.Column("datastore_host", sa.String(length=256), nullable=True),
        sa.Column("datastore_port", sa.BigInteger(), nullable=True),
        sa.Column("datastore_database", sa.String(length=256), nullable=True),
        sa.Column("datastore_schema", sa.String(length=64), nullable=True),
        sa.Column("datastore_username", sa.String(length=256), nullable=True),
        sa.Column("datastore_credential_reference", sa.Text(), nullable=True),
        sa.Column(
            "datastore_managed",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
        sa.Column(
            "layer_managed",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )
    for column in columns:
        op.add_column("dataset_publication", column, schema="ide_catalog")
    op.execute(
        sa.text(
            """
            INSERT INTO ide_catalog.permission (code, name)
            SELECT 'publications:manage', 'Publicar datasets'
            WHERE NOT EXISTS (
                SELECT 1 FROM ide_catalog.permission WHERE code = 'publications:manage'
            )
            """
        )
    )
    op.execute(
        sa.text(
            """
            INSERT INTO ide_catalog.profile_permission (profile_id, permission_id)
            SELECT profile.id, permission.id
            FROM ide_catalog.access_profile AS profile
            JOIN ide_catalog.permission AS permission
              ON permission.code = 'publications:manage'
            WHERE profile.code = 'administrator'
              AND NOT EXISTS (
                SELECT 1
                FROM ide_catalog.profile_permission AS assigned
                WHERE assigned.profile_id = profile.id
                  AND assigned.permission_id = permission.id
              )
            """
        )
    )


def downgrade() -> None:
    """Remove the publication permission and the added publication columns."""
    op.execute(
        sa.text(
            """
            DELETE FROM ide_catalog.profile_permission
            WHERE permission_id IN (
                SELECT id FROM ide_catalog.permission WHERE code = 'publications:manage'
            )
            """
        )
    )
    op.execute(sa.text("DELETE FROM ide_catalog.permission WHERE code = 'publications:manage'"))
    for name in (
        "layer_managed",
        "datastore_managed",
        "datastore_credential_reference",
        "datastore_username",
        "datastore_schema",
        "datastore_database",
        "datastore_port",
        "datastore_host",
        "native_srid",
        "geometry_type",
        "geometry_column",
        "native_name",
        "feature_type_name",
        "datastore_name",
    ):
        op.drop_column("dataset_publication", name, schema="ide_catalog")
