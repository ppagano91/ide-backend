"""Request and response models for discovery and resource registration."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ide.modules.data_resources.policy import IDENTIFIER

Outcome = Literal["valid", "not_found", "incompatible", "unavailable"]


class DataResourceCreate(BaseModel):
    """Identity of an existing external relation. Its type is read from PostgreSQL."""

    model_config = ConfigDict(extra="forbid")

    source_id: int = Field(ge=1)
    schema_name: str
    object_name: str

    @field_validator("schema_name", "object_name")
    @classmethod
    def stored_identifier(cls, value: str) -> str:
        if IDENTIFIER.fullmatch(value) is None:
            raise ValueError("The name must be a stored PostgreSQL identifier.")
        return value


class DataResourceResponse(BaseModel):
    """Registered resource. It does not include external rows or a password."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    source_id: int
    schema_name: str
    object_name: str
    object_type: str
    display_srid: int | None
    is_active: bool
    validation_status: str
    last_checked_at: datetime | None
    last_verified_at: datetime | None
    created_at: datetime
    updated_at: datetime


class DataResourcePage(BaseModel):
    """One page of registered resources."""

    items: list[DataResourceResponse]
    limit: int
    offset: int
    total: int


class DataResourceVerification(DataResourceResponse):
    """Verification outcome. ``unavailable`` keeps the previous conclusive status."""

    outcome: Outcome


class SchemaPage(BaseModel):
    """One page of schemas visible to the source role and allowed by deployment."""

    items: list[str]
    limit: int
    offset: int
    total: int


class DiscoveredRelationResponse(BaseModel):
    """A relation seen in the external catalogs. It is not registered yet."""

    schema_name: str
    object_name: str
    object_type: str


class DiscoveredRelationPage(BaseModel):
    """One page of discovered relations."""

    items: list[DiscoveredRelationResponse]
    limit: int
    offset: int
    total: int


class ColumnResponse(BaseModel):
    """Column metadata from pg_attribute."""

    name: str
    data_type: str
    nullable: bool
    ordinal: int


class KeyResponse(BaseModel):
    """Primary key columns in constraint order."""

    name: str
    columns: list[str]


class ForeignKeyResponse(BaseModel):
    """Foreign key columns in constraint order."""

    name: str
    columns: list[str]
    referenced_schema: str
    referenced_table: str
    referenced_columns: list[str]


class GeometryResponse(BaseModel):
    """Geometry or geography metadata. Unconstrained typmod leaves type and SRID empty."""

    name: str
    storage: str
    geometry_type: str | None
    srid: int | None
    dimensions: int | None


class DiscoveredRelationDetail(BaseModel):
    """Catalog description of one relation. Registration is a separate request."""

    schema_name: str
    object_name: str
    object_type: str
    columns: list[ColumnResponse]
    primary_key: KeyResponse | None
    foreign_keys: list[ForeignKeyResponse]
    geometries: list[GeometryResponse]
