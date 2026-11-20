"""Request and response models for data source administration."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from ide.modules.data_sources.secrets import reference_is_well_formed


class DataSourceCreate(BaseModel):
    """Metadata for a new external connection. A supplied secret is write-only."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=256)
    host: str = Field(min_length=1, max_length=256)
    port: int = Field(default=5432, ge=1, le=65535)
    database_name: str = Field(min_length=1, max_length=256)
    username: str = Field(min_length=1, max_length=256)
    credential_reference: str | None = Field(default=None, max_length=233)
    password: SecretStr | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        title="credential",
    )

    @field_validator("name", "host", "database_name", "username")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        return _required_text(value)

    @field_validator("credential_reference")
    @classmethod
    def credential_pointer(cls, value: str | None) -> str | None:
        return normalized_reference(value)

    @field_validator("password")
    @classmethod
    def credential_is_present(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        if value.get_secret_value().strip() == "":
            raise ValueError("The credential must not be empty.")
        return value

    @model_validator(mode="after")
    def one_credential_source(self) -> DataSourceCreate:
        if self.password is not None and self.credential_reference is not None:
            raise ValueError("Provide one credential source.")
        return self


class DataSourceUpdate(BaseModel):
    """Partial change. Activation is not accepted on this model."""

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=256)
    host: str | None = Field(default=None, min_length=1, max_length=256)
    port: int | None = Field(default=None, ge=1, le=65535)
    database_name: str | None = Field(default=None, min_length=1, max_length=256)
    username: str | None = Field(default=None, min_length=1, max_length=256)
    credential_reference: str | None = Field(default=None, max_length=233)

    @field_validator("name", "host", "database_name", "username")
    @classmethod
    def strip_optional_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _required_text(value)

    @field_validator("credential_reference")
    @classmethod
    def credential_pointer(cls, value: str | None) -> str | None:
        return normalized_reference(value)


class DataSourceCredentialReplace(BaseModel):
    """Replacement secret. The value is accepted and never returned."""

    model_config = ConfigDict(extra="forbid")

    password: SecretStr = Field(min_length=1, max_length=256, title="credential")

    @field_validator("password")
    @classmethod
    def credential_is_present(cls, value: SecretStr) -> SecretStr:
        if value.get_secret_value().strip() == "":
            raise ValueError("The credential must not be empty.")
        return value


class DataSourceSchemaUpdate(BaseModel):
    """Enable or disable one schema for a source. This does not grant privileges."""

    model_config = ConfigDict(extra="forbid")

    is_enabled: bool


class DataSourceSchemaResponse(BaseModel):
    """A schema name configured for one source."""

    model_config = ConfigDict(from_attributes=True)

    schema_name: str
    is_enabled: bool


class DataSourceSchemaPage(BaseModel):
    """Schemas configured for one source."""

    items: list[DataSourceSchemaResponse]


class DataSourceStatusUpdate(BaseModel):
    """Administrative activation. Enabling repeats the connectivity checks."""

    model_config = ConfigDict(extra="forbid")

    is_active: bool


class DataSourceResponse(BaseModel):
    """Stored connection metadata. It never includes a password."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    host: str
    port: int
    database_name: str
    username: str
    credential_reference: str | None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class DataSourcePage(BaseModel):
    """One page of registered connections."""

    items: list[DataSourceResponse]
    limit: int
    offset: int
    total: int


class ConnectivityResponse(BaseModel):
    """Result of an explicit connectivity check."""

    reachable: bool
    server_version: str
    postgis_available: bool


def normalized_reference(reference: str | None) -> str | None:
    """Strip a reference and reject values that are not a secret pointer."""
    if reference is None:
        return None
    normalized = reference.strip()
    if normalized == "" or not reference_is_well_formed(normalized):
        raise ValueError("credential_reference must be a secret pointer such as env:NAME.")
    return normalized


def _required_text(value: str) -> str:
    normalized = value.strip()
    if normalized == "" or any(character.isspace() for character in normalized):
        raise ValueError("The value must not contain whitespace.")
    return normalized
