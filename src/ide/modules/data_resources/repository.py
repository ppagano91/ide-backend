"""Persistence for registered external tables and views."""

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ide.modules.datasets.models import Dataset
from ide.modules.geoserver.models import DatasetPublication
from ide.modules.registry import DataResource, DataResourceColumn, DataSource, DataSourceSchema


class DataResourceRepository:
    """Store registered resources in the internal IDE catalog."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_resources(
        self,
        *,
        source_id: int | None,
        limit: int,
        offset: int,
    ) -> tuple[list[DataResource], int]:
        statement = select(DataResource)
        counted = select(func.count()).select_from(DataResource)
        if source_id is not None:
            statement = statement.where(DataResource.source_id == source_id)
            counted = counted.where(DataResource.source_id == source_id)
        total = self._session.scalar(counted)
        rows = self._session.scalars(
            statement.order_by(DataResource.id).limit(limit).offset(offset)
        ).all()
        return list(rows), int(total or 0)

    def get(self, resource_id: int) -> DataResource | None:
        return self._session.get(DataResource, resource_id)

    def find_identity(
        self,
        source_id: int,
        schema_name: str,
        object_name: str,
    ) -> DataResource | None:
        return self._session.scalar(
            select(DataResource).where(
                DataResource.source_id == source_id,
                DataResource.schema_name == schema_name,
                DataResource.object_name == object_name,
            )
        )

    def get_source(self, source_id: int) -> DataSource | None:
        return self._session.get(DataSource, source_id)

    def add(self, resource: DataResource) -> DataResource:
        self._session.add(resource)
        self._commit()
        self._session.refresh(resource)
        return resource

    def save(self, resource: DataResource) -> DataResource:
        self._commit()
        self._session.refresh(resource)
        return resource

    def save_source(self, source: DataSource) -> DataSource:
        self._commit()
        self._session.refresh(source)
        return source

    def list_columns(self, resource_id: int) -> list[DataResourceColumn]:
        rows = self._session.scalars(
            select(DataResourceColumn)
            .where(DataResourceColumn.resource_id == resource_id)
            .order_by(DataResourceColumn.column_name)
        ).all()
        return list(rows)

    def get_column(self, resource_id: int, column_name: str) -> DataResourceColumn | None:
        return self._session.scalar(
            select(DataResourceColumn).where(
                DataResourceColumn.resource_id == resource_id,
                DataResourceColumn.column_name == column_name,
            )
        )

    def primary_geometry(self, resource_id: int) -> DataResourceColumn | None:
        return self._session.scalar(
            select(DataResourceColumn).where(
                DataResourceColumn.resource_id == resource_id,
                DataResourceColumn.is_primary_geometry.is_(True),
            )
        )

    def add_column(self, column: DataResourceColumn) -> DataResourceColumn:
        self._session.add(column)
        self._commit()
        self._session.refresh(column)
        return column

    def save_column(self, column: DataResourceColumn) -> DataResourceColumn:
        self._commit()
        self._session.refresh(column)
        return column

    def has_publication_for_resource(self, resource_id: int) -> bool:
        publication = self._session.scalar(
            select(DatasetPublication.id)
            .join(Dataset, Dataset.id == DatasetPublication.dataset_id)
            .where(Dataset.resource_id == resource_id)
            .limit(1)
        )
        return publication is not None

    def has_publication_for_source(self, source_id: int) -> bool:
        publication = self._session.scalar(
            select(DatasetPublication.id)
            .join(Dataset, Dataset.id == DatasetPublication.dataset_id)
            .join(DataResource, DataResource.id == Dataset.resource_id)
            .where(DataResource.source_id == source_id)
            .limit(1)
        )
        return publication is not None

    def enabled_schema_names(self, source_id: int) -> list[str]:
        rows = self._session.scalars(
            select(DataSourceSchema.schema_name)
            .where(
                DataSourceSchema.source_id == source_id,
                DataSourceSchema.is_enabled.is_(True),
            )
            .order_by(DataSourceSchema.schema_name)
        ).all()
        return list(rows)

    def _commit(self) -> None:
        try:
            self._session.commit()
        except IntegrityError:
            self._session.rollback()
            raise
