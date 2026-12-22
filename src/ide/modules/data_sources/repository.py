"""Persistence for registered external database connections."""

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ide.modules.datasets.models import Dataset
from ide.modules.geoserver.models import DatasetPublication
from ide.modules.registry import DataResource, DataSource, DataSourceSchema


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

    def list_schemas(self, source_id: int) -> list[DataSourceSchema]:
        rows = self._session.scalars(
            select(DataSourceSchema)
            .where(DataSourceSchema.source_id == source_id)
            .order_by(DataSourceSchema.schema_name)
        ).all()
        return list(rows)

    def upsert_schema(
        self,
        source_id: int,
        schema_name: str,
        *,
        is_enabled: bool,
    ) -> DataSourceSchema:
        row = self._session.scalar(
            select(DataSourceSchema).where(
                DataSourceSchema.source_id == source_id,
                DataSourceSchema.schema_name == schema_name,
            )
        )
        if row is None:
            row = DataSourceSchema(
                source_id=source_id,
                schema_name=schema_name,
                is_enabled=is_enabled,
            )
            self._session.add(row)
        else:
            row.is_enabled = is_enabled
        self._commit()
        self._session.refresh(row)
        return row

    def delete_schema(self, source_id: int, schema_name: str) -> bool:
        row = self._session.scalar(
            select(DataSourceSchema).where(
                DataSourceSchema.source_id == source_id,
                DataSourceSchema.schema_name == schema_name,
            )
        )
        if row is None:
            return False
        self._session.delete(row)
        self._commit()
        return True

    def has_publication_for_source(self, source_id: int) -> bool:
        publication = self._session.scalar(
            select(DatasetPublication.id)
            .join(Dataset, Dataset.id == DatasetPublication.dataset_id)
            .join(DataResource, DataResource.id == Dataset.resource_id)
            .where(DataResource.source_id == source_id)
            .limit(1)
        )
        return publication is not None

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
