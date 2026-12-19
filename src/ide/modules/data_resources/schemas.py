"""Request and response models for discovery and resource registration."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ide.modules.data_resources.policy import IDENTIFIER

_LANGUAGE = re.compile(r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?$")


def _language(language: str) -> None:
    if _LANGUAGE.fullmatch(language) is None:
        raise ValueError("A display name language is not a short language code.")


def _label_text(language: str, label: str) -> str:
    _language(language)
    text = label.strip()
    if not text or len(text) > 128:
        raise ValueError("A display name must contain between 1 and 128 characters.")
    return text


def _replacement_labels(value: dict[str, str]) -> dict[str, str]:
    if not value or len(value) > 8:
        raise ValueError("Display names must contain between 1 and 8 labels.")
    return {language: _label_text(language, label) for language, label in value.items()}


def _display_order(value: int | None) -> int | None:
    if value is not None and (value < 1 or value > 10000):
        raise ValueError("Display order must be between 1 and 10000.")
    return value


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


class QueryableResourceResponse(BaseModel):
    """Resource identity a reader may use to open a record query."""

    id: int
    schema_name: str
    object_name: str
    object_type: str
    source_name: str
    is_active: bool
    available: bool


class QueryableResourcePage(BaseModel):
    """One page of resources visible to a reader."""

    items: list[QueryableResourceResponse]
    limit: int
    offset: int
    total: int


class DataResourceVerification(DataResourceResponse):
    """Verification outcome. ``unavailable`` keeps the previous conclusive status."""

    outcome: Outcome


class ColumnConfigUpdate(BaseModel):
    """Presentation preferences for one existing column. The name stays in the path."""

    model_config = ConfigDict(extra="forbid")

    display_names: dict[str, str] | None
    display_order: int | None
    is_visible: bool
    is_editable: bool
    is_required: bool | None
    is_primary_geometry: bool

    @field_validator("display_names")
    @classmethod
    def labels(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        if value is None:
            return None
        return _replacement_labels(value)

    @field_validator("display_order")
    @classmethod
    def positive_order(cls, value: int | None) -> int | None:
        return _display_order(value)


class ColumnConfigPatch(BaseModel):
    """Partial presentation change. Omitted properties keep their stored values.

    ``display_names`` null clears every label. A null label inside the object
    removes that language and leaves the others. Bool properties do not accept
    null. ``display_order`` and ``is_required`` do.
    """

    model_config = ConfigDict(extra="forbid")

    display_names: dict[str, str | None] | None = None
    display_order: int | None = None
    is_visible: bool | None = None
    is_editable: bool | None = None
    is_required: bool | None = None
    is_primary_geometry: bool | None = None

    @field_validator("display_names")
    @classmethod
    def partial_labels(
        cls,
        value: dict[str, str | None] | None,
    ) -> dict[str, str | None] | None:
        if value is None:
            return None
        if not value or len(value) > 8:
            raise ValueError("Display names must contain between 1 and 8 labels.")
        cleaned: dict[str, str | None] = {}
        for language, label in value.items():
            if label is None:
                _language(language)
                cleaned[language] = None
            else:
                cleaned[language] = _label_text(language, label)
        return cleaned

    @field_validator("display_order")
    @classmethod
    def positive_order(cls, value: int | None) -> int | None:
        return _display_order(value)

    @model_validator(mode="after")
    def require_a_change(self) -> ColumnConfigPatch:
        if not self.model_fields_set:
            raise ValueError("The request must change at least one column property.")
        for name in ("is_visible", "is_editable", "is_primary_geometry"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError("This column property does not accept null.")
        return self


class DisplaySridUpdate(BaseModel):
    """Display SRID preference. Null clears it and does not transform geometries."""

    model_config = ConfigDict(extra="forbid")

    display_srid: int | None

    @field_validator("display_srid")
    @classmethod
    def known_integer_srid(cls, value: int | None) -> int | None:
        if value is not None and (value <= 0 or value > 2_147_483_647):
            raise ValueError("The display SRID must be a positive integer.")
        return value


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


class ResourceColumnResponse(BaseModel):
    """Live PostgreSQL metadata plus presentation preferences.

    Missing preferences use the catalog defaults and do not insert a row.
    ``is_visible`` is not an access-control decision. ``is_editable`` and
    ``is_required`` do not change PostgreSQL privileges or nullability.
    ``geometry.srid`` is the source SRID. The resource ``display_srid`` is separate.
    """

    name: str
    data_type: str
    ordinal: int
    nullable: bool
    default_value: str | None
    generated: bool
    identity: Literal["always", "by_default"] | None
    in_primary_key: bool
    in_foreign_key: bool
    geometry: GeometryResponse | None
    display_names: dict[str, str] | None
    display_order: int | None
    is_visible: bool
    is_editable: bool
    is_required: bool | None
    is_primary_geometry: bool
    structurally_editable: bool
    configured: bool


class ResourceColumnPage(BaseModel):
    """Columns of one registered resource, in physical order."""

    resource_id: int
    object_type: str
    display_srid: int | None
    columns: list[ResourceColumnResponse]


class ResourceStatusUpdate(BaseModel):
    """Administrative activation. Enabling repeats the existing verification."""

    model_config = ConfigDict(extra="forbid")

    is_active: bool


class RecordFilter(BaseModel):
    """One comparison against a real column. Values are not SQL text."""

    model_config = ConfigDict(extra="forbid")

    column: str
    operator: Literal["eq", "ne", "gt", "gte", "lt", "lte", "is_null", "contains"]
    value: Any = None

    @field_validator("column")
    @classmethod
    def stored_column(cls, value: str) -> str:
        if IDENTIFIER.fullmatch(value) is None:
            raise ValueError("The name must be a stored PostgreSQL identifier.")
        return value

    @model_validator(mode="after")
    def value_matches_operator(self) -> RecordFilter:
        if self.operator == "is_null":
            if not isinstance(self.value, bool):
                raise ValueError("is_null requires a boolean value.")
            return self
        if self.value is None or isinstance(self.value, list | dict):
            raise ValueError("The filter requires a scalar value. Use is_null to test NULL.")
        if self.operator == "contains" and not isinstance(self.value, str):
            raise ValueError("contains requires text.")
        if self.operator not in {"eq", "ne"} and isinstance(self.value, bool):
            raise ValueError("A boolean value is only valid for eq, ne, and is_null.")
        return self


class RecordColumnView(BaseModel):
    """Presentation order of one visible column. Hidden columns are omitted."""

    name: str
    ordinal: int
    display_order: int | None
    display_names: dict[str, str] | None
    is_primary_geometry: bool
    geometry_srid: int | None


class RecordCell(BaseModel):
    """One cell. ``column`` is the PostgreSQL name, not a display label."""

    column: str
    value: Any = None


class RecordItem(BaseModel):
    """One row. ``values`` follows ``columns``, not JSON object order."""

    values: list[RecordCell]


class RecordPage(BaseModel):
    """One page of external rows. ``total`` counts the filtered relation.

    ``pagination_stable`` is true when a verified unique key makes the order
    total for this request. Concurrent inserts, updates, and deletes can still
    move rows between requests.
    """

    items: list[RecordItem]
    columns: list[RecordColumnView]
    limit: int
    offset: int
    total: int
    pagination_stable: bool
