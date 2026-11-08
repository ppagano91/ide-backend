"""Registered external tables or views and their form customizations."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    UniqueConstraint,
    false,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ide.core.database import CATALOG_SCHEMA, Base, in_catalog
from ide.core.timestamps import TimestampMixin
from ide.modules.states import ObjectType, ValidationStatus, sql_in

if TYPE_CHECKING:
    from ide.modules.data_sources.models import DataSource
    from ide.modules.datasets.models import Dataset


class DataResource(TimestampMixin, Base):
    """One registered table, view, or materialized view in an external database.

    ``display_srid`` is a display preference. It is not the source SRID and
    this table does not store geometry values. ``validation_status`` and
    ``last_verified_at`` keep the last conclusive check. ``last_checked_at``
    records the last attempt, including a communication failure that must not
    replace the conclusive status.
    """

    __tablename__ = "data_resource"
    __table_args__ = in_catalog(
        UniqueConstraint(
            "source_id",
            "schema_name",
            "object_name",
            name="uq_data_resource_identity",
        ),
        CheckConstraint(sql_in("object_type", ObjectType), name="ck_data_resource_object_type"),
        CheckConstraint(
            sql_in("validation_status", ValidationStatus),
            name="ck_data_resource_validation_status",
        ),
        CheckConstraint(
            "display_srid IS NULL OR display_srid > 0",
            name="ck_data_resource_display_srid",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    source_id: Mapped[int] = mapped_column(
        ForeignKey(
            f"{CATALOG_SCHEMA}.data_source.id",
            name="fk_data_resource_source_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    schema_name: Mapped[str] = mapped_column(String(64), nullable=False)
    object_name: Mapped[str] = mapped_column(String(64), nullable=False)
    object_type: Mapped[str] = mapped_column(String(32), nullable=False)
    display_srid: Mapped[int | None] = mapped_column(Integer)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    validation_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=ValidationStatus.PENDING.value,
        server_default=text("'PENDING'"),
    )
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    source: Mapped[DataSource] = relationship(back_populates="resources")
    columns: Mapped[list[DataResourceColumn]] = relationship(back_populates="resource")
    dataset: Mapped[Dataset | None] = relationship(back_populates="resource", uselist=False)


class DataResourceColumn(TimestampMixin, Base):
    """Optional presentation overrides for one external column.

    A row is a customization, not a copy of ``information_schema``. Deleting
    the row resets that customization and does not drop the external column.
    ``is_required`` null means the form adds no requirement of its own.
    """

    __tablename__ = "data_resource_column"
    __table_args__ = in_catalog(
        UniqueConstraint("resource_id", "column_name", name="uq_data_resource_column_name"),
        CheckConstraint(
            "display_order IS NULL OR display_order > 0",
            name="ck_data_resource_column_display_order",
        ),
        CheckConstraint(
            "display_names IS NULL OR jsonb_typeof(display_names) = 'object'",
            name="ck_data_resource_column_display_names",
        ),
        Index(
            "uq_data_resource_column_primary_geometry",
            "resource_id",
            unique=True,
            postgresql_where=text("is_primary_geometry"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    resource_id: Mapped[int] = mapped_column(
        ForeignKey(
            f"{CATALOG_SCHEMA}.data_resource.id",
            name="fk_data_resource_column_resource_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    column_name: Mapped[str] = mapped_column(String(64), nullable=False)
    display_names: Mapped[dict[str, str] | None] = mapped_column(JSONB)
    display_order: Mapped[int | None] = mapped_column(Integer)
    is_visible: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=true(),
    )
    is_editable: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    is_required: Mapped[bool | None] = mapped_column(Boolean)
    is_primary_geometry: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )

    resource: Mapped[DataResource] = relationship(back_populates="columns")
