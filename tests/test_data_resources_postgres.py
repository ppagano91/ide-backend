"""Real PostgreSQL/PostGIS discovery. This module does not simulate catalog rows.

Set IDE_RESOURCE_DISCOVERY_TEST=1. The test creates and drops the database
``ide_discovery_test`` and the role ``ide_geo_reader``. It does not modify the
application database ``ide``.
"""

import os
import secrets
import string
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from ide.modules.data_resources.introspection import PostgresIntrospector, PrivilegeRejected
from ide.modules.data_resources.repository import DataResourceRepository
from ide.modules.data_resources.schemas import DataResourceCreate
from ide.modules.data_resources.service import DataResourceRejected, DataResourceService
from ide.modules.data_sources.destinations import DestinationPolicy
from ide.modules.data_sources.secrets import EnvSecretResolver
from ide.modules.data_sources.service import InternalCatalog
from test_catalog_move import _alembic
from test_catalog_postgres import _local_database_url

pytestmark = pytest.mark.skipif(
    os.environ.get("IDE_RESOURCE_DISCOVERY_TEST") != "1",
    reason="Set IDE_RESOURCE_DISCOVERY_TEST=1 to discover a disposable PostGIS database.",
)

ROOT = Path(__file__).resolve().parents[1]
TEST_DATABASE = "ide_discovery_test"
READER_ROLE = "ide_geo_reader"
SECRET_ENV = "IDE_DISCOVERY_TEST_PASSWORD"


def test_discovery_reads_postgis_catalogs_without_changing_rows() -> None:
    source = make_url(_local_database_url())
    if source.host not in {"localhost", "127.0.0.1"}:
        pytest.skip("The configured database server is not local.")
    if source.database == TEST_DATABASE:
        pytest.fail("The disposable database must not be the application database.")

    password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
    previous = os.environ.get(SECRET_ENV)
    os.environ[SECRET_ENV] = password
    admin = source.set(database="postgres")
    target = source.set(database=TEST_DATABASE)
    admin_engine = create_engine(admin, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    target_engine = None
    repository: DataResourceRepository | None = None
    try:
        with admin_engine.connect() as connection:
            _drop_database(connection)
            connection.execute(text(f"DROP ROLE IF EXISTS {READER_ROLE}"))
            connection.execute(text(f"CREATE DATABASE {TEST_DATABASE}"))
        target_engine = create_engine(target, pool_pre_ping=True)
        _alembic(target, "upgrade", "head")
        with target_engine.begin() as connection:
            _prepare_geographic_database(connection, password)
            source_id = int(
                connection.execute(
                    text(
                        """
                        INSERT INTO ide_catalog.data_source (
                            name, host, port, database_name, username,
                            credential_reference, is_active
                        )
                        VALUES (
                            'cadastre', '127.0.0.1', 5432, :database, :username,
                            :reference, true
                        )
                        RETURNING id
                        """
                    ),
                    {
                        "database": TEST_DATABASE,
                        "username": READER_ROLE,
                        "reference": f"env:{SECRET_ENV}",
                    },
                ).scalar_one()
            )
            connection.execute(
                text(
                    """
                    INSERT INTO ide_catalog.data_source_schema
                        (source_id, schema_name, is_enabled)
                    VALUES (:source_id, 'gis', true)
                    """
                ),
                {"source_id": source_id},
            )

        service, repository = _service(target_engine, source)
        schemas, schema_total = service.list_schemas(source_id, limit=50, offset=0)
        assert schemas == ["gis"]
        assert schema_total == 1
        relations, relation_total = service.list_discovered(
            source_id, schema_name=None, limit=50, offset=0
        )
        found = {(row.schema_name, row.object_name, row.object_type) for row in relations}
        assert relation_total == 4
        assert found == {
            ("gis", "parcels", "TABLE"),
            ("gis", "owners", "TABLE"),
            ("gis", "parcel_names", "VIEW"),
            ("gis", "parcel_summary", "MATERIALIZED_VIEW"),
        }
        detail = service.describe(source_id, "gis", "parcels")
        assert detail.primary_key is not None
        assert detail.primary_key.columns == ("country_code", "local_id")
        columns = {column.name: column for column in detail.columns}
        assert columns["name"].data_type == "text"
        assert "geometry" in columns["geom"].data_type
        geometries = {item.name: item for item in detail.geometries}
        assert geometries["geom"].storage == "geometry"
        assert geometries["geom"].geometry_type == "Point"
        assert geometries["geom"].srid == 4326
        assert geometries["area"].storage == "geography"
        assert geometries["area"].geometry_type == "Polygon"
        assert geometries["area"].srid == 4326
        assert geometries["loose"].geometry_type is None
        assert geometries["loose"].srid is None
        owners = service.describe(source_id, "gis", "owners")
        assert owners.foreign_keys[0].columns == ("country_code", "local_id")
        assert owners.foreign_keys[0].referenced_table == "parcels"
        _assert_reader_cannot_write_or_read_catalog(password)

        with target_engine.begin() as connection:
            connection.execute(text("CREATE SCHEMA later"))
            connection.execute(text("CREATE TABLE later.markers (id integer PRIMARY KEY)"))
            connection.execute(text("CREATE TABLE gis.buildings (id integer PRIMARY KEY)"))
            connection.execute(text(f"GRANT USAGE ON SCHEMA later TO {READER_ROLE}"))
            connection.execute(text(f"GRANT SELECT ON later.markers TO {READER_ROLE}"))
            connection.execute(text(f"GRANT SELECT ON gis.buildings TO {READER_ROLE}"))
            connection.execute(
                text(
                    """
                    INSERT INTO ide_catalog.data_source_schema
                        (source_id, schema_name, is_enabled)
                    VALUES (:source_id, 'later', true)
                    """
                ),
                {"source_id": source_id},
            )
        schemas_after, _total = service.list_schemas(source_id, limit=50, offset=0)
        assert schemas_after == ["gis", "later"]
        relations_after, _relation_total = service.list_discovered(
            source_id,
            schema_name="gis",
            limit=50,
            offset=0,
        )
        assert "buildings" in {row.object_name for row in relations_after}

        registered = service.register(
            DataResourceCreate(source_id=source_id, schema_name="gis", object_name="parcels")
        )
        assert registered.is_active is False
        assert registered.validation_status == "VALID"
        assert registered.object_type == "TABLE"
        assert registered.display_srid is None
        with pytest.raises(DataResourceRejected) as duplicate:
            service.register(
                DataResourceCreate(source_id=source_id, schema_name="gis", object_name="parcels")
            )
        assert duplicate.value.code == "resource_conflict"
        with target_engine.connect() as connection:
            assert (
                connection.execute(text("SELECT count(*) FROM ide_catalog.dataset")).scalar_one()
                == 0
            )
            assert (
                connection.execute(text("SELECT name FROM gis.parcels")).scalar_one() == "sentinel"
            )
            assert connection.execute(text("SELECT count(*) FROM gis.parcels")).scalar_one() == 1

        with pytest.raises(PrivilegeRejected):
            PostgresIntrospector(timeout_seconds=5, sslmode="disable").list_schemas(
                host="127.0.0.1",
                port=5432,
                database_name=TEST_DATABASE,
                username=str(source.username),
                password=source.password or "",
                allowed_schemas=("gis",),
                limit=10,
                offset=0,
            )

        stored = repository.get_source(source_id)
        assert stored is not None
        verified_at = registered.last_verified_at
        stored.port = 1
        repository._session.commit()
        checked, outcome = service.verify(registered.id)
        assert outcome == "unavailable"
        assert checked.validation_status == "VALID"
        assert checked.last_verified_at == verified_at

        stored.port = 5432
        repository._session.commit()
        with target_engine.begin() as connection:
            connection.execute(text("DROP TABLE gis.parcels CASCADE"))
        removed, removed_outcome = service.verify(registered.id)
        assert removed_outcome == "not_found"
        assert removed.validation_status == "NOT_FOUND"
        assert repository.get(registered.id) is not None
    finally:
        if repository is not None:
            repository._session.close()
        if target_engine is not None:
            target_engine.dispose()
        with admin_engine.connect() as connection:
            _drop_database(connection)
            connection.execute(text(f"DROP ROLE IF EXISTS {READER_ROLE}"))
        admin_engine.dispose()
        if previous is None:
            os.environ.pop(SECRET_ENV, None)
        else:
            os.environ[SECRET_ENV] = previous


def _service(
    engine: object, internal_url: object
) -> tuple[DataResourceService, DataResourceRepository]:
    session = Session(engine)  # type: ignore[arg-type]
    repository = DataResourceRepository(session)
    rendered = internal_url.set(database="ide").render_as_string(hide_password=False)  # type: ignore[attr-defined]
    service = DataResourceService(
        repository,
        DestinationPolicy.from_entries(("127.0.0.1:5432", "127.0.0.1:1")),
        EnvSecretResolver(),
        PostgresIntrospector(timeout_seconds=5, sslmode="disable"),
        InternalCatalog.from_url(rendered),
    )
    return service, repository


def _prepare_geographic_database(connection: object, password: str) -> None:
    statements = (
        "CREATE EXTENSION IF NOT EXISTS postgis",
        "CREATE SCHEMA gis",
        "CREATE SCHEMA secret",
        """
        CREATE TABLE gis.parcels (
            country_code text NOT NULL,
            local_id integer NOT NULL,
            name text,
            geom geometry(Point, 4326),
            area geography(Polygon, 4326),
            loose geometry,
            PRIMARY KEY (country_code, local_id)
        )
        """,
        """
        INSERT INTO gis.parcels (country_code, local_id, name, geom, area)
        VALUES (
            'AR',
            1,
            'sentinel',
            ST_SetSRID(ST_MakePoint(1, 2), 4326),
            ST_GeogFromText('SRID=4326;POLYGON((0 0,1 0,1 1,0 1,0 0))')
        )
        """,
        """
        CREATE TABLE gis.owners (
            owner_id integer PRIMARY KEY,
            country_code text NOT NULL,
            local_id integer NOT NULL,
            FOREIGN KEY (country_code, local_id)
                REFERENCES gis.parcels (country_code, local_id)
        )
        """,
        """
        CREATE VIEW gis.parcel_names AS
        SELECT country_code, local_id, name FROM gis.parcels
        """,
        """
        CREATE MATERIALIZED VIEW gis.parcel_summary AS
        SELECT country_code, count(*)::integer AS parcel_count
        FROM gis.parcels
        GROUP BY country_code
        WITH DATA
        """,
        "CREATE TABLE secret.hidden (id integer PRIMARY KEY)",
    )
    for statement in statements:
        connection.execute(text(statement))  # type: ignore[attr-defined]
    connection.execute(  # type: ignore[attr-defined]
        text(
            f"""
            CREATE ROLE {READER_ROLE}
            LOGIN PASSWORD '{password}'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT
            """
        )
    )
    grants = (
        f"GRANT CONNECT ON DATABASE {TEST_DATABASE} TO {READER_ROLE}",
        f"GRANT USAGE ON SCHEMA gis, secret TO {READER_ROLE}",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA gis TO {READER_ROLE}",
        f"GRANT SELECT ON secret.hidden TO {READER_ROLE}",
    )
    for statement in grants:
        connection.execute(text(statement))  # type: ignore[attr-defined]


def _assert_reader_cannot_write_or_read_catalog(password: str) -> None:
    with psycopg.connect(
        host="127.0.0.1",
        hostaddr="127.0.0.1",
        port=5432,
        dbname=TEST_DATABASE,
        user=READER_ROLE,
        password=password,
        sslmode="disable",
        connect_timeout=5,
    ) as connection:
        for statement in (
            "SELECT id FROM ide_catalog.data_source",
            "INSERT INTO gis.parcels (country_code, local_id, name) VALUES ('ZZ', 2, 'changed')",
            "UPDATE gis.parcels SET name = 'changed'",
            "DELETE FROM gis.parcels",
        ):
            with pytest.raises(psycopg.Error) as caught, connection.transaction():
                connection.execute(statement)
            assert caught.value.sqlstate == "42501"


def _drop_database(connection: object) -> None:
    connection.execute(  # type: ignore[attr-defined]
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
    connection.execute(text(f"DROP DATABASE IF EXISTS {TEST_DATABASE}"))  # type: ignore[attr-defined]
