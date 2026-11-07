"""Persistence for registered external database connections."""

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ide.modules.registry import DataResource, DataSource


class DataSourceRepository:
    """Store data sources in the internal IDE catalog."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_sources(self, *, limit: int, offset: int) -> tuple[list[DataSource], int]:
        total = self._session.scalar(select(func.count()).select_from(DataSource))
        rows = self._session.scalars(
            select(DataSource).order_by(DataSource.id).limit(limit).offset(offset)
        ).all()
        return list(rows), int(total or 0)

    def get(self, source_id: int) -> DataSource | None:
        return self._session.get(DataSource, source_id)

    def add(self, source: DataSource) -> DataSource:
        self._session.add(source)
        self._commit()
        self._session.refresh(source)
        return source

    def save(self, source: DataSource) -> DataSource:
        self._commit()
        self._session.refresh(source)
        return source

    def delete(self, source: DataSource) -> None:
        self._session.delete(source)
        self._commit()

    def count_resources(self, source_id: int) -> int:
        total = self._session.scalar(
            select(func.count())
            .select_from(DataResource)
            .where(DataResource.source_id == source_id)
        )
        return int(total or 0)

    def _commit(self) -> None:
        try:
            self._session.commit()
        except IntegrityError:
            self._session.rollback()
            raise
