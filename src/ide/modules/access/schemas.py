"""Request and response models for users, profiles, and permissions."""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

_CODE = re.compile(r"^[a-z][a-z0-9_-]{0,127}$")


class PermissionResponse(BaseModel):
    code: str
    name: str


class ProfileSummary(BaseModel):
    id: int
    code: str
    name: str
    is_active: bool


class UserResponse(BaseModel):
    id: int
    issuer: str
    subject: str
    display_name: str | None
    email: str | None
    is_active: bool
    profiles: list[ProfileSummary]
    permissions: list[str]
    created_at: datetime
    updated_at: datetime


class UserPage(BaseModel):
    items: list[UserResponse]
    limit: int
    offset: int
    total: int


class UserStatusUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_active: bool


class ProfileResponse(BaseModel):
    id: int
    code: str
    name: str
    description: str | None
    is_active: bool
    permissions: list[str]
    created_at: datetime
    updated_at: datetime


class ProfileCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=512)

    @field_validator("code")
    @classmethod
    def valid_code(cls, value: str) -> str:
        cleaned = value.strip()
        if _CODE.fullmatch(cleaned) is None:
            raise ValueError("Profile code is invalid.")
        return cleaned

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Profile name is required.")
        return cleaned

    @field_validator("description")
    @classmethod
    def valid_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class ProfileUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=256)
    description: str | None = Field(default=None, max_length=512)
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def valid_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("Profile name is required.")
        return cleaned
