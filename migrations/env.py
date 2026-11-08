"""Alembic environment for the internal IDE database.

Online commands connect only when Alembic runs them. This module does not call
``Base.metadata.create_all()``. Point ``IDE_DATABASE_URL`` only at the internal
IDE database, never at an external PostGIS source.
"""

import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import create_engine, pool, text
from sqlalchemy.engine import Connection

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC = PROJECT_ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import ide.modules.registry  # noqa: F401
from ide.core.config import get_settings
from ide.core.database import (
    CATALOG_SCHEMA,
    Base,
    include_catalog_name,
    include_catalog_object,
)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _configure_kwargs() -> dict[str, object]:
    return {
        "target_metadata": target_metadata,
        "version_table_schema": CATALOG_SCHEMA,
        "include_schemas": True,
        "include_name": include_catalog_name,
        "include_object": include_catalog_object,
        "compare_type": True,
    }


def _prepare_version_schema(connection: Connection) -> None:
    """Keep one version table, inside the catalog schema, before Alembic reads it."""
    execute = connection.execute
    execute(text(f"CREATE SCHEMA IF NOT EXISTS {CATALOG_SCHEMA}"))
    execute(text(f"REVOKE ALL ON SCHEMA {CATALOG_SCHEMA} FROM PUBLIC"))
    public_version = execute(
        text(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_class AS relation
                JOIN pg_namespace AS namespace
                  ON namespace.oid = relation.relnamespace
                WHERE namespace.nspname = 'public'
                  AND relation.relname = 'alembic_version'
            )
            """
        )
    ).scalar()
    catalog_version = execute(
        text(
            """
            SELECT EXISTS (
                SELECT 1
                FROM pg_class AS relation
                JOIN pg_namespace AS namespace
                  ON namespace.oid = relation.relnamespace
                WHERE namespace.nspname = 'ide_catalog'
                  AND relation.relname = 'alembic_version'
            )
            """
        )
    ).scalar()
    if public_version and catalog_version:
        raise RuntimeError(
            "alembic_version exists in both public and ide_catalog. Refusing to choose a history."
        )
    if public_version:
        execute(text("ALTER TABLE public.alembic_version SET SCHEMA ide_catalog"))
    connection.commit()


def run_migrations_offline() -> None:
    """Emit SQL without opening a connection."""
    settings = get_settings()
    context.configure(
        url=settings.database_url.get_secret_value(),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        **_configure_kwargs(),
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Apply migrations to the internal IDE database."""
    settings = get_settings()
    connectable = create_engine(
        settings.database_url.get_secret_value(),
        poolclass=pool.NullPool,
        echo=False,
    )
    with connectable.connect() as connection:
        _prepare_version_schema(connection)
        context.configure(connection=connection, **_configure_kwargs())
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
