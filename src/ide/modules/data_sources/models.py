"""Registered PostgreSQL/PostGIS connection accepted by the IDE."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Identity,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ide.core.database import Base, in_catalog
from ide.core.timestamps import TimestampMixin

if TYPE_CHECKING:
    from ide.modules.data_resources.models import DataResource


class DataSource(TimestampMixin, Base):
    """Authorized connection to an external PostgreSQL/PostGIS database.

    ``credential_reference`` points at a secret store. The password itself is
    not a column. New connections stay inactive until an explicit check.
    """

    __tablename__ = "data_source"
    __table_args__ = in_catalog(
        UniqueConstraint("name", name="uq_data_source_name"),
        CheckConstraint("port >= 1 AND port <= 65535", name="ck_data_source_port"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    host: Mapped[str] = mapped_column(String(256), nullable=False)
    port: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=5432,
        server_default=text("5432"),
    )
    database_name: Mapped[str] = mapped_column(String(256), nullable=False)
    username: Mapped[str] = mapped_column(String(256), nullable=False)
    credential_reference: Mapped[str | None] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )

    resources: Mapped[list[DataResource]] = relationship(back_populates="source")
