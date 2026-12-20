"""Persistence for dataset publications and the catalog rows they depend on."""

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from ide.modules.data_resources.models import DataResource
from ide.modules.data_sources.models import DataSource, DataSourceSchema
from ide.modules.datasets.models import Dataset
from ide.modules.geoserver.models import DatasetPublication, GeoserverInstance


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
        return self._session.get(DatasetPublication, publication_id)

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
