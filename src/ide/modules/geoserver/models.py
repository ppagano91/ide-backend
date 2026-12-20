"""Registered GeoServer instances and dataset publications."""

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


class GeoserverInstance(TimestampMixin, Base):
    """Administrative registration of a GeoServer instance.

    ``is_active`` is independent from ``availability_status``. The stored
    ``base_url`` is unique; callers must normalize it before insert. The
    normalization algorithm is not enforced in the database.
    """

    __tablename__ = "geoserver_instance"
    __table_args__ = in_catalog(
        UniqueConstraint("name", name="uq_geoserver_instance_name"),
        UniqueConstraint("base_url", name="uq_geoserver_instance_base_url"),
        CheckConstraint(
            sql_in("availability_status", AvailabilityStatus),
            name="ck_geoserver_instance_availability_status",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    username: Mapped[str | None] = mapped_column(String(256))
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

    publications: Mapped[list[DatasetPublication]] = relationship(back_populates="geoserver")


class DatasetPublication(TimestampMixin, Base):
    """Link from one dataset to one GeoServer layer.

    The layer identity is unique per GeoServer instance, so the same layer
    cannot belong to two datasets. ``validation_status`` and
    ``last_verified_at`` are the last conclusive result. ``last_checked_at``
    and ``last_error_code`` describe the last attempt and may record a
    communication failure without changing the conclusive status.
    """

    __tablename__ = "dataset_publication"
    __table_args__ = in_catalog(
        UniqueConstraint(
            "geoserver_id",
            "workspace_name",
            "layer_name",
            name="uq_dataset_publication_layer",
        ),
        CheckConstraint(
            sql_in("validation_status", ValidationStatus),
            name="ck_dataset_publication_validation_status",
        ),
        Index("ix_dataset_publication_dataset_id", "dataset_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    dataset_id: Mapped[int] = mapped_column(
        ForeignKey(
            f"{CATALOG_SCHEMA}.dataset.id",
            name="fk_dataset_publication_dataset_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    geoserver_id: Mapped[int] = mapped_column(
        ForeignKey(
            f"{CATALOG_SCHEMA}.geoserver_instance.id",
            name="fk_dataset_publication_geoserver_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    workspace_name: Mapped[str] = mapped_column(String(256), nullable=False)
    layer_name: Mapped[str] = mapped_column(String(256), nullable=False)
    datastore_name: Mapped[str | None] = mapped_column(String(256))
    feature_type_name: Mapped[str | None] = mapped_column(String(256))
    native_name: Mapped[str | None] = mapped_column(String(64))
    geometry_column: Mapped[str | None] = mapped_column(String(64))
    geometry_type: Mapped[str | None] = mapped_column(String(64))
    native_srid: Mapped[int | None] = mapped_column(BigInteger)
    datastore_host: Mapped[str | None] = mapped_column(String(256))
    datastore_port: Mapped[int | None] = mapped_column(BigInteger)
    datastore_database: Mapped[str | None] = mapped_column(String(256))
    datastore_schema: Mapped[str | None] = mapped_column(String(64))
    datastore_username: Mapped[str | None] = mapped_column(String(256))
    datastore_credential_reference: Mapped[str | None] = mapped_column(Text)
    datastore_managed: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    layer_managed: Mapped[bool] = mapped_column(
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

    dataset: Mapped[Dataset] = relationship(back_populates="publications")
    geoserver: Mapped[GeoserverInstance] = relationship(back_populates="publications")
