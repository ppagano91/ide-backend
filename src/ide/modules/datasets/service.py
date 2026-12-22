"""Dataset use cases. They do not open an external database."""

from ide.modules.data_resources.models import DataResource
from ide.modules.datasets.models import Dataset
from ide.modules.datasets.repository import DatasetRepository
from ide.modules.datasets.schemas import (
    DatasetCreate,
    DatasetLinkedResources,
    DatasetPage,
    DatasetResourceChoice,
    DatasetResourcePage,
    DatasetResourceResponse,
    DatasetResponse,
    DatasetStatusUpdate,
    DatasetUpdate,
)
from ide.modules.states import DatasetStatus, DatasetVisibility


class DatasetRejected(Exception):
    """A dataset operation that the catalog rejected."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class DatasetService:
    """Create and maintain dataset identity without publishing it."""

    def __init__(self, repository: DatasetRepository) -> None:
        self._repository = repository

    def list_datasets(
        self,
        *,
        status: str | None,
        query: str | None,
        limit: int,
        offset: int,
    ) -> DatasetPage:
        rows, total = self._repository.list_datasets(
            status=status,
            query=query,
            limit=limit,
            offset=offset,
        )
        return DatasetPage(
            items=[_dataset_response(row) for row in rows],
            limit=limit,
            offset=offset,
            total=total,
        )

    def get(self, dataset_id: int) -> DatasetResponse:
        return _dataset_response(self._require(dataset_id))

    def linked_resources(self, dataset_id: int) -> DatasetLinkedResources:
        dataset = self._require(dataset_id)
        return DatasetLinkedResources(items=[_resource_response(dataset.resource)])

    def list_resources(self, *, limit: int, offset: int) -> DatasetResourcePage:
        rows, total = self._repository.list_resources(limit=limit, offset=offset)
        return DatasetResourcePage(
            items=[_resource_choice(row) for row in rows],
            limit=limit,
            offset=offset,
            total=total,
        )

    def create(self, payload: DatasetCreate) -> DatasetResponse:
        resource = self._repository.get_resource(payload.resource_id)
        if resource is None:
            raise DatasetRejected("resource_not_found")
        if self._repository.find_code(payload.code) is not None:
            raise DatasetRejected("dataset_code_conflict")
        if self._repository.find_resource_dataset(payload.resource_id) is not None:
            raise DatasetRejected("dataset_resource_conflict")
        dataset = Dataset(
            resource_id=payload.resource_id,
            code=payload.code,
            name=payload.name,
            description=payload.description,
            status=DatasetStatus.INACTIVE.value,
            visibility=DatasetVisibility.PRIVATE.value,
        )
        return _dataset_response(self._repository.add(dataset))

    def update(self, dataset_id: int, payload: DatasetUpdate) -> DatasetResponse:
        dataset = self._require(dataset_id)
        changes = payload.model_dump(exclude_unset=True)
        if "code" in changes and changes["code"] != dataset.code:
            existing = self._repository.find_code(changes["code"])
            if existing is not None:
                raise DatasetRejected("dataset_code_conflict")
            dataset.code = changes["code"]
        if "name" in changes:
            dataset.name = changes["name"]
        if "description" in changes:
            dataset.description = changes["description"]
        if "resource_id" in changes and changes["resource_id"] != dataset.resource_id:
            self._replace_resource(dataset, changes["resource_id"])
        return _dataset_response(self._repository.save(dataset))

    def update_status(self, dataset_id: int, payload: DatasetStatusUpdate) -> DatasetResponse:
        dataset = self._require(dataset_id)
        changes = payload.model_dump(exclude_unset=True)
        if not changes:
            raise DatasetRejected("dataset_status_empty")
        hides_publication = (
            payload.status == DatasetStatus.INACTIVE
            or payload.visibility == DatasetVisibility.PRIVATE
        )
        if hides_publication and self._repository.has_publication(dataset.id):
            raise DatasetRejected("publication_exposed")
        if payload.status is not None:
            dataset.status = payload.status.value
        if payload.visibility is not None:
            dataset.visibility = payload.visibility.value
        return _dataset_response(self._repository.save(dataset))

    def _replace_resource(self, dataset: Dataset, resource_id: int) -> None:
        resource = self._repository.get_resource(resource_id)
        if resource is None:
            raise DatasetRejected("resource_not_found")
        taken = self._repository.find_resource_dataset(resource_id)
        if taken is not None:
            raise DatasetRejected("dataset_resource_conflict")
        if self._repository.has_external_links(dataset.id):
            raise DatasetRejected("dataset_link_locked")
        dataset.resource_id = resource_id

    def _require(self, dataset_id: int) -> Dataset:
        dataset = self._repository.get(dataset_id)
        if dataset is None:
            raise DatasetRejected("not_found")
        return dataset


def _dataset_response(dataset: Dataset) -> DatasetResponse:
    return DatasetResponse(
        id=dataset.id,
        resource_id=dataset.resource_id,
        code=dataset.code,
        name=dataset.name,
        description=dataset.description,
        status=dataset.status,
        visibility=dataset.visibility,
        created_at=dataset.created_at,
        updated_at=dataset.updated_at,
        resource=_resource_response(dataset.resource),
    )


def _resource_response(resource: DataResource) -> DatasetResourceResponse:
    return DatasetResourceResponse(
        id=resource.id,
        source_id=resource.source_id,
        schema_name=resource.schema_name,
        object_name=resource.object_name,
        object_type=resource.object_type,
        is_active=resource.is_active,
        validation_status=resource.validation_status,
        source_is_active=resource.source.is_active,
    )


def _resource_choice(resource: DataResource) -> DatasetResourceChoice:
    summary = _resource_response(resource)
    dataset_id = None if resource.dataset is None else resource.dataset.id
    return DatasetResourceChoice(**summary.model_dump(), dataset_id=dataset_id)
