"""Request and response models for dataset administration."""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ide.modules.states import DatasetStatus, DatasetVisibility

_CODE = re.compile(r"^[a-z][a-z0-9_-]{0,127}$")


class DatasetCreate(BaseModel):
    """Explicit dataset creation. Status and visibility stay at their defaults."""

    model_config = ConfigDict(extra="forbid")

    resource_id: int = Field(ge=1)
    code: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=4000)

    @field_validator("code")
    @classmethod
    def valid_code(cls, value: str) -> str:
        return _code(value)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        return _required_name(value)

    @field_validator("description")
    @classmethod
    def valid_description(cls, value: str | None) -> str | None:
        return _optional_description(value)


class DatasetUpdate(BaseModel):
    """Partial descriptive change. Activation is a separate operation."""

    model_config = ConfigDict(extra="forbid")

    resource_id: int | None = Field(default=None, ge=1)
    code: str | None = Field(default=None, min_length=1, max_length=128)
    name: str | None = Field(default=None, min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=4000)

    @field_validator("code")
    @classmethod
    def valid_code(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _code(value)

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _required_name(value)

    @field_validator("description")
    @classmethod
    def valid_description(cls, value: str | None) -> str | None:
        return _optional_description(value)


class DatasetStatusUpdate(BaseModel):
    """Administrative status and catalog visibility. Neither publishes a layer."""

    model_config = ConfigDict(extra="forbid")

    status: DatasetStatus | None = None
    visibility: DatasetVisibility | None = None


class DatasetResourceResponse(BaseModel):
    """Registered resource linked to a dataset. Catalog flags only."""

    id: int
    source_id: int
    schema_name: str
    object_name: str
    object_type: str
    is_active: bool
    validation_status: str
    source_is_active: bool


class DatasetResourceChoice(DatasetResourceResponse):
    """Registered resource that can be associated with a dataset."""

    dataset_id: int | None


class DatasetResourcePage(BaseModel):
    """Registered resources available for dataset association."""

    items: list[DatasetResourceChoice]
    limit: int
    offset: int
    total: int


class DatasetResponse(BaseModel):
    """Stored dataset and the resource it identifies."""

    id: int
    resource_id: int
    code: str
    name: str
    description: str | None
    status: str
    visibility: str
    created_at: datetime
    updated_at: datetime
    resource: DatasetResourceResponse


class DatasetPage(BaseModel):
    """One page of datasets."""

    items: list[DatasetResponse]
    limit: int
    offset: int
    total: int


class DatasetLinkedResources(BaseModel):
    """Resources associated with one dataset. The current model allows one."""

    items: list[DatasetResourceResponse]


def _code(value: str) -> str:
    normalized = value.strip()
    if _CODE.fullmatch(normalized) is None:
        raise ValueError("The code must be a lowercase identifier.")
    return normalized


def _required_name(value: str) -> str:
    normalized = value.strip()
    if normalized == "":
        raise ValueError("The name must not be empty.")
    return normalized


def _optional_description(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None
