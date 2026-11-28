"""Configuration and redaction tests."""

import pytest
from pydantic import SecretStr, ValidationError
from pydantic_settings.exceptions import SettingsError

from ide.core.config import Settings
from ide.core.security import redact_sensitive_text


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "environment": "test",
        "database_url": "postgresql+psycopg://127.0.0.1:5432/ide_test",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_database_url_and_environment_are_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IDE_DATABASE_URL", raising=False)
    monkeypatch.delenv("IDE_ENVIRONMENT", raising=False)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, environment="test")
    with pytest.raises(ValidationError):
        Settings(_env_file=None, database_url="postgresql+psycopg://127.0.0.1:5432/ide_test")


def test_database_url_must_use_the_psycopg_scheme() -> None:
    with pytest.raises(ValidationError) as caught:
        _settings(database_url="mysql://user:super-secret-value@127.0.0.1:3306/ide")
    assert "super-secret-value" not in str(caught.value)


def test_database_url_is_not_serialized() -> None:
    settings = _settings(
        database_url="postgresql+psycopg://user:not-for-logging@127.0.0.1:5432/ide",
    )
    assert isinstance(settings.database_url, SecretStr)
    assert settings.database_url.get_secret_value().endswith("/ide")
    assert "not-for-logging" not in repr(settings)
    assert "not-for-logging" not in settings.model_dump_json()
    assert settings.model_dump()["database_url"] == "***"


def test_external_urls_reject_embedded_credentials() -> None:
    with pytest.raises(ValidationError) as caught:
        _settings(geoserver_base_url="https://user:super-secret-value@geoserver.example/geoserver")
    assert "super-secret-value" not in str(caught.value)


def test_blank_external_urls_are_unset() -> None:
    settings = _settings(geoserver_base_url="  ", geonetwork_base_url="")
    assert settings.geoserver_base_url is None
    assert settings.geonetwork_base_url is None


def test_redacts_passwords_tokens_and_database_urls() -> None:
    text = (
        "password=super-secret-value token=abc123 Authorization: Bearer abc.def "
        "postgresql+psycopg://user:not-for-logging@127.0.0.1:5432/ide"
    )
    redacted = redact_sensitive_text(text)
    assert "super-secret-value" not in redacted
    assert "abc123" not in redacted
    assert "abc.def" not in redacted
    assert "not-for-logging" not in redacted
    assert "password=***" in redacted
    assert "postgresql+psycopg://user:***@127.0.0.1:5432/ide" in redacted
    assert redact_sensitive_text("Bearer abc.def") == "Bearer ***"


def test_oidc_url_rejects_credentials_and_symmetric_algorithms() -> None:
    with pytest.raises(ValidationError) as caught:
        _settings(oidc_base_url="https://user:super-secret-value@idp.example/auth")
    assert "super-secret-value" not in str(caught.value)
    with pytest.raises(ValidationError):
        _settings(oidc_allowed_algorithms="none")
    with pytest.raises(ValidationError):
        _settings(oidc_allowed_algorithms="HS256")


def test_permission_map_rejects_unknown_permissions() -> None:
    with pytest.raises(ValidationError):
        _settings(auth_permission_roles={"admin": ["realm-admin"]})


def test_authentication_is_unconfigured_until_issuer_and_audience_exist() -> None:
    settings = _settings(oidc_base_url="https://idp.example", oidc_realm="ide")
    assert settings.authentication_configured is False
    configured = _settings(
        oidc_base_url="https://idp.example",
        oidc_realm="ide",
        oidc_audiences="ide-api",
    )
    assert configured.authentication_configured is True
    assert configured.oidc_issuer == "https://idp.example/realms/ide"
    assert configured.auth_permission_roles == {}


def test_master_key_is_optional_and_must_be_32_bytes() -> None:
    assert _settings().secret_master_key is None
    assert _settings().secret_store_dir is None
    settings = _settings(
        secret_master_key="AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=",
        secret_store_dir="secrets",
    )
    assert settings.secret_master_key is not None
    assert settings.secret_master_key.get_secret_value().endswith("=")
    assert settings.secret_store_dir == "secrets"
    with pytest.raises(ValidationError):
        _settings(secret_master_key="not-a-key")


def test_json_allow_list_keeps_only_the_listed_endpoint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IDE_DATA_SOURCE_ALLOWED_TARGETS", '["127.0.0.1:5432"]')
    settings = _settings()
    assert settings.data_source_allowed_targets == ("127.0.0.1:5432",)


def test_plain_target_text_is_rejected_before_the_allow_list_validator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IDE_DATA_SOURCE_ALLOWED_TARGETS", "127.0.0.1:5432")
    with pytest.raises(SettingsError):
        _settings()
