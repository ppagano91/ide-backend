"""Catalog model registration. These tests do not open PostgreSQL."""

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import BigInteger, CheckConstraint, UniqueConstraint
from sqlalchemy.orm import configure_mappers
from sqlalchemy.sql.schema import ForeignKeyConstraint

import ide.modules.registry  # noqa: F401
from ide.core.database import CATALOG_SCHEMA, Base
from ide.modules.registry import (
    DataResource,
    DataResourceColumn,
    Dataset,
    DatasetMetadata,
    DataSource,
)

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_TABLES = {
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
    "app_user",
    "access_profile",
    "permission",
    "user_profile",
    "profile_permission",
}


def test_registry_contains_only_the_catalog_tables() -> None:
    configure_mappers()
    assert set(Base.metadata.tables) == {_qualified(name) for name in EXPECTED_TABLES}
    assert {table.schema for table in Base.metadata.tables.values()} == {CATALOG_SCHEMA}


def test_primary_keys_are_bigint_identities() -> None:
    for table in Base.metadata.tables.values():
        if "id" not in table.c:
            assert table.primary_key.columns
            continue
        assert table.c.id.primary_key
        assert isinstance(table.c.id.type, BigInteger)
        assert table.c.id.identity is not None


def test_foreign_keys_restrict_deletion() -> None:
    foreign_keys = [
        foreign_key for table in Base.metadata.tables.values() for foreign_key in table.foreign_keys
    ]
    assert foreign_keys
    deletes = {foreign_key.parent.table.name: foreign_key.ondelete for foreign_key in foreign_keys}
    assert deletes["data_source_schema"] == "CASCADE"
    assert {
        ondelete for table_name, ondelete in deletes.items() if table_name != "data_source_schema"
    } == {"RESTRICT"}
    assert {foreign_key.column.table.schema for foreign_key in foreign_keys} == {CATALOG_SCHEMA}


def test_expected_constraints_and_indexes_are_named() -> None:
    initial = (ROOT / "migrations" / "versions" / "0001_internal_catalog.py").read_text(
        encoding="utf-8"
    )
    upgrade_source, downgrade_source = initial.split("def downgrade", maxsplit=1)
    assert "op.drop_table" not in upgrade_source
    assert "CASCADE" not in initial
    assert "op.drop_table" in downgrade_source
    migrations = "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted((ROOT / "migrations" / "versions").glob("*.py"))
    )

    for table in Base.metadata.tables.values():
        for constraint in table.constraints:
            if isinstance(constraint, (CheckConstraint, UniqueConstraint, ForeignKeyConstraint)):
                assert constraint.name is not None
                assert constraint.name in migrations
        for index in table.indexes:
            assert index.name is not None
            assert index.name in migrations


def test_partial_unique_indexes_allow_one_primary_row() -> None:
    geometry = _index("data_resource_column", "uq_data_resource_column_primary_geometry")
    metadata = _index("dataset_metadata", "uq_dataset_metadata_primary_record")
    assert geometry.unique is True
    assert metadata.unique is True
    assert "is_primary_geometry" in str(geometry.dialect_options["postgresql"]["where"])
    assert "is_primary" in str(metadata.dialect_options["postgresql"]["where"])


def test_server_defaults_match_the_agreed_initial_state() -> None:
    dataset = _table("dataset")
    column = _table("data_resource_column")
    source = _table("data_source")
    publication = _table("dataset_publication")
    assert "INACTIVE" in str(dataset.c.status.server_default.arg)
    assert "PRIVATE" in str(dataset.c.visibility.server_default.arg)
    assert "PENDING" in str(publication.c.validation_status.server_default.arg)
    assert "true" in str(column.c.is_visible.server_default.arg).lower()
    assert "false" in str(column.c.is_editable.server_default.arg).lower()
    assert column.c.is_required.server_default is None
    assert "5432" in str(source.c.port.server_default.arg)
    assert "false" in str(source.c.is_active.server_default.arg).lower()


def test_catalog_has_no_geometry_or_password_columns() -> None:
    for table in Base.metadata.tables.values():
        for column in table.columns:
            assert column.name != "password"
            assert column.name not in {"geom", "geometry", "the_geom"}
            assert type(column.type).__name__ not in {"Geometry", "Geography"}


def test_record_uuid_is_text_and_timestamps_are_timezone_aware() -> None:
    metadata = _table("dataset_metadata")
    assert metadata.c.record_uuid.type.length == 128
    assert type(metadata.c.record_uuid.type).__name__ == "String"
    for table in Base.metadata.tables.values():
        if "created_at" not in table.c:
            continue
        assert table.c.created_at.type.timezone is True
        if table.name == "auth_transaction":
            assert "updated_at" not in table.c
            continue
        assert table.c.updated_at.type.timezone is True


def test_python_defaults_match_the_agreed_initial_state() -> None:
    assert DataSource.port.default.arg == 5432
    assert DataSource.is_active.default.arg is False
    assert DataSource.credential_reference.default is None
    assert Dataset.status.default.arg == "INACTIVE"
    assert Dataset.visibility.default.arg == "PRIVATE"
    assert DataResourceColumn.is_visible.default.arg is True
    assert DataResourceColumn.is_editable.default.arg is False
    assert DataResourceColumn.is_required.default is None
    assert DataResourceColumn.is_primary_geometry.default.arg is False
    assert DatasetMetadata.is_primary.default.arg is False
    assert DatasetMetadata.is_active.default.arg is False
    assert DatasetMetadata.validation_status.default.arg == "PENDING"


def test_resource_has_at_most_one_dataset() -> None:
    configure_mappers()
    assert DataResource.dataset.property.uselist is False
    assert DataSource.resources.property.uselist is True


def test_autogenerate_ignores_objects_outside_the_catalog() -> None:
    from types import SimpleNamespace

    from ide.core.database import include_catalog_name, include_catalog_object

    inside = SimpleNamespace(schema=CATALOG_SCHEMA)
    outside = SimpleNamespace(schema="gis")
    column = SimpleNamespace(schema=None, table=inside)
    assert include_catalog_name("public", "schema", {}) is False
    assert include_catalog_name("gis", "schema", {}) is False
    assert include_catalog_name(CATALOG_SCHEMA, "schema", {}) is True
    assert include_catalog_object(outside, "parcels", "table", True, None) is False
    assert include_catalog_object(inside, "data_source", "table", True, None) is True
    assert include_catalog_object(inside, "alembic_version", "table", True, None) is False
    assert include_catalog_object(column, "name", "column", True, None) is True


def test_registry_import_does_not_require_database_settings(tmp_path: Path) -> None:
    env = os.environ.copy()
    for name in list(env):
        if name.startswith("IDE_"):
            del env[name]
    completed = subprocess.run(
        [sys.executable, "-c", "import ide.modules.registry"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def _table(table_name: str):
    return Base.metadata.tables[_qualified(table_name)]


def _qualified(table_name: str) -> str:
    return f"{CATALOG_SCHEMA}.{table_name}"


def _index(table_name: str, index_name: str):
    return {index.name: index for index in _table(table_name).indexes}[index_name]
