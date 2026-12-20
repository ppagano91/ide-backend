"""Application bootstrap tests that do not require PostgreSQL."""

import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from ide.api.router import build_api_router
from ide.core.config import Settings, get_settings
from ide.core.database import CATALOG_SCHEMA, Base, get_db
from ide.main import create_app

ROOT = Path(__file__).resolve().parents[1]


def test_app_initializes() -> None:
    application = create_app()
    assert isinstance(application, FastAPI)
    assert application.version == "0.1.0"
    assert application.debug is False


def test_app_starts_without_geoserver_or_geonetwork() -> None:
    settings = Settings(
        _env_file=None,
        environment="test",
        database_url="postgresql+psycopg://127.0.0.1:5432/ide_test",
        geoserver_base_url=None,
        geonetwork_base_url=None,
    )
    assert settings.geoserver_base_url is None
    assert settings.geonetwork_base_url is None

    with TestClient(create_app(settings)) as test_client:
        response = test_client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_health_does_not_create_a_database_engine(monkeypatch) -> None:
    def fail_create_engine(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("database engine must not be created")

    monkeypatch.setattr("ide.core.database.create_engine", fail_create_engine)
    with TestClient(create_app()) as test_client:
        response = test_client.get("/health")

    assert response.status_code == 200


def test_catalog_models_register_the_catalog_tables() -> None:
    from sqlalchemy.orm import configure_mappers

    import ide.modules.registry

    configure_mappers()
    assert set(Base.metadata.tables) == {
        f"{CATALOG_SCHEMA}.{name}"
        for name in (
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
        )
    }
    assert ide.modules.registry.Dataset.__tablename__ == "dataset"


def test_initial_revision_exists() -> None:
    versions = ROOT / "migrations" / "versions"
    scripts = sorted(path.name for path in versions.glob("*.py"))
    assert scripts == [
        "0001_internal_catalog.py",
        "0002_catalog_schema.py",
        "0003_source_schemas.py",
        "0004_auth_sessions.py",
        "0005_access_control.py",
        "0006_geoserver_instances.py",
        "0007_dataset_publications.py",
    ]


def test_module_routers_register_on_the_versioned_api() -> None:
    router = build_api_router()
    feature = APIRouter()

    @feature.get("/example")
    def example() -> dict[str, str]:
        return {"status": "ok"}

    router.include_router(feature)
    application = FastAPI()
    application.include_router(router, prefix="/api/v1")

    with TestClient(application) as test_client:
        response = test_client.get("/api/v1/example")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_get_db_closes_session_without_connecting(monkeypatch) -> None:
    state = {"closed": False, "rolled_back": False}

    class FakeSession:
        def rollback(self) -> None:
            state["rolled_back"] = True

        def close(self) -> None:
            state["closed"] = True

    monkeypatch.setattr("ide.core.database.get_session_factory", lambda: lambda: FakeSession())
    generator = get_db()
    session = next(generator)
    assert isinstance(session, FakeSession)
    generator.close()
    assert state["closed"] is True
    assert state["rolled_back"] is False


def test_get_db_rolls_back_when_the_unit_of_work_fails(monkeypatch) -> None:
    state = {"closed": False, "rolled_back": False}

    class FakeSession:
        def rollback(self) -> None:
            state["rolled_back"] = True

        def close(self) -> None:
            state["closed"] = True

    monkeypatch.setattr("ide.core.database.get_session_factory", lambda: lambda: FakeSession())
    generator = get_db()
    next(generator)
    with pytest.raises(RuntimeError):
        generator.throw(RuntimeError("boom"))
    assert state["rolled_back"] is True
    assert state["closed"] is True


def test_process_does_not_start_without_required_settings(tmp_path: Path) -> None:
    env = os.environ.copy()
    for name in list(env):
        if name.startswith("IDE_"):
            del env[name]
    completed = subprocess.run(
        [sys.executable, "-c", "from ide.main import app"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = f"{completed.stdout}\n{completed.stderr}"
    assert completed.returncode != 0
    assert "connection refused" not in combined.lower()
    assert "could not connect" not in combined.lower()
    assert "super-secret-value" not in combined


def test_dependencies_are_exact_pins() -> None:
    project_file = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requirements = [
        *project_file["project"]["dependencies"],
        *project_file["dependency-groups"]["dev"],
        *project_file["build-system"]["requires"],
    ]
    for requirement in requirements:
        assert "==" in requirement
        assert ">=" not in requirement
        assert "~=" not in requirement
    assert project_file["project"]["requires-python"] == ">=3.12,<3.13"
    assert (ROOT / "uv.lock").is_file()


def test_cached_settings_can_be_cleared() -> None:
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.environment == "test"
    assert settings.database_url.get_secret_value().startswith("postgresql+psycopg://")
