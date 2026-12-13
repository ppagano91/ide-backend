"""Move the catalog on a disposable database and prove the move is reversible.

Set IDE_CATALOG_MIGRATION_TEST=1. The test creates and drops the database
``ide_schema_migration`` on the same local server named by IDE_DATABASE_URL.
It does not connect to the application database ``ide``.
"""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.exc import IntegrityError, ProgrammingError

from test_catalog_postgres import _local_database_url

pytestmark = pytest.mark.skipif(
    os.environ.get("IDE_CATALOG_MIGRATION_TEST") != "1",
    reason="Set IDE_CATALOG_MIGRATION_TEST=1 to run the disposable schema migration.",
)

ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE = "ide_schema_migration"
PROBE_ROLE = "ide_geo_probe"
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
_URL_USERINFO = re.compile(r"postgresql\+psycopg://[^@\s]+@")


def test_catalog_move_preserves_rows_and_blocks_an_unprivileged_role() -> None:
    source = make_url(_local_database_url())
    if source.host not in {"localhost", "127.0.0.1"}:
        pytest.skip("The configured database server is not local.")
    if source.database == TEST_DATABASE:
        pytest.fail("The disposable database must not be the application database.")

    admin = source.set(database="postgres")
    target = source.set(database=TEST_DATABASE)
    admin_engine = create_engine(admin, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    target_engine = None
    try:
        with admin_engine.connect() as connection:
            _drop_database(connection)
            connection.execute(text(f"CREATE DATABASE {TEST_DATABASE}"))
        target_engine = create_engine(target, pool_pre_ping=True)
        _alembic(target, "upgrade", "0001_internal_catalog")
        with target_engine.begin() as connection:
            connection.execute(text("CREATE SCHEMA gis"))
            connection.execute(text("CREATE TABLE gis.parcels (id integer PRIMARY KEY, name text)"))
            connection.execute(text("INSERT INTO gis.parcels (id, name) VALUES (1, 'untouched')"))
            connection.execute(
                text("CREATE TABLE public.geo_roads (id integer PRIMARY KEY, name text)")
            )
            connection.execute(
                text("INSERT INTO public.geo_roads (id, name) VALUES (1, 'untouched')")
            )
            _insert_catalog(connection)
            before = _snapshot(connection, "public")

        _alembic(target, "upgrade", "head")
        _alembic(target, "check")
        with target_engine.begin() as connection:
            after = _snapshot(connection, "ide_catalog")
            assert after == before
            assert _tables(connection, "public").isdisjoint(
                set(CATALOG_TABLES) | {"alembic_version"}
            )
            assert set(CATALOG_TABLES).issubset(_tables(connection, "ide_catalog"))
            assert _revision(connection) == "0004_auth_sessions"
            assert "data_source_schema" in _tables(connection, "ide_catalog")
            assert {"auth_session", "auth_transaction"}.issubset(_tables(connection, "ide_catalog"))
            assert _identity_sequences(connection) == {"ide_catalog"}
            assert _scalar(connection, "select name from gis.parcels") == "untouched"
            assert _scalar(connection, "select name from public.geo_roads") == "untouched"
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(text("DELETE FROM ide_catalog.data_source WHERE id = 1"))
            _assert_probe_role_is_denied(connection)

        _alembic(target, "downgrade", "0001_internal_catalog")
        with target_engine.begin() as connection:
            restored = _snapshot(connection, "public")
            assert restored == before
            assert _revision(connection) == "0001_internal_catalog"
            assert "data_source" not in _tables(connection, "ide_catalog")
            assert _scalar(connection, "select name from gis.parcels") == "untouched"
            assert _scalar(connection, "select name from public.geo_roads") == "untouched"

        _alembic(target, "upgrade", "head")
        with target_engine.begin() as connection:
            assert _snapshot(connection, "ide_catalog") == before
            assert _revision(connection) == "0004_auth_sessions"
            assert "data_source_schema" in _tables(connection, "ide_catalog")
            assert {"auth_session", "auth_transaction"}.issubset(_tables(connection, "ide_catalog"))
    finally:
        if target_engine is not None:
            target_engine.dispose()
        with admin_engine.connect() as connection:
            _drop_database(connection)
            connection.execute(text(f"DROP ROLE IF EXISTS {PROBE_ROLE}"))
        admin_engine.dispose()


def _insert_catalog(connection: Connection) -> None:
    connection.execute(
        text(
            """
            INSERT INTO public.data_source (id, name, host, database_name, username)
            VALUES (1, 'preserved-cadastre', '203.0.113.10', 'geo', 'reader')
            """
        )
    )
    connection.execute(
        text(
            """
            INSERT INTO public.data_resource
                (id, source_id, schema_name, object_name, object_type)
            VALUES (1, 1, 'gis', 'parcels', 'TABLE')
            """
        )
    )
    connection.execute(
        text(
            """
            INSERT INTO public.data_resource_column (id, resource_id, column_name)
            VALUES (1, 1, 'name')
            """
        )
    )
    connection.execute(
        text(
            """
            INSERT INTO public.dataset (id, resource_id, code, name)
            VALUES (1, 1, 'parcels', 'Parcels')
            """
        )
    )
    connection.execute(
        text(
            """
            INSERT INTO public.geoserver_instance (id, name, base_url)
            VALUES (1, 'main', 'https://geo.example/geoserver')
            """
        )
    )
    connection.execute(
        text(
            """
            INSERT INTO public.geonetwork_instance (id, name, base_url)
            VALUES (1, 'main', 'https://geo.example/geonetwork')
            """
        )
    )
    connection.execute(
        text(
            """
            INSERT INTO public.dataset_publication
                (id, dataset_id, geoserver_id, workspace_name, layer_name)
            VALUES (1, 1, 1, 'cadastre', 'parcels')
            """
        )
    )
    connection.execute(
        text(
            """
            INSERT INTO public.dataset_metadata
                (id, dataset_id, geonetwork_id, record_uuid, is_primary)
            VALUES (1, 1, 1, 'record-1', true)
            """
        )
    )


def _snapshot(connection: Connection, schema: str) -> dict[str, list[tuple[object, ...]]]:
    captured: dict[str, list[tuple[object, ...]]] = {}
    for table_name in CATALOG_TABLES:
        rows = connection.execute(text(f"SELECT * FROM {schema}.{table_name} ORDER BY id")).all()
        captured[table_name] = [tuple(row) for row in rows]
    return captured


def _tables(connection: Connection, schema: str) -> set[str]:
    return set(
        connection.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = :schema"),
            {"schema": schema},
        ).scalars()
    )


def _revision(connection: Connection) -> str:
    return str(
        connection.execute(text("SELECT version_num FROM ide_catalog.alembic_version")).scalar()
    )


def _identity_sequences(connection: Connection) -> set[str]:
    return set(
        connection.execute(
            text(
                """
                SELECT sequence_namespace.nspname
                FROM pg_class AS sequence
                JOIN pg_namespace AS sequence_namespace
                  ON sequence_namespace.oid = sequence.relnamespace
                WHERE sequence.relkind = 'S'
                  AND sequence.relname LIKE '%\\_id_seq' ESCAPE '\\'
                """
            )
        ).scalars()
    )


def _scalar(connection: Connection, statement: str) -> object:
    return connection.execute(text(statement)).scalar()


def _assert_probe_role_is_denied(connection: Connection) -> None:
    connection.execute(
        text(
            f"""
            CREATE ROLE {PROBE_ROLE}
            NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
            """
        )
    )
    attributes = connection.execute(
        text(
            """
            SELECT rolsuper, rolcreatedb, rolcreaterole
            FROM pg_roles
            WHERE rolname = :role
            """
        ),
        {"role": PROBE_ROLE},
    ).one()
    assert attributes == (False, False, False)
    connection.execute(text(f"GRANT CONNECT ON DATABASE {TEST_DATABASE} TO {PROBE_ROLE}"))
    connection.execute(text(f"SET LOCAL ROLE {PROBE_ROLE}"))
    statements = (
        "SELECT id FROM ide_catalog.data_source",
        """
        INSERT INTO ide_catalog.data_source (name, host, database_name, username)
        VALUES ('blocked', '203.0.113.10', 'geo', 'reader')
        """,
        "UPDATE ide_catalog.data_source SET name = 'blocked' WHERE id = 1",
        "DELETE FROM ide_catalog.data_source WHERE id = 1",
    )
    for statement in statements:
        with pytest.raises(ProgrammingError) as caught, connection.begin_nested():
            connection.execute(text(statement))
        original = caught.value.orig
        assert getattr(original, "sqlstate", None) == "42501"
    connection.execute(text("RESET ROLE"))


def _drop_database(connection: Connection) -> None:
    connection.execute(
        text(
            """
            SELECT pg_terminate_backend(pid)
            FROM pg_stat_activity
            WHERE datname = :database
              AND pid <> pg_backend_pid()
            """
        ),
        {"database": TEST_DATABASE},
    )
    connection.execute(text(f"DROP DATABASE IF EXISTS {TEST_DATABASE}"))


def _alembic(url: object, *args: str) -> None:
    rendered = (
        url.render_as_string(hide_password=False) if hasattr(url, "render_as_string") else str(url)
    )
    env = os.environ.copy()
    env["IDE_ENVIRONMENT"] = "test"
    env["IDE_DATABASE_URL"] = rendered
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output = _URL_USERINFO.sub(
        "postgresql+psycopg://***@",
        f"{completed.stdout}\n{completed.stderr}",
    )
    assert completed.returncode == 0, output
