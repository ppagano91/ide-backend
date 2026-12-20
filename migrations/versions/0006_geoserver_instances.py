"""Add the GeoServer username and the geoserver:manage permission.

Revision ID: 0006_geoserver_instances
Revises: 0005_access_control
Create Date: 2026-12-20

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006_geoserver_instances"
down_revision: str | Sequence[str] | None = "0005_access_control"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Store the REST username and grant the new permission only to administrator."""
    op.add_column(
        "geoserver_instance",
        sa.Column("username", sa.String(length=256), nullable=True),
        schema="ide_catalog",
    )
    op.execute(
        sa.text(
            """
            INSERT INTO ide_catalog.permission (code, name)
            SELECT 'geoserver:manage', 'Administrar GeoServer'
            WHERE NOT EXISTS (
                SELECT 1 FROM ide_catalog.permission WHERE code = 'geoserver:manage'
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
              ON permission.code = 'geoserver:manage'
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
    """Remove the GeoServer permission and the username column."""
    op.execute(
        sa.text(
            """
            DELETE FROM ide_catalog.profile_permission
            WHERE permission_id IN (
                SELECT id FROM ide_catalog.permission WHERE code = 'geoserver:manage'
            )
            """
        )
    )
    op.execute(sa.text("DELETE FROM ide_catalog.permission WHERE code = 'geoserver:manage'"))
    op.drop_column("geoserver_instance", "username", schema="ide_catalog")
