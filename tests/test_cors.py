"""Browser origin policy for the session cookie."""

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ide.core.config import Settings
from ide.main import create_app

FRONTEND = "http://127.0.0.1:5173"


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "environment": "test",
        "database_url": "postgresql+psycopg://127.0.0.1:5432/ide_test",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_cors_origin_is_read_from_the_environment_as_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IDE_CORS_ALLOWED_ORIGINS", FRONTEND)
    assert _settings().cors_allowed_origins == (FRONTEND,)


def test_cors_origins_are_empty_by_default() -> None:
    assert _settings().cors_allowed_origins == ()


def test_cors_origin_normalizes_a_trailing_slash() -> None:
    settings = _settings(cors_allowed_origins="http://127.0.0.1:5173/")
    assert settings.cors_allowed_origins == (FRONTEND,)


def test_cors_origins_accept_a_json_array() -> None:
    settings = _settings(cors_allowed_origins='["http://127.0.0.1:5173"]')
    assert settings.cors_allowed_origins == (FRONTEND,)


def test_cors_origins_accept_a_comma_separated_list() -> None:
    settings = _settings(cors_allowed_origins="https://ide.example, http://127.0.0.1:5173")
    assert settings.cors_allowed_origins == ("https://ide.example", FRONTEND)


def test_cors_origin_rejects_wildcards_paths_and_credentials() -> None:
    with pytest.raises(ValidationError):
        _settings(cors_allowed_origins="*")
    with pytest.raises(ValidationError):
        _settings(cors_allowed_origins="http://127.0.0.1:5173,*")
    with pytest.raises(ValidationError):
        _settings(cors_allowed_origins="http://127.0.0.1:5173/app")
    with pytest.raises(ValidationError) as caught:
        _settings(cors_allowed_origins="http://user:super-secret-value@127.0.0.1:5173")
    assert "super-secret-value" not in str(caught.value)


def test_cors_stays_disabled_until_an_origin_is_configured() -> None:
    with TestClient(create_app(_settings())) as client:
        response = client.get("/health", headers={"Origin": FRONTEND})
    assert "access-control-allow-origin" not in response.headers


def test_cors_allows_only_the_configured_origin_with_credentials() -> None:
    settings = _settings(cors_allowed_origins=FRONTEND)
    with TestClient(create_app(settings)) as client:
        preflight = client.options(
            "/api/v1/auth/logout",
            headers={
                "Origin": FRONTEND,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-csrf-token",
            },
        )
        health = client.get("/health", headers={"Origin": FRONTEND})
        denied = client.get("/health", headers={"Origin": "http://127.0.0.1:9999"})
        rejected = client.options(
            "/api/v1/auth/logout",
            headers={
                "Origin": FRONTEND,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        failure = client.get("/api/v1/auth/me", headers={"Origin": FRONTEND})

    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == FRONTEND
    assert preflight.headers["access-control-allow-credentials"] == "true"
    assert preflight.headers["access-control-allow-origin"] != "*"
    allowed_headers = preflight.headers["access-control-allow-headers"].lower()
    assert "x-csrf-token" in allowed_headers
    assert "content-type" in allowed_headers
    assert "authorization" not in allowed_headers
    allowed_methods = preflight.headers["access-control-allow-methods"].upper()
    for method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
        assert method in allowed_methods
    assert health.headers["access-control-allow-origin"] == FRONTEND
    assert health.headers["access-control-allow-credentials"] == "true"
    assert denied.headers.get("access-control-allow-origin") is None
    assert rejected.status_code == 400
    assert "authorization" not in rejected.headers.get("access-control-allow-headers", "").lower()
    assert failure.status_code == 401
    assert failure.headers["access-control-allow-origin"] == FRONTEND
    assert failure.headers["access-control-allow-credentials"] == "true"
