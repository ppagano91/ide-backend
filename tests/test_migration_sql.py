"""Offline rendering of the initial migration. It does not connect to PostgreSQL."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_upgrade_sql_creates_the_catalog_without_dropping_tables() -> None:
    sql = _render("upgrade", "head")
    normalized = sql.upper()
    for table_name in (
        "DATA_SOURCE",
        "DATA_RESOURCE",
        "DATA_RESOURCE_COLUMN",
        "DATASET",
        "DATASET_PUBLICATION",
        "DATASET_METADATA",
        "GEOSERVER_INSTANCE",
        "GEONETWORK_INSTANCE",
    ):
        assert f"CREATE TABLE {table_name}" in normalized
    assert "ON DELETE RESTRICT" in normalized
    assert "JSONB" in normalized
    assert "IS_PRIMARY_GEOMETRY" in normalized
    assert "IS_PRIMARY" in normalized
    assert "DROP TABLE" not in normalized
    assert "GEOMETRY(" not in normalized
    assert "POSTGIS" not in normalized
    assert normalized.count("SET SCHEMA IDE_CATALOG") == 8
    assert "CREATE TABLE IDE_CATALOG.AUTH_SESSION" in normalized
    assert "CREATE TABLE IDE_CATALOG.AUTH_TRANSACTION" in normalized
    assert "CREATE SCHEMA IF NOT EXISTS IDE_CATALOG" in normalized
    assert "REVOKE ALL ON SCHEMA IDE_CATALOG FROM PUBLIC" in normalized


def test_schema_downgrade_returns_tables_without_dropping_them() -> None:
    sql = _render("downgrade", "0002_catalog_schema:0001_internal_catalog")
    normalized = sql.upper()
    assert normalized.count("SET SCHEMA PUBLIC") == 8
    assert "DROP TABLE" not in normalized
    assert "CASCADE" not in normalized


def test_downgrade_sql_drops_only_the_catalog_tables() -> None:
    sql = _render("downgrade", "0001_internal_catalog:base")
    normalized = sql.upper()
    assert "DROP TABLE DATASET_METADATA" in normalized
    assert "DROP TABLE DATA_SOURCE" in normalized
    assert "CASCADE" not in normalized


def _render(direction: str, revision: str) -> str:
    env = os.environ.copy()
    env["IDE_ENVIRONMENT"] = "test"
    env["IDE_DATABASE_URL"] = "postgresql+psycopg://127.0.0.1:5432/ide_test"
    completed = subprocess.run(
        [sys.executable, "-m", "alembic", direction, revision, "--sql"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "could not connect" not in completed.stderr.lower()
    return completed.stdout
