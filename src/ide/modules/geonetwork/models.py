"""Registered GeoNetwork instances and dataset metadata links."""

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
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ide.core.database import CATALOG_SCHEMA, Base, in_catalog
from ide.core.timestamps import TimestampMixin
from ide.modules.states import AvailabilityStatus, ValidationStatus, sql_in

if TYPE_CHECKING:
    from ide.modules.datasets.models import Dataset


class GeonetworkInstance(TimestampMixin, Base):
    """Administrative registration of a GeoNetwork instance.

    ``is_active`` is independent from ``availability_status``. The stored
    ``base_url`` is unique; callers must normalize it before insert.
    """

    __tablename__ = "geonetwork_instance"
    __table_args__ = in_catalog(
        UniqueConstraint("name", name="uq_geonetwork_instance_name"),
        UniqueConstraint("base_url", name="uq_geonetwork_instance_base_url"),
        CheckConstraint(
            sql_in("availability_status", AvailabilityStatus),
            name="ck_geonetwork_instance_availability_status",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    credential_reference: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    availability_status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=AvailabilityStatus.UNKNOWN.value,
        server_default=text("'UNKNOWN'"),
    )
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    metadata_links: Mapped[list[DatasetMetadata]] = relationship(back_populates="geonetwork")


class DatasetMetadata(TimestampMixin, Base):
    """Link from one dataset to one GeoNetwork record.

    ``record_uuid`` is text, not the PostgreSQL UUID type. Real catalogue
    identifiers were not available to confirm that every value is a UUID, and
    text preserves the external identifier. At most one row per dataset may
    have ``is_primary`` true. ``validation_status`` and ``last_verified_at``
    are the last conclusive result. ``last_checked_at`` and
    ``last_error_code`` describe the last attempt.
    """

    __tablename__ = "dataset_metadata"
    __table_args__ = in_catalog(
        UniqueConstraint(
            "geonetwork_id",
            "record_uuid",
            name="uq_dataset_metadata_record",
        ),
        CheckConstraint(
            sql_in("validation_status", ValidationStatus),
            name="ck_dataset_metadata_validation_status",
        ),
        Index("ix_dataset_metadata_dataset_id", "dataset_id"),
        Index(
            "uq_dataset_metadata_primary_record",
            "dataset_id",
            unique=True,
            postgresql_where=text("is_primary"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    dataset_id: Mapped[int] = mapped_column(
        ForeignKey(
            f"{CATALOG_SCHEMA}.dataset.id",
            name="fk_dataset_metadata_dataset_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    geonetwork_id: Mapped[int] = mapped_column(
        ForeignKey(
            f"{CATALOG_SCHEMA}.geonetwork_instance.id",
            name="fk_dataset_metadata_geonetwork_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    record_uuid: Mapped[str] = mapped_column(String(128), nullable=False)
    is_primary: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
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
    last_error_code: Mapped[str | None] = mapped_column(String(64))

    dataset: Mapped[Dataset] = relationship(back_populates="metadata_links")
    geonetwork: Mapped[GeonetworkInstance] = relationship(back_populates="metadata_links")
