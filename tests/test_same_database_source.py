"""Same-database geographic access with a restricted role.

Set IDE_SAME_DATABASE_SOURCE_TEST=1. The test creates and drops
``ide_same_source_test`` and ``ide_other_source_test``. It does not connect
to the application database ``ide`` and does not change its roles.
"""

import os
import secrets
import string

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from ide.modules.data_resources.introspection import PostgresIntrospector
from ide.modules.data_resources.repository import DataResourceRepository
from ide.modules.data_resources.schemas import DataResourceCreate
from ide.modules.data_resources.service import DataResourceRejected, DataResourceService
from ide.modules.data_sources.connectivity import PostgresConnectivity
from ide.modules.data_sources.destinations import DestinationPolicy
from ide.modules.data_sources.repository import DataSourceRepository
from ide.modules.data_sources.schemas import DataSourceCreate
from ide.modules.data_sources.secrets import EnvSecretResolver
from ide.modules.data_sources.service import (
    DataSourceRejected,
    DataSourceService,
    InternalCatalog,
)
from test_catalog_move import _alembic
from test_catalog_postgres import _local_database_url

pytestmark = pytest.mark.skipif(
    os.environ.get("IDE_SAME_DATABASE_SOURCE_TEST") != "1",
    reason="Set IDE_SAME_DATABASE_SOURCE_TEST=1 to test a restricted same-database role.",
)

SAME_DATABASE = "ide_same_source_test"
OTHER_DATABASE = "ide_other_source_test"
READER = "ide_same_reader"
CATALOG_ROLE = "ide_same_catalog"
SWITCHER = "ide_same_switcher"
GLOBAL_ROLE = "ide_same_global"
OTHER_READER = "ide_other_reader"
SCHEMAS = ("transporte", "cultura", "catastro", "educacion")
_ENV_NAMES = {
    READER: "IDE_SAME_READER_PASSWORD",
    CATALOG_ROLE: "IDE_SAME_CATALOG_PASSWORD",
    SWITCHER: "IDE_SAME_SWITCHER_PASSWORD",
    GLOBAL_ROLE: "IDE_SAME_GLOBAL_PASSWORD",
    OTHER_READER: "IDE_OTHER_READER_PASSWORD",
    "admin": "IDE_SAME_ADMIN_PASSWORD",
}


def test_restricted_role_can_use_the_catalog_database() -> None:
    source = make_url(_local_database_url())
    if source.host not in {"localhost", "127.0.0.1"}:
        pytest.skip("The configured database server is not local.")
    if source.database in {SAME_DATABASE, OTHER_DATABASE}:
        pytest.fail("The disposable databases must not be the application database.")
    if not source.username:
        pytest.fail("The local database URL has no role name for the elevated-role check.")

    passwords = {name: _password() for name in _ENV_NAMES}
    if source.password:
        passwords["admin"] = source.password
    previous = {env: os.environ.get(env) for env in _ENV_NAMES.values()}
    for role, env_name in _ENV_NAMES.items():
        os.environ[env_name] = passwords[role]
    admin = source.set(database="postgres")
    same = source.set(database=SAME_DATABASE)
    other = source.set(database=OTHER_DATABASE)
    admin_engine = create_engine(admin, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    same_engine = None
    catalog = None
    try:
        with admin_engine.connect() as connection:
            _drop_database(connection, SAME_DATABASE)
            _drop_database(connection, OTHER_DATABASE)
            for role in (READER, CATALOG_ROLE, SWITCHER, GLOBAL_ROLE, OTHER_READER):
                connection.execute(text(f"DROP ROLE IF EXISTS {role}"))
            connection.execute(text(f"CREATE DATABASE {SAME_DATABASE}"))
        same_engine = create_engine(same, pool_pre_ping=True)
        _alembic(same, "upgrade", "head")
        with same_engine.begin() as connection:
            _prepare_same_database(connection, passwords)
        catalog = _services(same_engine)
        created = catalog.sources.create(
            DataSourceCreate(
                name="geographic",
                host="127.0.0.1",
                port=5432,
                database_name=SAME_DATABASE,
                username=READER,
                credential_reference=f"env:{_ENV_NAMES[READER]}",
            )
        )
        assert created.is_active is False
        enabled = catalog.sources.set_active(created.id, is_active=True)
        assert enabled.is_active is True
        for schema in SCHEMAS:
            catalog.sources.set_schema(created.id, schema, is_enabled=True)
        schemas, total = catalog.resources.list_schemas(created.id, limit=50, offset=0)
        assert schemas == sorted(SCHEMAS)
        assert total == 4
        detail = catalog.resources.describe(created.id, "transporte", "calles")
        assert detail.object_type == "TABLE"
        geometries = {item.name: item for item in detail.geometries}
        assert geometries["geom"].geometry_type == "Point"
        assert geometries["geom"].srid == 4326
        registered = catalog.resources.register(
            DataResourceCreate(
                source_id=created.id,
                schema_name="transporte",
                object_name="calles",
            )
        )
        assert registered.is_active is False
        assert registered.validation_status == "VALID"
        _assert_reader_cannot_touch_catalog(passwords[READER])
        _assert_rejected(
            catalog.sources,
            "superuser",
            str(source.username),
            _ENV_NAMES["admin"],
        )
        _assert_rejected(catalog.sources, "catalog-owner", CATALOG_ROLE, _ENV_NAMES[CATALOG_ROLE])
        _assert_rejected(catalog.sources, "role-switcher", SWITCHER, _ENV_NAMES[SWITCHER])
        _assert_rejected(catalog.sources, "global-reader", GLOBAL_ROLE, _ENV_NAMES[GLOBAL_ROLE])

        pending = catalog.sources.create(
            DataSourceCreate(
                name="other-database",
                host="127.0.0.1",
                port=5432,
                database_name=OTHER_DATABASE,
                username=OTHER_READER,
                credential_reference=f"env:{_ENV_NAMES[OTHER_READER]}",
            )
        )
        assert pending.is_active is False
        with admin_engine.connect() as connection:
            connection.execute(text(f"CREATE DATABASE {OTHER_DATABASE}"))
        other_engine = create_engine(other, pool_pre_ping=True)
        try:
            with other_engine.begin() as connection:
                _prepare_other_database(connection, passwords[OTHER_READER])
        finally:
            other_engine.dispose()
        verified = catalog.sources.verify(pending.id)
        assert verified.postgis_available is False
        unsafe_other = catalog.sources.create(
            DataSourceCreate(
                name="other-superuser",
                host="127.0.0.1",
                port=5432,
                database_name=OTHER_DATABASE,
                username=str(source.username),
                credential_reference=f"env:{_ENV_NAMES['admin']}",
            )
        )
        with pytest.raises(DataSourceRejected) as other_admin:
            catalog.sources.verify(unsafe_other.id)
        assert other_admin.value.code == "catalog_role_forbidden"

        with same_engine.begin() as connection:
            connection.execute(text(f"GRANT SELECT ON ide_catalog.data_source TO {READER}"))
            nombre = connection.execute(text("SELECT nombre FROM transporte.calles")).scalar_one()
            calles = connection.execute(text("SELECT count(*) FROM transporte.calles")).scalar_one()
            datasets = connection.execute(
                text("SELECT count(*) FROM ide_catalog.dataset")
            ).scalar_one()
            assert nombre == "sentinel"
            assert calles == 1
            assert datasets == 0
        with pytest.raises(DataResourceRejected) as discovered:
            catalog.resources.list_schemas(created.id, limit=50, offset=0)
        assert discovered.value.code == "discovery_forbidden"
        stored = catalog.sources.get(created.id)
        assert stored.is_active is False
        with pytest.raises(DataSourceRejected) as enabled_again:
            catalog.sources.set_active(created.id, is_active=True)
        assert enabled_again.value.code == "catalog_role_forbidden"
        assert catalog.sources.get(created.id).is_active is False
    finally:
        if catalog is not None:
            catalog.session.close()
        if same_engine is not None:
            same_engine.dispose()
        with admin_engine.connect() as connection:
            _drop_database(connection, SAME_DATABASE)
            _drop_database(connection, OTHER_DATABASE)
            for role in (SWITCHER, GLOBAL_ROLE, READER, CATALOG_ROLE, OTHER_READER):
                connection.execute(text(f"DROP ROLE IF EXISTS {role}"))
        admin_engine.dispose()
        for env_name, value in previous.items():
            if value is None:
                os.environ.pop(env_name, None)
            else:
                os.environ[env_name] = value


class _Catalog:
    def __init__(
        self,
        session: Session,
        sources: DataSourceService,
        resources: DataResourceService,
    ) -> None:
        self.session = session
        self.sources = sources
        self.resources = resources


def _services(engine: object) -> _Catalog:
    session = Session(engine)  # type: ignore[arg-type]
    catalog = InternalCatalog(
        host="127.0.0.1",
        port=5432,
        database_name=SAME_DATABASE,
        role_name=CATALOG_ROLE,
    )
    policy = DestinationPolicy.from_entries(("127.0.0.1:5432",))
    secrets = EnvSecretResolver()
    connectivity = PostgresConnectivity(timeout_seconds=5, sslmode="disable")
    sources = DataSourceService(
        DataSourceRepository(session),
        policy,
        secrets,
        connectivity,
        catalog,
    )
    resources = DataResourceService(
        DataResourceRepository(session),
        policy,
        secrets,
        PostgresIntrospector(timeout_seconds=5, sslmode="disable"),
        catalog,
    )
    return _Catalog(session, sources, resources)


def _prepare_same_database(connection: object, passwords: dict[str, str]) -> None:
    connection.execute(text("CREATE EXTENSION IF NOT EXISTS postgis"))  # type: ignore[attr-defined]
    for schema in SCHEMAS:
        connection.execute(text(f"CREATE SCHEMA {schema}"))  # type: ignore[attr-defined]
    connection.execute(  # type: ignore[attr-defined]
        text(
            """
            CREATE TABLE transporte.calles (
                id integer PRIMARY KEY,
                nombre text NOT NULL,
                geom geometry(Point, 4326)
            )
            """
        )
    )
    connection.execute(  # type: ignore[attr-defined]
        text(
            """
            INSERT INTO transporte.calles (id, nombre, geom)
            VALUES (1, 'sentinel', ST_SetSRID(ST_MakePoint(1, 2), 4326))
            """
        )
    )
    for schema, table in (
        ("cultura", "sitios"),
        ("catastro", "parcelas"),
        ("educacion", "escuelas"),
    ):
        connection.execute(  # type: ignore[attr-defined]
            text(f"CREATE TABLE {schema}.{table} (id integer PRIMARY KEY, nombre text)")
        )
    _role(connection, READER, passwords[READER], "NOINHERIT")
    _role(connection, CATALOG_ROLE, passwords[CATALOG_ROLE], "INHERIT")
    _role(connection, SWITCHER, passwords[SWITCHER], "NOINHERIT")
    _role(connection, GLOBAL_ROLE, passwords[GLOBAL_ROLE], "NOINHERIT")
    grants = (
        f"GRANT CONNECT ON DATABASE {SAME_DATABASE} TO {READER}",
        f"GRANT USAGE ON SCHEMA {', '.join(SCHEMAS)} TO {READER}",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA transporte TO {READER}",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA cultura TO {READER}",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA catastro TO {READER}",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA educacion TO {READER}",
        f"GRANT CONNECT ON DATABASE {SAME_DATABASE} TO {CATALOG_ROLE}",
        f"GRANT USAGE ON SCHEMA ide_catalog TO {CATALOG_ROLE}",
        (
            f"GRANT SELECT, INSERT, UPDATE, DELETE "
            f"ON ALL TABLES IN SCHEMA ide_catalog TO {CATALOG_ROLE}"
        ),
        f"GRANT {CATALOG_ROLE} TO {SWITCHER}",
        f"GRANT pg_read_all_data TO {GLOBAL_ROLE}",
        f"GRANT CONNECT ON DATABASE {SAME_DATABASE} TO {GLOBAL_ROLE}",
    )
    for statement in grants:
        connection.execute(text(statement))  # type: ignore[attr-defined]


def _prepare_other_database(connection: object, password: str) -> None:
    connection.execute(text("CREATE SCHEMA transporte"))  # type: ignore[attr-defined]
    connection.execute(  # type: ignore[attr-defined]
        text("CREATE TABLE transporte.roads (id integer PRIMARY KEY, name text)")
    )
    _role(connection, OTHER_READER, password, "NOINHERIT")
    connection.execute(  # type: ignore[attr-defined]
        text(f"GRANT CONNECT ON DATABASE {OTHER_DATABASE} TO {OTHER_READER}")
    )
    connection.execute(text(f"GRANT USAGE ON SCHEMA transporte TO {OTHER_READER}"))  # type: ignore[attr-defined]
    connection.execute(  # type: ignore[attr-defined]
        text(f"GRANT SELECT ON transporte.roads TO {OTHER_READER}")
    )


def _role(connection: object, name: str, password: str, inheritance: str) -> None:
    connection.execute(  # type: ignore[attr-defined]
        text(
            f"""
            CREATE ROLE {name}
            LOGIN PASSWORD '{password}'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS {inheritance}
            """
        )
    )


def _assert_rejected(
    service: DataSourceService,
    name: str,
    username: str | None,
    env_name: str,
    database_name: str = SAME_DATABASE,
) -> None:
    with pytest.raises(DataSourceRejected) as caught:
        service.create(
            DataSourceCreate(
                name=name,
                host="127.0.0.1",
                port=5432,
                database_name=database_name,
                username=username or "",
                credential_reference=f"env:{env_name}",
            )
        )
    assert caught.value.code == "catalog_role_forbidden"


def _assert_reader_cannot_touch_catalog(password: str) -> None:
    with psycopg.connect(
        host="127.0.0.1",
        hostaddr="127.0.0.1",
        port=5432,
        dbname=SAME_DATABASE,
        user=READER,
        password=password,
        sslmode="disable",
        connect_timeout=5,
    ) as connection:
        visible = connection.execute("SELECT nombre FROM transporte.calles").fetchone()
        connection.commit()
        assert visible is not None
        assert visible[0] == "sentinel"
        for statement in (
            "SELECT id FROM ide_catalog.data_source",
            "INSERT INTO transporte.calles (id, nombre) VALUES (2, 'changed')",
            "UPDATE transporte.calles SET nombre = 'changed'",
            "DELETE FROM transporte.calles",
        ):
            with pytest.raises(psycopg.Error) as caught, connection.transaction():
                connection.execute(statement)
            assert caught.value.sqlstate == "42501"


def _drop_database(connection: object, database: str) -> None:
    connection.execute(  # type: ignore[attr-defined]
        text(
            """
            SELECT pg_terminate_backend(pid)
            FROM pg_stat_activity
            WHERE datname = :database
              AND pid <> pg_backend_pid()
            """
        ),
        {"database": database},
    )
    connection.execute(text(f"DROP DATABASE IF EXISTS {database}"))  # type: ignore[attr-defined]


def _password() -> str:
    return "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
