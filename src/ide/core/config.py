"""Application settings loaded from the environment."""

from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import SecretStr, field_serializer, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

EnvironmentName = Literal["local", "test", "staging", "production"]
LogLevelName = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]


class Settings(BaseSettings):
    """Runtime configuration.

    Required fields have no defaults. Optional integration URLs stay unset so
    the process can start without GeoServer or GeoNetwork.
    """

    model_config = SettingsConfigDict(
        env_prefix="IDE_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    environment: EnvironmentName
    database_url: SecretStr
    log_level: LogLevelName = "INFO"
    api_v1_prefix: str = "/api/v1"
    geoserver_base_url: str | None = None
    geonetwork_base_url: str | None = None

    @field_validator("database_url", mode="before")
    @classmethod
    def database_url_must_use_psycopg(cls, value: object) -> object:
        if isinstance(value, SecretStr):
            raw = value.get_secret_value()
        elif isinstance(value, str):
            raw = value
        else:
            raise ValueError("IDE_DATABASE_URL must be a string.")
        normalized = raw.strip()
        scheme = normalized.split(":", 1)[0].lower()
        if scheme != "postgresql+psycopg":
            raise ValueError("IDE_DATABASE_URL must use the postgresql+psycopg scheme.")
        return normalized

    @field_validator("geoserver_base_url", "geonetwork_base_url", mode="before")
    @classmethod
    def optional_http_url(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("URL must be a string.")
        normalized = value.strip()
        if normalized == "":
            return None
        parsed = urlsplit(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("URL must be an absolute http or https URL.")
        if parsed.username or parsed.password:
            raise ValueError("URL must not include credentials.")
        return normalized

    @field_validator("api_v1_prefix")
    @classmethod
    def api_prefix_is_absolute(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized.startswith("/") or normalized.startswith("//"):
            raise ValueError("IDE_API_V1_PREFIX must be a single absolute path.")
        if any(character.isspace() for character in normalized):
            raise ValueError("IDE_API_V1_PREFIX must not contain whitespace.")
        trimmed = normalized.rstrip("/")
        return trimmed or "/"

    @field_serializer("database_url")
    def serialize_database_url(self, _value: SecretStr) -> str:
        return "***"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process settings, loaded once."""
    return Settings()
