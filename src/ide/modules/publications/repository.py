"""Persistence for dataset publications and the catalog rows they depend on."""

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, joinedload

from ide.modules.data_resources.models import DataResource
from ide.modules.data_sources.models import DataSource, DataSourceSchema
from ide.modules.datasets.models import Dataset
from ide.modules.geoserver.models import DatasetPublication, GeoserverInstance
from ide.modules.states import DatasetStatus, DatasetVisibility, ValidationStatus


class PublicationRepository:
    """Read publication prerequisites and store publication rows."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def get_dataset(self, dataset_id: int) -> Dataset | None:
        return self._session.scalar(
            select(Dataset)
            .options(
                joinedload(Dataset.resource).joinedload(DataResource.source),
                joinedload(Dataset.resource).joinedload(DataResource.columns),
            )
            .where(Dataset.id == dataset_id)
        )

    def get_instance(self, instance_id: int) -> GeoserverInstance | None:
        return self._session.get(GeoserverInstance, instance_id)

    def list_targets(self) -> list[GeoserverInstance]:
        rows = self._session.scalars(
            select(GeoserverInstance)
            .where(
                GeoserverInstance.is_active.is_(True),
                GeoserverInstance.availability_status == "AVAILABLE",
            )
            .order_by(GeoserverInstance.id)
        ).all()
        return list(rows)

    def schema_enabled(self, source_id: int, schema_name: str) -> bool:
        row = self._session.scalar(
            select(DataSourceSchema).where(
                DataSourceSchema.source_id == source_id,
                DataSourceSchema.schema_name == schema_name,
                DataSourceSchema.is_enabled.is_(True),
            )
        )
        return row is not None

    def list_for_dataset(self, dataset_id: int) -> list[DatasetPublication]:
        rows = self._session.scalars(
            select(DatasetPublication)
            .where(DatasetPublication.dataset_id == dataset_id)
            .order_by(DatasetPublication.id)
        ).all()
        return list(rows)

    def get(self, publication_id: int) -> DatasetPublication | None:
        return self._session.scalar(
            select(DatasetPublication)
            .options(
                joinedload(DatasetPublication.dataset),
                joinedload(DatasetPublication.geoserver),
            )
            .where(DatasetPublication.id == publication_id)
        )

    def list_viewer_candidates(self) -> list[DatasetPublication]:
        """Return publications that pass catalog visibility rules.

        Public WMS access is confirmed separately. This query does not call GeoServer.
        """
        rows = self._session.scalars(
            select(DatasetPublication)
            .join(DatasetPublication.dataset)
            .join(Dataset.resource)
            .join(DataResource.source)
            .join(DatasetPublication.geoserver)
            .options(
                joinedload(DatasetPublication.dataset)
                .joinedload(Dataset.resource)
                .joinedload(DataResource.source),
                joinedload(DatasetPublication.geoserver),
            )
            .where(
                Dataset.status == DatasetStatus.ACTIVE.value,
                Dataset.visibility == DatasetVisibility.PUBLIC.value,
                DatasetPublication.is_active.is_(True),
                DatasetPublication.validation_status == ValidationStatus.VALID.value,
                DataResource.is_active.is_(True),
                DataSource.is_active.is_(True),
                GeoserverInstance.is_active.is_(True),
            )
            .order_by(Dataset.name, DatasetPublication.id)
        ).unique()
        return list(rows)

    def list_publications(
        self,
        *,
        query: str | None,
        validation_status: str | None,
        geoserver_id: int | None,
        dataset_id: int | None,
        limit: int,
        offset: int,
    ) -> tuple[list[DatasetPublication], int]:
        statement = select(DatasetPublication).options(
            joinedload(DatasetPublication.dataset),
            joinedload(DatasetPublication.geoserver),
        )
        counted = select(func.count()).select_from(DatasetPublication)
        if dataset_id is not None:
            statement = statement.where(DatasetPublication.dataset_id == dataset_id)
            counted = counted.where(DatasetPublication.dataset_id == dataset_id)
        if geoserver_id is not None:
            statement = statement.where(DatasetPublication.geoserver_id == geoserver_id)
            counted = counted.where(DatasetPublication.geoserver_id == geoserver_id)
        if validation_status is not None:
            statement = statement.where(DatasetPublication.validation_status == validation_status)
            counted = counted.where(DatasetPublication.validation_status == validation_status)
        if query:
            pattern = f"%{_escape_like(query)}%"
            statement = statement.join(DatasetPublication.dataset)
            counted = counted.join(Dataset, Dataset.id == DatasetPublication.dataset_id)
            matched = or_(
                Dataset.code.ilike(pattern, escape="\\"),
                Dataset.name.ilike(pattern, escape="\\"),
                DatasetPublication.layer_name.ilike(pattern, escape="\\"),
                DatasetPublication.workspace_name.ilike(pattern, escape="\\"),
            )
            statement = statement.where(matched)
            counted = counted.where(matched)
        total = self._session.scalar(counted)
        rows = self._session.scalars(
            statement.order_by(DatasetPublication.id).limit(limit).offset(offset)
        ).unique()
        return list(rows), int(total or 0)

    def count_datastore(
        self,
        geoserver_id: int,
        workspace_name: str,
        datastore_name: str,
    ) -> int:
        total = self._session.scalar(
            select(func.count())
            .select_from(DatasetPublication)
            .where(
                DatasetPublication.geoserver_id == geoserver_id,
                DatasetPublication.workspace_name == workspace_name,
                DatasetPublication.datastore_name == datastore_name,
            )
        )
        return int(total or 0)

    def delete(self, publication: DatasetPublication) -> None:
        self._session.delete(publication)
        self._session.commit()

    def find_layer(
        self,
        geoserver_id: int,
        workspace_name: str,
        layer_name: str,
    ) -> DatasetPublication | None:
        return self._session.scalar(
            select(DatasetPublication).where(
                DatasetPublication.geoserver_id == geoserver_id,
                DatasetPublication.workspace_name == workspace_name,
                DatasetPublication.layer_name == layer_name,
            )
        )

    def find_datastore(
        self,
        geoserver_id: int,
        workspace_name: str,
        datastore_name: str,
    ) -> DatasetPublication | None:
        return self._session.scalar(
            select(DatasetPublication)
            .where(
                DatasetPublication.geoserver_id == geoserver_id,
                DatasetPublication.workspace_name == workspace_name,
                DatasetPublication.datastore_name == datastore_name,
            )
            .order_by(DatasetPublication.id)
        )

    def add(self, publication: DatasetPublication) -> DatasetPublication:
        self._session.add(publication)
        self._session.commit()
        self._session.refresh(publication)
        return publication

    def save(self, publication: DatasetPublication) -> DatasetPublication:
        self._session.commit()
        self._session.refresh(publication)
        return publication

    def source_of(self, dataset: Dataset) -> DataSource:
        return dataset.resource.source


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
