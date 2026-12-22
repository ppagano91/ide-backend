"""Persistence for datasets in the internal catalog."""

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from ide.modules.data_resources.models import DataResource
from ide.modules.datasets.models import Dataset
from ide.modules.geonetwork.models import DatasetMetadata
from ide.modules.geoserver.models import DatasetPublication


class DatasetRepository:
    """Store datasets and read the registered resources they identify."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def list_datasets(
        self,
        *,
        status: str | None,
        query: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[Dataset], int]:
        statement = select(Dataset).options(
            joinedload(Dataset.resource).joinedload(DataResource.source)
        )
        counted = select(func.count()).select_from(Dataset)
        if status is not None:
            statement = statement.where(Dataset.status == status)
            counted = counted.where(Dataset.status == status)
        if query:
            pattern = f"%{_escape_like(query)}%"
            matched = or_(
                Dataset.code.ilike(pattern, escape="\\"),
                Dataset.name.ilike(pattern, escape="\\"),
            )
            statement = statement.where(matched)
            counted = counted.where(matched)
        total = self._session.scalar(counted)
        rows = (
            self._session.scalars(statement.order_by(Dataset.id).limit(limit).offset(offset))
            .unique()
            .all()
        )
        return list(rows), int(total or 0)

    def get(self, dataset_id: int) -> Dataset | None:
        return self._session.scalar(
            select(Dataset)
            .options(joinedload(Dataset.resource).joinedload(DataResource.source))
            .where(Dataset.id == dataset_id)
        )

    def find_code(self, code: str) -> Dataset | None:
        return self._session.scalar(select(Dataset).where(Dataset.code == code))

    def find_resource_dataset(self, resource_id: int) -> Dataset | None:
        return self._session.scalar(select(Dataset).where(Dataset.resource_id == resource_id))

    def get_resource(self, resource_id: int) -> DataResource | None:
        return self._session.scalar(
            select(DataResource)
            .options(joinedload(DataResource.source))
            .where(DataResource.id == resource_id)
        )

    def list_resources(self, *, limit: int, offset: int) -> tuple[list[DataResource], int]:
        total = self._session.scalar(select(func.count()).select_from(DataResource))
        rows = (
            self._session.scalars(
                select(DataResource)
                .options(joinedload(DataResource.source), joinedload(DataResource.dataset))
                .order_by(DataResource.id)
                .limit(limit)
                .offset(offset)
            )
            .unique()
            .all()
        )
        return list(rows), int(total or 0)

    def has_publication(self, dataset_id: int) -> bool:
        publication = self._session.scalar(
            select(DatasetPublication.id)
            .where(DatasetPublication.dataset_id == dataset_id)
            .limit(1)
        )
        return publication is not None

    def has_external_links(self, dataset_id: int) -> bool:
        publication = self._session.scalar(
            select(DatasetPublication.id)
            .where(DatasetPublication.dataset_id == dataset_id)
            .limit(1)
        )
        if publication is not None:
            return True
        metadata = self._session.scalar(
            select(DatasetMetadata.id).where(DatasetMetadata.dataset_id == dataset_id).limit(1)
        )
        return metadata is not None

    def add(self, dataset: Dataset) -> Dataset:
        self._session.add(dataset)
        self._commit()
        loaded = self.get(dataset.id)
        if loaded is None:
            raise RuntimeError("The dataset was not stored.")
        return loaded

    def save(self, dataset: Dataset) -> Dataset:
        self._commit()
        loaded = self.get(dataset.id)
        if loaded is None:
            raise RuntimeError("The dataset was not stored.")
        return loaded

    def _commit(self) -> None:
        self._session.commit()


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
