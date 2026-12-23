"""Request and response models for dataset publication."""

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

RemoteName = Annotated[str, Field(min_length=1, max_length=63)]
ExistingName = Annotated[str, Field(min_length=1, max_length=256)]
Host = Annotated[str, Field(min_length=1, max_length=256)]
Port = Annotated[int, Field(ge=1, le=65535)]
Text = Annotated[str, Field(min_length=1, max_length=256)]
Password = Annotated[SecretStr, Field(min_length=1, max_length=1024)]


class PublicationLink(BaseModel):
    """Link one existing GeoServer layer. This request does not change GeoServer."""

    model_config = ConfigDict(extra="forbid")

    dataset_id: int = Field(ge=1)
    geoserver_id: int = Field(ge=1)
    workspace_name: ExistingName
    datastore_name: ExistingName
    layer_name: ExistingName

    @field_validator("workspace_name", "datastore_name", "layer_name", mode="before")
    @classmethod
    def strip_text(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class PublicationCreate(BaseModel):
    """Start one publication. The datastore password is never returned."""

    model_config = ConfigDict(extra="forbid")

    dataset_id: int = Field(ge=1)
    geoserver_id: int = Field(ge=1)
    workspace_name: RemoteName
    datastore_name: RemoteName | None = None
    layer_name: RemoteName | None = None
    datastore_host: Host
    datastore_port: Port
    datastore_database: Text
    datastore_schema: Text
    datastore_username: Text
    datastore_password: Password

    @field_validator(
        "workspace_name",
        "datastore_name",
        "layer_name",
        "datastore_host",
        "datastore_database",
        "datastore_schema",
        "datastore_username",
        mode="before",
    )
    @classmethod
    def strip_text(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class PublicationTarget(BaseModel):
    """An active and verified GeoServer instance that can receive a layer."""

    id: int
    name: str
    base_url: str


class PublicationTargetPage(BaseModel):
    """Publication destinations. Credentials are omitted."""

    items: list[PublicationTarget]


class WorkspacePage(BaseModel):
    """Existing workspace names."""

    items: list[str]


class PublicationResponse(BaseModel):
    """Publication state without datastore credentials."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    dataset_id: int
    dataset_code: str | None = None
    dataset_name: str | None = None
    geoserver_id: int
    geoserver_name: str | None = None
    workspace_name: str
    datastore_name: str | None
    layer_name: str
    feature_type_name: str | None
    native_name: str | None
    geometry_column: str | None
    geometry_type: str | None
    native_srid: int | None
    datastore_host: str | None
    datastore_port: int | None
    datastore_database: str | None
    datastore_schema: str | None
    datastore_username: str | None
    datastore_managed: bool
    layer_managed: bool
    is_active: bool
    validation_status: str
    last_checked_at: datetime | None
    last_verified_at: datetime | None
    last_error_code: str | None
    created_at: datetime
    updated_at: datetime


class PublicationPage(BaseModel):
    """A page of publications. Credentials are omitted."""

    items: list[PublicationResponse]
    limit: int
    offset: int
    total: int


class LayerSummary(BaseModel):
    """One existing feature type. Credentials are omitted."""

    workspace_name: str
    datastore_name: str
    layer_name: str


class LayerPage(BaseModel):
    """Existing vector layers of one workspace."""

    items: list[LayerSummary]


class LayerInspection(BaseModel):
    """Validated configuration of an existing layer. No remote resource is changed."""

    workspace_name: str
    datastore_name: str
    layer_name: str
    native_name: str
    srid: int
    database_name: str
    schema_name: str
    dbtype: str
    host: str | None = None
    port: int | None = None
    username: str | None = None


class OgcServiceResponse(BaseModel):
    """Public status of one OGC service. Administrative credentials are omitted."""

    service: str
    status: str
    capabilities_url: str | None = None
    api_url: str | None = None
    collection_url: str | None = None
    openapi_url: str | None = None
    documentation_url: str | None = None


class PublicationServices(BaseModel):
    """Public OGC references for one publication. Credentials are not included."""

    qualified_name: str
    wms_url: str
    wfs_url: str
    wms_available: bool
    wfs_available: bool
    items: list[OgcServiceResponse]


class ViewerLayerResponse(BaseModel):
    """One public WMS layer the anonymous viewer may request."""

    id: int
    dataset_id: int
    dataset_title: str
    description: str | None = None
    workspace: str
    layer_name: str
    qualified_name: str
    wms_url: str
    crs: str
    crs_supported: bool
    queryable: bool
    info_formats: list[str]
    legend_url: str | None = None
    extent: list[float] | None = None
    extent_crs: str | None = None


class ViewerLayerPage(BaseModel):
    """Public viewer catalog. Administrative publication fields are omitted."""

    items: list[ViewerLayerResponse]
