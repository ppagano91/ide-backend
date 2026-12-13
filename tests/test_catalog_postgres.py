"""PostgreSQL integrity checks for the internal catalog.

The default test run skips this module. Set IDE_CATALOG_TEST_USE_APP_DATABASE=1
to run it against the application's configured database. The tests then require
a local database named ``ide``, revision ``0004_auth_sessions``, the catalog
tables in ``ide_catalog``, and no unrelated tables there.
Every write is rolled back.
"""

import os
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError, ProgrammingError

pytestmark = pytest.mark.skipif(
    os.environ.get("IDE_CATALOG_TEST_USE_APP_DATABASE") != "1",
    reason="Set IDE_CATALOG_TEST_USE_APP_DATABASE=1 to check the local IDE database.",
)

ROOT = Path(__file__).resolve().parents[1]
CATALOG_TABLES = {
    "data_source",
    "data_resource",
    "data_resource_column",
    "dataset",
    "dataset_metadata",
    "dataset_publication",
    "geonetwork_instance",
    "geoserver_instance",
    "data_source_schema",
    "auth_transaction",
    "auth_session",
}


@pytest.fixture
def connection() -> Iterator[Connection]:
    database_url = _local_database_url()
    parts = urlsplit(database_url)
    if parts.hostname not in {"localhost", "127.0.0.1"}:
        pytest.skip("The configured database is not a local IDE database.")
    if parts.path.rsplit("/", 1)[-1] != "ide":
        pytest.skip("Refusing to test a database whose name is not ide.")

    engine = create_engine(database_url, pool_pre_ping=True)
    with engine.connect() as probe:
        tables = set(
            probe.execute(
                text("select tablename from pg_tables where schemaname = 'ide_catalog'")
            ).scalars()
        )
        public_catalog = set(
            probe.execute(
                text(
                    """
                    select tablename
                    from pg_tables
                    where schemaname = 'public'
                      and tablename in (
                        'data_source',
                        'data_resource',
                        'data_resource_column',
                        'dataset',
                        'dataset_metadata',
                        'dataset_publication',
                        'geonetwork_instance',
                        'geoserver_instance',
                        'alembic_version'
                      )
                    """
                )
            ).scalars()
        )
        try:
            revision = (
                probe.execute(text("select version_num from ide_catalog.alembic_version"))
                .scalars()
                .all()
            )
        except ProgrammingError:
            revision = []
    unexpected = tables - CATALOG_TABLES - {"alembic_version"}
    if unexpected or not CATALOG_TABLES.issubset(tables) or public_catalog:
        engine.dispose()
        pytest.skip("The local database does not contain only the catalog schema.")
    if revision != ["0004_auth_sessions"]:
        engine.dispose()
        pytest.skip("The local database is not at revision 0004_auth_sessions.")

    with engine.connect() as db_connection:
        transaction = db_connection.begin()
        try:
            yield db_connection
        finally:
            transaction.rollback()
    engine.dispose()


def test_source_defaults_and_unique_name(connection: Connection) -> None:
    created = connection.execute(
        text(
            """
            INSERT INTO ide_catalog.data_source (name, host, database_name, username)
            VALUES ('source-a', '127.0.0.1', 'geo', 'reader')
            RETURNING port, is_active, credential_reference
            """
        )
    ).one()
    assert created.port == 5432
    assert created.is_active is False
    assert created.credential_reference is None
    with pytest.raises(IntegrityError):
        connection.execute(
            text(
                """
                INSERT INTO ide_catalog.data_source (name, host, database_name, username)
                VALUES ('source-a', '10.0.0.8', 'other', 'writer')
                """
            )
        )


def test_resource_identity_is_unique_per_source(connection: Connection) -> None:
    source_id = _source(connection, "source-resource")
    _resource(connection, source_id, "public", "roads")
    with pytest.raises(IntegrityError):
        _resource(connection, source_id, "public", "roads")


def test_one_dataset_per_resource_and_initial_state(connection: Connection) -> None:
    source_id = _source(connection, "source-dataset")
    resource_id = _resource(connection, source_id, "public", "roads")
    created = connection.execute(
        text(
            """
            INSERT INTO ide_catalog.dataset (resource_id, code, name)
            VALUES (:resource_id, 'roads', 'Roads')
            RETURNING status, visibility
            """
        ),
        {"resource_id": resource_id},
    ).one()
    assert created.status == "INACTIVE"
    assert created.visibility == "PRIVATE"
    with pytest.raises(IntegrityError):
        connection.execute(
            text(
                """
                INSERT INTO ide_catalog.dataset (resource_id, code, name)
                VALUES (:resource_id, 'roads-copy', 'Roads copy')
                """
            ),
            {"resource_id": resource_id},
        )


def test_dataset_status_and_visibility_are_checked(connection: Connection) -> None:
    source_id = _source(connection, "source-status")
    resource_id = _resource(connection, source_id, "public", "roads")
    with pytest.raises(IntegrityError):
        connection.execute(
            text(
                """
                INSERT INTO ide_catalog.dataset (resource_id, code, name, status, visibility)
                VALUES (:resource_id, 'roads', 'Roads', 'RESTRICTED', 'PRIVATE')
                """
            ),
            {"resource_id": resource_id},
        )


def test_one_primary_geometry_and_column_defaults(connection: Connection) -> None:
    source_id = _source(connection, "source-column")
    resource_id = _resource(connection, source_id, "public", "roads")
    created = connection.execute(
        text(
            """
            INSERT INTO ide_catalog.data_resource_column (resource_id, column_name)
            VALUES (:resource_id, 'name')
            RETURNING is_visible, is_editable, is_required, is_primary_geometry
            """
        ),
        {"resource_id": resource_id},
    ).one()
    assert created.is_visible is True
    assert created.is_editable is False
    assert created.is_required is None
    assert created.is_primary_geometry is False
    connection.execute(
        text(
            """
            INSERT INTO ide_catalog.data_resource_column (
                resource_id, column_name, is_primary_geometry
            )
            VALUES (:resource_id, 'geom', true)
            """
        ),
        {"resource_id": resource_id},
    )
    with pytest.raises(IntegrityError):
        connection.execute(
            text(
                """
                INSERT INTO ide_catalog.data_resource_column
                    (resource_id, column_name, is_primary_geometry)
                VALUES (:resource_id, 'geom_2', true)
                """
            ),
            {"resource_id": resource_id},
        )


def test_display_names_must_be_a_json_object(connection: Connection) -> None:
    source_id = _source(connection, "source-names")
    resource_id = _resource(connection, source_id, "public", "roads")
    connection.execute(
        text(
            """
            INSERT INTO ide_catalog.data_resource_column (resource_id, column_name, display_names)
            VALUES (:resource_id, 'name', '{"es": "Nombre"}'::jsonb)
            """
        ),
        {"resource_id": resource_id},
    )
    with pytest.raises(IntegrityError):
        connection.execute(
            text(
                """
                INSERT INTO ide_catalog.data_resource_column (
                    resource_id, column_name, display_names
                )
                VALUES (:resource_id, 'other', '["Nombre"]'::jsonb)
                """
            ),
            {"resource_id": resource_id},
        )


def test_publication_layer_belongs_to_one_dataset(connection: Connection) -> None:
    source_id = _source(connection, "source-layer")
    first_resource = _resource(connection, source_id, "public", "roads")
    second_resource = _resource(connection, source_id, "public", "blocks")
    first_dataset = _dataset(connection, first_resource, "roads")
    second_dataset = _dataset(connection, second_resource, "blocks")
    geoserver_id = _geoserver(connection, "geo-a")
    connection.execute(
        text(
            """
            INSERT INTO ide_catalog.dataset_publication
                (dataset_id, geoserver_id, workspace_name, layer_name)
            VALUES (:dataset_id, :geoserver_id, 'cadastre', 'roads')
            """
        ),
        {"dataset_id": first_dataset, "geoserver_id": geoserver_id},
    )
    connection.execute(
        text(
            """
            INSERT INTO ide_catalog.dataset_publication
                (dataset_id, geoserver_id, workspace_name, layer_name)
            VALUES (:dataset_id, :geoserver_id, 'cadastre', 'blocks')
            """
        ),
        {"dataset_id": first_dataset, "geoserver_id": geoserver_id},
    )
    with pytest.raises(IntegrityError):
        connection.execute(
            text(
                """
                INSERT INTO ide_catalog.dataset_publication
                    (dataset_id, geoserver_id, workspace_name, layer_name)
                VALUES (:dataset_id, :geoserver_id, 'cadastre', 'roads')
                """
            ),
            {"dataset_id": second_dataset, "geoserver_id": geoserver_id},
        )


def test_one_primary_metadata_record_and_text_uuid(connection: Connection) -> None:
    source_id = _source(connection, "source-meta")
    resource_id = _resource(connection, source_id, "public", "roads")
    dataset_id = _dataset(connection, resource_id, "roads")
    geonetwork_id = _geonetwork(connection, "gn-a")
    connection.execute(
        text(
            """
            INSERT INTO ide_catalog.dataset_metadata (
                dataset_id, geonetwork_id, record_uuid, is_primary
            )
            VALUES (:dataset_id, :geonetwork_id, 'not-a-postgres-uuid', false)
            """
        ),
        {"dataset_id": dataset_id, "geonetwork_id": geonetwork_id},
    )
    connection.execute(
        text(
            """
            INSERT INTO ide_catalog.dataset_metadata (
                dataset_id, geonetwork_id, record_uuid, is_primary
            )
            VALUES (:dataset_id, :geonetwork_id, 'second-record', true)
            """
        ),
        {"dataset_id": dataset_id, "geonetwork_id": geonetwork_id},
    )
    with pytest.raises(IntegrityError):
        connection.execute(
            text(
                """
                INSERT INTO ide_catalog.dataset_metadata
                    (dataset_id, geonetwork_id, record_uuid, is_primary)
                VALUES (:dataset_id, :geonetwork_id, 'third-record', true)
                """
            ),
            {"dataset_id": dataset_id, "geonetwork_id": geonetwork_id},
        )


def test_referenced_source_cannot_be_deleted(connection: Connection) -> None:
    source_id = _source(connection, "source-delete")
    _resource(connection, source_id, "public", "roads")
    with pytest.raises(IntegrityError):
        connection.execute(
            text("DELETE FROM ide_catalog.data_source WHERE id = :source_id"),
            {"source_id": source_id},
        )


def test_referenced_dataset_cannot_be_deleted(connection: Connection) -> None:
    source_id = _source(connection, "source-delete-dataset")
    resource_id = _resource(connection, source_id, "public", "roads")
    dataset_id = _dataset(connection, resource_id, "roads")
    geoserver_id = _geoserver(connection, "geo-delete")
    connection.execute(
        text(
            """
            INSERT INTO ide_catalog.dataset_publication
                (dataset_id, geoserver_id, workspace_name, layer_name)
            VALUES (:dataset_id, :geoserver_id, 'cadastre', 'roads')
            """
        ),
        {"dataset_id": dataset_id, "geoserver_id": geoserver_id},
    )
    with pytest.raises(IntegrityError):
        connection.execute(
            text("DELETE FROM ide_catalog.dataset WHERE id = :dataset_id"),
            {"dataset_id": dataset_id},
        )


def _local_database_url() -> str:
    values: dict[str, str] = {}
    for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    if values.get("IDE_ENVIRONMENT") != "local":
        pytest.skip("IDE_ENVIRONMENT in .env is not local.")
    url = values.get("IDE_DATABASE_URL", "")
    if not url.startswith("postgresql+psycopg://"):
        pytest.skip("IDE_DATABASE_URL is not a PostgreSQL connection.")
    return url


def _source(connection: Connection, name: str) -> int:
    return connection.execute(
        text(
            """
            INSERT INTO ide_catalog.data_source (name, host, database_name, username)
            VALUES (:name, '127.0.0.1', 'geo', 'reader')
            RETURNING id
            """
        ),
        {"name": name},
    ).scalar_one()


def _resource(connection: Connection, source_id: int, schema_name: str, object_name: str) -> int:
    return connection.execute(
        text(
            """
            INSERT INTO ide_catalog.data_resource (source_id, schema_name, object_name, object_type)
            VALUES (:source_id, :schema_name, :object_name, 'TABLE')
            RETURNING id
            """
        ),
        {
            "source_id": source_id,
            "schema_name": schema_name,
            "object_name": object_name,
        },
    ).scalar_one()


def _dataset(connection: Connection, resource_id: int, code: str) -> int:
    return connection.execute(
        text(
            """
            INSERT INTO ide_catalog.dataset (resource_id, code, name)
            VALUES (:resource_id, :code, :code)
            RETURNING id
            """
        ),
        {"resource_id": resource_id, "code": code},
    ).scalar_one()


def _geoserver(connection: Connection, name: str) -> int:
    return connection.execute(
        text(
            """
            INSERT INTO ide_catalog.geoserver_instance (name, base_url)
            VALUES (:name, :base_url)
            RETURNING id
            """
        ),
        {"name": name, "base_url": f"http://{name}.example/geoserver"},
    ).scalar_one()


def _geonetwork(connection: Connection, name: str) -> int:
    return connection.execute(
        text(
            """
            INSERT INTO ide_catalog.geonetwork_instance (name, base_url)
            VALUES (:name, :base_url)
            RETURNING id
            """
        ),
        {"name": name, "base_url": f"http://{name}.example/geonetwork"},
    ).scalar_one()
