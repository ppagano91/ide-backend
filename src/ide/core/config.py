"""Application settings loaded from the environment."""

import base64
import json
import re
from functools import lru_cache
from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_serializer, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from ide.core.security import ALLOWED_JWT_ALGORITHMS
from ide.modules.auth.identity import Permission
from ide.modules.data_sources.destinations import parse_allowed_targets

EnvironmentName = Literal["local", "test", "staging", "production"]
SameSitePolicy = Literal["lax", "strict", "none"]
DataSourceSslMode = Literal["disable", "allow", "prefer", "require", "verify-ca", "verify-full"]
LogLevelName = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
_REALM_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_AUDIENCE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:~/-]{0,255}$")
_CLAIM_PATH = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*(\.[A-Za-z_][A-Za-z0-9_-]*)*$")
_ROLE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_KNOWN_PERMISSIONS = frozenset(permission.value for permission in Permission)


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
    oidc_base_url: str | None = None
    oidc_realm: str | None = None
    oidc_audiences: tuple[str, ...] = ()
    oidc_http_timeout_seconds: float = Field(default=5.0, ge=0.5, le=30)
    oidc_jwks_cache_seconds: int = Field(default=300, ge=30, le=86_400)
    oidc_clock_skew_seconds: int = Field(default=30, ge=0, le=120)
    oidc_allowed_algorithms: tuple[str, ...] = ("RS256",)
    oidc_roles_claim: str = "realm_access.roles"
    auth_permission_roles: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    data_source_allowed_targets: tuple[str, ...] = ()
    geoserver_allowed_targets: tuple[str, ...] = ()
    geoserver_http_timeout_seconds: float = Field(default=5.0, ge=0.5, le=30)
    data_source_connect_timeout_seconds: int = Field(default=5, ge=1, le=30)
    data_source_sslmode: DataSourceSslMode = "require"
    secret_master_key: SecretStr | None = None
    secret_store_dir: str | None = None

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

    oidc_client_id: str | None = None
    oidc_client_secret: SecretStr | None = None
    oidc_redirect_uri: str | None = None
    auth_frontend_url: str | None = None
    auth_post_logout_url: str | None = None
    auth_session_key: SecretStr | None = None
    auth_session_ttl_seconds: int = Field(default=28_800, ge=300, le=1_209_600)
    auth_cookie_name: str = "ide_session"
    auth_cookie_secure: bool = True
    auth_cookie_samesite: SameSitePolicy = "lax"
    auth_cookie_domain: str | None = None
    auth_cookie_path: str = "/api/v1"
    cors_allowed_origins: Annotated[tuple[str, ...], NoDecode] = ()

    @field_validator(
        "geoserver_base_url",
        "geonetwork_base_url",
        "oidc_redirect_uri",
        "auth_frontend_url",
        "auth_post_logout_url",
        mode="before",
    )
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

    @field_validator("oidc_base_url", mode="before")
    @classmethod
    def oidc_base_url_is_absolute(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("OIDC base URL must be a string.")
        normalized = value.strip()
        if normalized == "":
            return None
        parsed = urlsplit(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("OIDC base URL must be an absolute http or https URL.")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("OIDC base URL must not include credentials, a query, or a fragment.")
        return normalized.rstrip("/")

    @field_validator("oidc_realm", mode="before")
    @classmethod
    def oidc_realm_name(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("OIDC realm must be a string.")
        normalized = value.strip()
        if normalized == "":
            return None
        if _REALM_NAME.fullmatch(normalized) is None:
            raise ValueError("OIDC realm contains unsupported characters.")
        return normalized

    @field_validator("oidc_audiences", mode="before")
    @classmethod
    def oidc_audience_list(cls, value: object) -> tuple[str, ...]:
        audiences = _string_items(value)
        if any(_AUDIENCE.fullmatch(audience) is None for audience in audiences):
            raise ValueError("OIDC audience contains unsupported characters.")
        return audiences

    @field_validator("oidc_allowed_algorithms", mode="before")
    @classmethod
    def jwt_algorithms_are_asymmetric(cls, value: object) -> tuple[str, ...]:
        algorithms = tuple(item.upper() for item in _string_items(value))
        if not algorithms or any(item not in ALLOWED_JWT_ALGORITHMS for item in algorithms):
            raise ValueError("JWT algorithms must be an explicit asymmetric allow-list.")
        return algorithms

    @field_validator("oidc_roles_claim")
    @classmethod
    def roles_claim_path(cls, value: str) -> str:
        if _CLAIM_PATH.fullmatch(value) is None:
            raise ValueError("OIDC roles claim must be a dotted claim path.")
        return value

    @field_validator("auth_permission_roles", mode="before")
    @classmethod
    def permission_role_map(cls, value: object) -> dict[str, tuple[str, ...]]:
        if value is None or value == "":
            return {}
        parsed = value
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError("Permission roles must be a JSON object.") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Permission roles must be a JSON object.")
        mapped: dict[str, tuple[str, ...]] = {}
        for permission, roles in parsed.items():
            if not isinstance(permission, str) or permission not in _KNOWN_PERMISSIONS:
                raise ValueError("Permission roles contain an unknown permission.")
            if not isinstance(roles, list | tuple):
                raise ValueError("Each permission must map to a list of role names.")
            cleaned = tuple(str(role).strip() for role in roles if str(role).strip())
            if any(_ROLE_NAME.fullmatch(role) is None for role in cleaned):
                raise ValueError("A configured role name contains unsupported characters.")
            mapped[permission] = cleaned
        return mapped

    @field_validator("data_source_allowed_targets", mode="before")
    @classmethod
    def allowed_data_source_targets(cls, value: object) -> tuple[str, ...]:
        return _canonical_targets(value, "IDE_DATA_SOURCE_ALLOWED_TARGETS")

    @field_validator("geoserver_allowed_targets", mode="before")
    @classmethod
    def allowed_geoserver_targets(cls, value: object) -> tuple[str, ...]:
        return _canonical_targets(value, "IDE_GEOSERVER_ALLOWED_TARGETS")

    @field_validator("oidc_client_id", mode="before")
    @classmethod
    def oidc_client_identifier(cls, value: object) -> str | None:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ValueError("OIDC client id must be a string.")
        normalized = value.strip()
        if normalized == "":
            return None
        if _AUDIENCE.fullmatch(normalized) is None:
            raise ValueError("OIDC client id contains unsupported characters.")
        return normalized

    @field_validator("secret_master_key", "auth_session_key", mode="before")
    @classmethod
    def master_key_is_configured_bytes(cls, value: object) -> str | None:
        if value is None or value == "":
            return None
        if isinstance(value, SecretStr):
            raw = value.get_secret_value().strip()
        elif isinstance(value, str):
            raw = value.strip()
        else:
            raise ValueError("The key must be a string.")
        if raw == "":
            return None
        try:
            decoded = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4))
        except Exception as exc:
            raise ValueError("The key must be 32 bytes of url-safe base64.") from exc
        if len(decoded) != 32:
            raise ValueError("The key must be 32 bytes of url-safe base64.")
        return raw

    @field_validator("secret_store_dir", mode="before")
    @classmethod
    def secret_directory(cls, value: object) -> str | None:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ValueError("IDE_SECRET_STORE_DIR must be a string.")
        normalized = value.strip()
        return normalized or None

    @field_validator("auth_cookie_name")
    @classmethod
    def cookie_name_is_token(cls, value: str) -> str:
        if (
            not value
            or len(value) > 64
            or any(not (character.isalnum() or character == "_") for character in value)
        ):
            raise ValueError("The session cookie name contains unsupported characters.")
        return value

    @field_validator("auth_cookie_domain", mode="before")
    @classmethod
    def cookie_domain_is_host(cls, value: object) -> str | None:
        if value is None or value == "":
            return None
        if not isinstance(value, str):
            raise ValueError("The cookie domain must be a string.")
        normalized = value.strip().lower()
        if not normalized:
            return None
        if (
            "/" in normalized
            or ":" in normalized
            or any(character.isspace() for character in normalized)
        ):
            raise ValueError("The cookie domain must be a host name.")
        return normalized

    @field_validator("auth_cookie_path")
    @classmethod
    def cookie_path_is_absolute(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized.startswith("/") or normalized.startswith("//"):
            raise ValueError("The cookie path must be a single absolute path.")
        return normalized.rstrip("/") or "/"

    @field_validator("cors_allowed_origins", mode="before")
    @classmethod
    def cors_origins_are_explicit(cls, value: object) -> tuple[str, ...]:
        if isinstance(value, str) and value.strip().startswith("["):
            try:
                value = json.loads(value)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    "CORS origins must be a comma-separated list or a JSON array."
                ) from exc
        normalized: list[str] = []
        for origin in _string_items(value):
            item = _browser_origin(origin)
            if item not in normalized:
                normalized.append(item)
        return tuple(normalized)

    @model_validator(mode="after")
    def same_site_none_requires_secure(self) -> Self:
        if self.auth_cookie_samesite == "none" and not self.auth_cookie_secure:
            raise ValueError("SameSite=None requires a Secure cookie.")
        return self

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

    @property
    def authentication_configured(self) -> bool:
        """Return whether protected routes can validate access tokens."""
        return bool(self.oidc_base_url and self.oidc_realm and self.oidc_audiences)

    @property
    def oidc_issuer(self) -> str:
        """Return the expected token issuer for the configured realm."""
        if self.oidc_base_url is None or self.oidc_realm is None:
            raise ValueError("OIDC issuer is not configured.")
        return f"{self.oidc_base_url}/realms/{self.oidc_realm}"

    @property
    def bff_configured(self) -> bool:
        """Return whether the browser login can store a server-side session."""
        return bool(
            self.authentication_configured
            and self.oidc_client_id
            and self.oidc_client_secret
            and self.oidc_redirect_uri
            and self.auth_frontend_url
            and self.auth_session_key
        )

    @property
    def resolved_post_logout_url(self) -> str:
        """Return the only post-logout URL the browser may be sent to."""
        chosen = self.auth_post_logout_url or self.auth_frontend_url
        if not chosen:
            raise ValueError("Post-logout URL is not configured.")
        return chosen

    @property
    def oidc_jwks_url(self) -> str:
        """Return the Keycloak certificate endpoint derived from the issuer."""
        return f"{self.oidc_issuer}/protocol/openid-connect/certs"

    @field_serializer("database_url", "secret_master_key", "oidc_client_secret", "auth_session_key")
    def serialize_secrets(self, value: SecretStr | None) -> str:
        return "***" if value is not None else ""


def _browser_origin(value: str) -> str:
    """Return one browser origin. Wildcards cannot be combined with cookies."""
    if "*" in value:
        raise ValueError("A CORS origin must be explicit.")
    parsed = urlsplit(value.strip())
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("A CORS origin must be an absolute http or https origin.")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("A CORS origin must not include credentials, a query, or a fragment.")
    if parsed.path not in {"", "/"}:
        raise ValueError("A CORS origin must not include a path.")
    host = parsed.hostname
    if host is None:
        raise ValueError("A CORS origin must include a host.")
    if ":" in host:
        host = f"[{host}]"
    port = f":{parsed.port}" if parsed.port is not None else ""
    return f"{scheme}://{host}{port}"


def _canonical_targets(value: object, setting: str) -> tuple[str, ...]:
    entries = _string_items(value)
    try:
        parsed = parse_allowed_targets(entries)
    except ValueError as exc:
        raise ValueError(f"{setting} has an invalid target.") from exc
    return tuple(
        f"{address}:{port}" if ":" not in address else f"[{address}]:{port}"
        for address, port in sorted(parsed)
    )


def _string_items(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = value.split(",")
    elif isinstance(value, list | tuple):
        items = [str(item) for item in value]
    else:
        raise ValueError("Expected a comma-separated string.")
    return tuple(item.strip() for item in items if item.strip())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process settings, loaded once."""
    return Settings()
