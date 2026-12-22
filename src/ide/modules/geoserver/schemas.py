"""Request and response models for GeoServer instance administration."""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

Name = Annotated[str, Field(min_length=1, max_length=256)]
Username = Annotated[str, Field(min_length=1, max_length=256)]
BaseUrl = Annotated[str, Field(min_length=1, max_length=2048)]
Password = Annotated[SecretStr, Field(min_length=1, max_length=1024)]


class GeoserverCreate(BaseModel):
    """Register an instance. The password is accepted and never returned."""

    model_config = ConfigDict(extra="forbid")

    name: Name
    base_url: BaseUrl
    username: Username
    password: Password

    @field_validator("name", "base_url", "username", mode="before")
    @classmethod
    def strip_text(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class GeoserverUpdate(BaseModel):
    """Change the name, URL, or username. The password has its own endpoint."""

    model_config = ConfigDict(extra="forbid")

    name: Name | None = None
    base_url: BaseUrl | None = None
    username: Username | None = None

    @field_validator("name", "base_url", "username", mode="before")
    @classmethod
    def strip_text(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class GeoserverStatusUpdate(BaseModel):
    """Enable or disable a registered instance."""

    model_config = ConfigDict(extra="forbid")

    is_active: bool


class GeoserverCredentialReplace(BaseModel):
    """Replace the stored password. The previous secret is not returned."""

    model_config = ConfigDict(extra="forbid")

    password: Password


class GeoserverResponse(BaseModel):
    """Public instance data. Credentials and secret references are omitted."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    base_url: str
    username: str | None
    is_active: bool
    availability_status: str
    last_checked_at: datetime | None
    created_at: datetime
    updated_at: datetime


class GeoserverPage(BaseModel):
    """One page of registered instances."""

    items: list[GeoserverResponse]
    limit: int
    offset: int
    total: int


class GeoserverVerifyResponse(BaseModel):
    """Result of a successful connectivity and authentication check."""

    reachable: bool
    authenticated: bool
    version: str | None


class GeoserverWorkspacePage(BaseModel):
    """Workspace names read from GeoServer. Nothing is created."""

    items: list[str]


class GeoserverAccessResponse(BaseModel):
    """Verified external links. Administrative credentials are omitted."""

    web_url: str | None = None
    ogc_api_status: str
    api_url: str | None = None
    documentation_url: str | None = None
    openapi_url: str | None = None
