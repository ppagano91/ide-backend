"""Move the internal catalog out of the public schema.

Revision ID: 0002_catalog_schema
Revises: 0001_internal_catalog
Create Date: 2026-11-07

"""

from collections.abc import Sequence

from alembic import op

revision: str = "0002_catalog_schema"
down_revision: str | Sequence[str] | None = "0001_internal_catalog"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CATALOG_SCHEMA = "ide_catalog"
CATALOG_TABLES = (
    "data_source",
    "geoserver_instance",
    "geonetwork_instance",
    "data_resource",
    "data_resource_column",
    "dataset",
    "dataset_metadata",
    "dataset_publication",
)


def upgrade() -> None:
    """Move the eight catalog tables, their indexes, and owned sequences."""
    op.execute(f"CREATE SCHEMA IF NOT EXISTS {CATALOG_SCHEMA}")
    op.execute(f"REVOKE ALL ON SCHEMA {CATALOG_SCHEMA} FROM PUBLIC")
    for table_name in CATALOG_TABLES:
        op.execute(f"ALTER TABLE public.{table_name} SET SCHEMA {CATALOG_SCHEMA}")


def downgrade() -> None:
    """Return the catalog tables to public without dropping their rows."""
    for table_name in reversed(CATALOG_TABLES):
        op.execute(f"ALTER TABLE {CATALOG_SCHEMA}.{table_name} SET SCHEMA public")
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1
                FROM pg_class AS relation
                JOIN pg_namespace AS namespace
                  ON namespace.oid = relation.relnamespace
                WHERE namespace.nspname = 'ide_catalog'
                  AND relation.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
            ) THEN
                EXECUTE 'DROP SCHEMA ide_catalog';
            END IF;
        END
        $$
        """
    )
