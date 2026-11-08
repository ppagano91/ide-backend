"""Operational dataset identity for one registered resource."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ide.core.database import CATALOG_SCHEMA, Base, in_catalog
from ide.core.timestamps import TimestampMixin
from ide.modules.states import DatasetStatus, DatasetVisibility, sql_in

if TYPE_CHECKING:
    from ide.modules.data_resources.models import DataResource
    from ide.modules.geonetwork.models import DatasetMetadata
    from ide.modules.geoserver.models import DatasetPublication


class Dataset(TimestampMixin, Base):
    """Operational identity of one registered resource.

    ``code`` is unique inside this internal database. Whether the same code
    may exist in another environment is undecided, so this schema does not
    add an environment column. New datasets start inactive and private.
    """

    __tablename__ = "dataset"
    __table_args__ = in_catalog(
        UniqueConstraint("code", name="uq_dataset_code"),
        UniqueConstraint("resource_id", name="uq_dataset_resource_id"),
        CheckConstraint(sql_in("status", DatasetStatus), name="ck_dataset_status"),
        CheckConstraint(sql_in("visibility", DatasetVisibility), name="ck_dataset_visibility"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    resource_id: Mapped[int] = mapped_column(
        ForeignKey(
            f"{CATALOG_SCHEMA}.data_resource.id",
            name="fk_dataset_resource_id",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    code: Mapped[str] = mapped_column(String(128), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=DatasetStatus.INACTIVE.value,
        server_default=text("'INACTIVE'"),
    )
    visibility: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default=DatasetVisibility.PRIVATE.value,
        server_default=text("'PRIVATE'"),
    )

    resource: Mapped[DataResource] = relationship(back_populates="dataset")
    publications: Mapped[list[DatasetPublication]] = relationship(back_populates="dataset")
    metadata_links: Mapped[list[DatasetMetadata]] = relationship(back_populates="dataset")
