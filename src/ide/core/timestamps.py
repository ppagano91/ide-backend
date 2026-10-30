"""Shared audit columns for the internal catalog."""

from datetime import datetime

from sqlalchemy import DateTime, func
from sqlalchemy.orm import Mapped, mapped_column


class TimestampMixin:
    """Creation and update timestamps stored as ``timestamptz``.

    Inserts receive both values from PostgreSQL. SQLAlchemy refreshes
    ``updated_at`` on ORM updates. This phase has no non-ORM write path.
    """

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
