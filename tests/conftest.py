"""Shared test setup.

Environment variables are set before importing the application so settings can
load without a .env file and without a running PostgreSQL instance.
"""

import os

os.environ["IDE_ENVIRONMENT"] = "test"
os.environ["IDE_DATABASE_URL"] = "postgresql+psycopg://127.0.0.1:5432/ide_test"
os.environ.pop("IDE_GEOSERVER_BASE_URL", None)
os.environ.pop("IDE_GEONETWORK_BASE_URL", None)

import pytest
from fastapi.testclient import TestClient

from ide.core.config import get_settings
from ide.main import create_app

get_settings.cache_clear()


@pytest.fixture
def app():
    get_settings.cache_clear()
    application = create_app()
    yield application


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client
