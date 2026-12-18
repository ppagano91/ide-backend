"""Real PostgreSQL/PostGIS discovery. This module does not simulate catalog rows.

Set IDE_RESOURCE_DISCOVERY_TEST=1. The test creates and drops the database
``ide_discovery_test`` and the role ``ide_geo_reader``. It does not modify the
application database ``ide``.
"""

import os
import secrets
import string
import tempfile
from pathlib import Path

import psycopg
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from ide.modules.data_resources.introspection import PostgresIntrospector, PrivilegeRejected
from ide.modules.data_resources.records import PostgresRecordReader
from ide.modules.data_resources.repository import DataResourceRepository
from ide.modules.data_resources.schemas import ColumnConfigUpdate, DataResourceCreate, RecordFilter
from ide.modules.data_resources.service import DataResourceRejected, DataResourceService
from ide.modules.data_sources.destinations import DestinationPolicy
from ide.modules.data_sources.secrets import LocalEncryptedStore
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


def test_discovery_reads_postgis_catalogs_without_changing_rows() -> None:
    source = make_url(_local_database_url())
    if source.host not in {"localhost", "127.0.0.1"}:
        pytest.skip("The configured database server is not local.")
    if source.database == TEST_DATABASE:
        pytest.fail("The disposable database must not be the application database.")

    password = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(32))
    secret_dir = tempfile.TemporaryDirectory()
    secret_store = LocalEncryptedStore(Path(secret_dir.name), bytes(range(32)))
    reference = secret_store.put(password)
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
                        "reference": reference,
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

        service, repository = _service(target_engine, source, secret_store)
        schemas, schema_total = service.list_schemas(source_id, limit=50, offset=0)
        assert schemas == ["gis"]
        assert schema_total == 1
        relations, relation_total = service.list_discovered(
            source_id, schema_name=None, limit=50, offset=0
        )
        found = {(row.schema_name, row.object_name, row.object_type) for row in relations}
        assert relation_total == 12
        assert found == {
            ("gis", "parcels", "TABLE"),
            ("gis", "owners", "TABLE"),
            ("gis", "parcel_names", "VIEW"),
            ("gis", "parcel_summary", "MATERIALIZED_VIEW"),
            ("gis", "notes", "TABLE"),
            ("gis", "codes", "TABLE"),
            ("gis", "code_pairs", "TABLE"),
            ("gis", "optional_codes", "TABLE"),
            ("gis", "partial_codes", "TABLE"),
            ("gis", "folded_names", "TABLE"),
            ("gis", "duplicate_labels", "TABLE"),
            ("gis", "distinct_codes", "TABLE"),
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
        assert columns["label"].default_value is not None
        assert "parcel" in columns["label"].default_value
        assert columns["title"].generated is True
        assert columns["title"].default_value is None
        assert columns["code"].identity == "always"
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

        with target_engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO spatial_ref_sys (srid, auth_name, auth_srid, proj4text, srtext)
                    SELECT 97433, auth_name, 97433, proj4text, srtext
                    FROM spatial_ref_sys
                    WHERE srid = 4326
                    """
                )
            )
            connection.execute(
                text(
                    """
                    CREATE TABLE gis.local_markers (
                        id_arbol integer NOT NULL,
                        geom geometry(Point, 97433)
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO gis.local_markers (id_arbol, geom)
                    VALUES
                        (1, ST_SetSRID(ST_MakePoint(1, 2), 97433)),
                        (2, ST_SetSRID(ST_MakePoint(3, 4), 97433))
                    """
                )
            )
            connection.execute(text("DELETE FROM spatial_ref_sys WHERE srid = 97433"))
            connection.execute(text(f"GRANT SELECT ON gis.local_markers TO {READER_ROLE}"))
        markers = service.register(
            DataResourceCreate(source_id=source_id, schema_name="gis", object_name="local_markers")
        )
        service.set_resource_active(markers.id, is_active=True)
        missing_srid = service.list_records(
            markers.id,
            limit=1,
            offset=0,
            sort_by="id_arbol",
            sort_order="asc",
            filters=(),
        )
        assert missing_srid.total == 2
        assert missing_srid.pagination_stable is False
        first_marker = dict(missing_srid.items[0].values)
        assert first_marker["id_arbol"] == 1
        assert first_marker["geom"]["srid"] == 97433
        assert first_marker["geom"]["geojson"]["coordinates"] == [1, 2]
        second_marker = service.list_records(
            markers.id,
            limit=1,
            offset=1,
            sort_by="id_arbol",
            sort_order="asc",
            filters=(),
        )
        assert dict(second_marker.items[0].values)["id_arbol"] == 2
        service.set_display_srid(markers.id, 4326)
        kept = service.list_records(
            markers.id,
            limit=20,
            offset=0,
            sort_by="id_arbol",
            sort_order="asc",
            filters=(),
        )
        kept_geom = dict(kept.items[0].values)["geom"]
        assert kept_geom["srid"] == 97433
        assert kept_geom["geojson"]["coordinates"] == [1, 2]
        with target_engine.begin() as connection:
            connection.execute(
                text(
                    """
                    INSERT INTO spatial_ref_sys (srid, auth_name, auth_srid, proj4text, srtext)
                    SELECT 97433, auth_name, 97433, proj4text, srtext
                    FROM spatial_ref_sys
                    WHERE srid = 4326
                    """
                )
            )
        transformed_marker = service.list_records(
            markers.id,
            limit=1,
            offset=0,
            sort_by="id_arbol",
            sort_order="asc",
            filters=(),
        )
        assert dict(transformed_marker.items[0].values)["geom"]["srid"] == 4326

        registered = service.register(
            DataResourceCreate(source_id=source_id, schema_name="gis", object_name="parcels")
        )
        assert registered.is_active is False
        assert registered.validation_status == "VALID"
        assert registered.object_type == "TABLE"
        assert registered.display_srid is None
        listing = service.list_columns(registered.id)
        presented = {column.fact.name: column for column in listing.columns}
        assert presented["country_code"].in_primary_key is True
        assert presented["local_id"].in_primary_key is True
        assert presented["name"].configured is False
        assert presented["name"].is_visible is True
        assert presented["geom"].geometry is not None
        assert presented["geom"].geometry.srid == 4326
        assert listing.resource.display_srid is None
        configured = service.configure_column(
            registered.id,
            "geom",
            ColumnConfigUpdate(
                display_names={"es": "Geometría"},
                display_order=1,
                is_visible=True,
                is_editable=False,
                is_required=None,
                is_primary_geometry=True,
            ),
        )
        assert configured.is_primary_geometry is True
        assert configured.display_names == {"es": "Geometría"}
        with pytest.raises(DataResourceRejected) as not_spatial:
            service.configure_column(
                registered.id,
                "name",
                ColumnConfigUpdate(
                    display_names=None,
                    display_order=None,
                    is_visible=True,
                    is_editable=False,
                    is_required=None,
                    is_primary_geometry=True,
                ),
            )
        assert not_spatial.value.code == "geometry_not_spatial"
        with target_engine.begin() as connection:
            connection.execute(
                text(
                    """
                    UPDATE gis.parcels
                    SET proj = ST_Transform(ST_SetSRID(ST_MakePoint(1, 2), 4326), 3857),
                        loose = ST_GeomFromText('POINT(9 9)')
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO gis.parcels (country_code, local_id, name)
                    VALUES ('AR', 2, 'beta')
                    """
                )
            )
        service.set_resource_active(registered.id, is_active=True)
        page = service.list_records(
            registered.id,
            limit=1,
            offset=0,
            sort_by="name",
            sort_order="asc",
            filters=(),
        )
        assert page.total == 2
        assert page.pagination_stable is True
        assert page.limit == 1
        assert page.columns[0].name == "geom"
        assert page.columns[0].is_primary_geometry is True
        first = dict(page.items[0].values)
        assert first["name"] == "beta"
        assert first["geom"] is None
        second = service.list_records(
            registered.id,
            limit=1,
            offset=1,
            sort_by="name",
            sort_order="asc",
            filters=(),
        )
        sentinel = dict(second.items[0].values)
        assert sentinel["name"] == "sentinel"
        assert sentinel["geom"]["srid"] == 4326
        assert sentinel["geom"]["geojson"]["type"] == "Point"
        assert sentinel["proj"]["srid"] == 3857
        assert sentinel["proj"]["geojson"]["coordinates"][0] != 1
        assert sentinel["loose"]["srid"] is None
        descending = service.list_records(
            registered.id,
            limit=1,
            offset=0,
            sort_by="name",
            sort_order="desc",
            filters=(),
        )
        assert dict(descending.items[0].values)["name"] == "sentinel"
        matched = service.list_records(
            registered.id,
            limit=20,
            offset=0,
            sort_by=None,
            sort_order="asc",
            filters=(RecordFilter(column="name", operator="contains", value="sent"),),
        )
        assert matched.total == 1
        injected = service.list_records(
            registered.id,
            limit=20,
            offset=0,
            sort_by=None,
            sort_order="asc",
            filters=(
                RecordFilter(
                    column="name",
                    operator="eq",
                    value="'; DROP TABLE gis.parcels; --",
                ),
            ),
        )
        assert injected.total == 0
        with pytest.raises(DataResourceRejected) as bad_filter:
            service.list_records(
                registered.id,
                limit=20,
                offset=0,
                sort_by=None,
                sort_order="asc",
                filters=(RecordFilter(column="local_id", operator="contains", value="1"),),
            )
        assert bad_filter.value.code == "filter_not_allowed"
        with target_engine.begin() as connection:
            connection.execute(text("DELETE FROM gis.parcels WHERE local_id = 2"))
        notes = service.register(
            DataResourceCreate(source_id=source_id, schema_name="gis", object_name="notes")
        )
        service.set_resource_active(notes.id, is_active=True)
        with pytest.raises(DataResourceRejected) as unstable:
            service.list_records(
                notes.id,
                limit=20,
                offset=0,
                sort_by=None,
                sort_order="asc",
                filters=(),
            )
        assert unstable.value.code == "unstable_order"
        owners = service.register(
            DataResourceCreate(source_id=source_id, schema_name="gis", object_name="owners")
        )
        service.set_resource_active(owners.id, is_active=True)
        empty_owners = service.list_records(
            owners.id,
            limit=20,
            offset=0,
            sort_by=None,
            sort_order="asc",
            filters=(),
        )
        assert empty_owners.total == 0
        assert empty_owners.pagination_stable is True
        codes = service.describe(source_id, "gis", "codes")
        assert codes.primary_key is None
        assert codes.unique_keys[0].columns == ("code",)
        pairs = service.describe(source_id, "gis", "code_pairs")
        assert pairs.unique_keys[0].columns == ("country_code", "local_id")
        assert service.describe(source_id, "gis", "optional_codes").unique_keys == ()
        assert service.describe(source_id, "gis", "partial_codes").unique_keys == ()
        assert service.describe(source_id, "gis", "folded_names").unique_keys == ()
        assert service.describe(source_id, "gis", "duplicate_labels").unique_keys == ()
        distinct = service.describe(source_id, "gis", "distinct_codes")
        assert distinct.unique_keys[0].columns == ("code",)
        assert distinct.unique_keys[0].nulls_not_distinct is True

        def open_resource(name: str) -> int:
            resource = service.register(
                DataResourceCreate(source_id=source_id, schema_name="gis", object_name=name)
            )
            service.set_resource_active(resource.id, is_active=True)
            return resource.id

        def read(resource_id: int, sort_by: str | None, filters: tuple[RecordFilter, ...] = ()):
            return service.list_records(
                resource_id,
                limit=20,
                offset=0,
                sort_by=sort_by,
                sort_order="asc",
                filters=filters,
            )

        codes_id = open_resource("codes")
        coded = read(codes_id, None)
        assert coded.pagination_stable is True
        assert [dict(item.values)["code"] for item in coded.items] == ["A", "B"]
        filtered_codes = read(
            codes_id,
            None,
            (RecordFilter(column="label", operator="contains", value="alp"),),
        )
        assert filtered_codes.pagination_stable is True
        assert filtered_codes.total == 1
        paired = read(open_resource("code_pairs"), None)
        assert paired.pagination_stable is True
        assert dict(paired.items[0].values)["country_code"] == "AR"
        optional_id = open_resource("optional_codes")
        with pytest.raises(DataResourceRejected) as optional_order:
            read(optional_id, None)
        assert optional_order.value.code == "unstable_order"
        optional = read(optional_id, "label")
        assert optional.pagination_stable is False
        distinct_page = read(open_resource("distinct_codes"), None)
        assert distinct_page.pagination_stable is True
        duplicates = read(open_resource("duplicate_labels"), "label")
        assert duplicates.pagination_stable is False
        assert duplicates.total == 2
        assert {dict(item.values)["marker"] for item in duplicates.items} == {1, 2}
        named = read(notes.id, "body")
        assert named.pagination_stable is False
        with pytest.raises(DataResourceRejected) as missing_column:
            read(registered.id, "absent")
        assert missing_column.value.code == "column_not_found"
        with pytest.raises(DataResourceRejected) as geometry_sort:
            read(registered.id, "geom")
        assert geometry_sort.value.code == "sort_not_allowed"
        service.set_resource_active(registered.id, is_active=False)
        with pytest.raises(DataResourceRejected) as inactive_resource:
            service.list_records(
                registered.id,
                limit=20,
                offset=0,
                sort_by=None,
                sort_order="asc",
                filters=(),
            )
        assert inactive_resource.value.code == "resource_inactive"
        service.set_resource_active(registered.id, is_active=True)
        displayed = service.set_display_srid(registered.id, 4326)
        assert displayed.display_srid == 4326
        with pytest.raises(DataResourceRejected) as unknown_srid:
            service.set_display_srid(registered.id, 999999)
        assert unknown_srid.value.code == "srid_not_found"
        stored_resource = repository.get(registered.id)
        assert stored_resource is not None
        assert stored_resource.display_srid == 4326
        transformed = service.list_records(
            registered.id,
            limit=20,
            offset=0,
            sort_by=None,
            sort_order="asc",
            filters=(),
        )
        projected = dict(transformed.items[0].values)["proj"]
        assert projected["srid"] == 4326
        assert projected["geojson"]["type"] == "Point"
        view = service.register(
            DataResourceCreate(
                source_id=source_id,
                schema_name="gis",
                object_name="parcel_names",
            )
        )
        with pytest.raises(DataResourceRejected) as view_edit:
            service.configure_column(
                view.id,
                "name",
                ColumnConfigUpdate(
                    display_names=None,
                    display_order=None,
                    is_visible=True,
                    is_editable=True,
                    is_required=None,
                    is_primary_geometry=False,
                ),
            )
        assert view_edit.value.code == "column_not_editable"
        service.set_resource_active(view.id, is_active=True)
        with pytest.raises(DataResourceRejected) as view_order:
            read(view.id, None)
        assert view_order.value.code == "unstable_order"
        view_page = read(view.id, "name")
        assert view_page.pagination_stable is False
        assert dict(view_page.items[0].values)["name"] == "sentinel"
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
        secret_dir.cleanup()


def _service(
    engine: object,
    internal_url: object,
    secret_store: LocalEncryptedStore,
) -> tuple[DataResourceService, DataResourceRepository]:
    session = Session(engine)  # type: ignore[arg-type]
    repository = DataResourceRepository(session)
    rendered = internal_url.set(database="ide").render_as_string(hide_password=False)  # type: ignore[attr-defined]
    service = DataResourceService(
        repository,
        DestinationPolicy.from_entries(("127.0.0.1:5432", "127.0.0.1:1")),
        secret_store,
        PostgresIntrospector(timeout_seconds=5, sslmode="disable"),
        InternalCatalog.from_url(rendered),
        PostgresRecordReader(timeout_seconds=5, sslmode="disable"),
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
            proj geometry(Point, 3857),
            label text DEFAULT 'parcel',
            code integer GENERATED ALWAYS AS IDENTITY,
            title text GENERATED ALWAYS AS (country_code || local_id::text) STORED,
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
        "CREATE TABLE gis.notes (body text)",
        "CREATE TABLE gis.codes (code text NOT NULL, label text, UNIQUE (code))",
        "INSERT INTO gis.codes (code, label) VALUES ('A', 'alpha'), ('B', 'beta')",
        """
        CREATE TABLE gis.code_pairs (
            country_code text NOT NULL,
            local_id integer NOT NULL,
            UNIQUE (country_code, local_id)
        )
        """,
        "INSERT INTO gis.code_pairs (country_code, local_id) VALUES ('AR', 1)",
        "CREATE TABLE gis.optional_codes (code text UNIQUE, label text)",
        "INSERT INTO gis.optional_codes (code, label) VALUES (NULL, 'one'), (NULL, 'two')",
        "CREATE TABLE gis.partial_codes (label text, active boolean NOT NULL)",
        """
        CREATE UNIQUE INDEX partial_codes_active_label
        ON gis.partial_codes (label) WHERE active
        """,
        """
        INSERT INTO gis.partial_codes (label, active)
        VALUES ('same', true), ('same', false), ('same', false)
        """,
        "CREATE TABLE gis.folded_names (name text NOT NULL)",
        "CREATE UNIQUE INDEX folded_names_lower ON gis.folded_names ((lower(name)))",
        "INSERT INTO gis.folded_names (name) VALUES ('Alpha')",
        "CREATE TABLE gis.duplicate_labels (label text, marker integer NOT NULL)",
        "INSERT INTO gis.duplicate_labels (label, marker) VALUES ('same', 1), ('same', 2)",
        """
        CREATE TABLE gis.distinct_codes (
            code text,
            marker integer NOT NULL,
            UNIQUE NULLS NOT DISTINCT (code)
        )
        """,
        "INSERT INTO gis.distinct_codes (code, marker) VALUES (NULL, 1)",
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
        f"GRANT USAGE ON SCHEMA public TO {READER_ROLE}",
        f"GRANT SELECT ON public.spatial_ref_sys TO {READER_ROLE}",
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
