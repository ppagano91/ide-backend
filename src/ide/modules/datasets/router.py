"""HTTP administration of internal datasets."""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from ide.core.database import get_db
from ide.core.exceptions import IdeError
from ide.modules.auth.dependencies import require_permission
from ide.modules.auth.identity import AuthenticatedUser, Permission
from ide.modules.datasets.repository import DatasetRepository
from ide.modules.datasets.schemas import (
    DatasetCreate,
    DatasetLinkedResources,
    DatasetPage,
    DatasetResourcePage,
    DatasetResponse,
    DatasetStatusUpdate,
    DatasetUpdate,
)
from ide.modules.datasets.service import DatasetRejected, DatasetService
from ide.modules.states import DatasetStatus

router = APIRouter(prefix="/datasets", tags=["datasets"])

_MANAGE = require_permission(Permission.DATASETS_MANAGE)
_ERRORS = {
    "not_found": (404, "not_found", "The dataset does not exist."),
    "resource_not_found": (404, "resource_not_found", "The data resource does not exist."),
    "dataset_code_conflict": (
        409,
        "dataset_code_conflict",
        "A dataset with this code already exists.",
    ),
    "dataset_resource_conflict": (
        409,
        "dataset_resource_conflict",
        "The resource already has a dataset.",
    ),
    "dataset_link_locked": (
        409,
        "dataset_link_locked",
        "The dataset has a publication or metadata link.",
    ),
    "dataset_status_empty": (
        422,
        "dataset_status_empty",
        "The status change must include status or visibility.",
    ),
    "publication_exposed": (
        409,
        "publication_exposed",
        "The dataset still has a GeoServer publication.",
    ),
}


def get_dataset_service(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
) -> DatasetService:
    """Build the dataset use cases for the current request."""
    del request
    return DatasetService(DatasetRepository(session))


@router.get("", response_model=DatasetPage, summary="Listar datasets")
def list_datasets(
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DatasetService, Depends(get_dataset_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    status: Annotated[DatasetStatus | None, Query()] = None,
    q: Annotated[str | None, Query(max_length=128)] = None,
) -> DatasetPage:
    """Return one page of datasets from the internal catalog."""
    query = None if q is None or q.strip() == "" else q.strip()
    return service.list_datasets(
        status=None if status is None else status.value,
        query=query,
        limit=limit,
        offset=offset,
    )


@router.post("", response_model=DatasetResponse, status_code=201, summary="Crear dataset")
def create_dataset(
    payload: DatasetCreate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DatasetService, Depends(get_dataset_service)],
) -> DatasetResponse:
    """Create an inactive private dataset for one registered resource."""
    return _call(lambda: service.create(payload))


@router.get("/resources", response_model=DatasetResourcePage, summary="Recursos asociables")
def list_dataset_resources(
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DatasetService, Depends(get_dataset_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DatasetResourcePage:
    """List registered resources and whether each one already has a dataset."""
    return service.list_resources(limit=limit, offset=offset)


@router.get("/{dataset_id}", response_model=DatasetResponse, summary="Detalle de dataset")
def get_dataset(
    dataset_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DatasetService, Depends(get_dataset_service)],
) -> DatasetResponse:
    """Return one dataset. A missing external source does not hide the dataset."""
    return _call(lambda: service.get(dataset_id))


@router.patch("/{dataset_id}", response_model=DatasetResponse, summary="Actualizar dataset")
def update_dataset(
    dataset_id: Annotated[int, Path(ge=1)],
    payload: DatasetUpdate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DatasetService, Depends(get_dataset_service)],
) -> DatasetResponse:
    """Change descriptive fields or the associated resource."""
    return _call(lambda: service.update(dataset_id, payload))


@router.patch(
    "/{dataset_id}/status",
    response_model=DatasetResponse,
    summary="Estado del dataset",
)
def update_dataset_status(
    dataset_id: Annotated[int, Path(ge=1)],
    payload: DatasetStatusUpdate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DatasetService, Depends(get_dataset_service)],
) -> DatasetResponse:
    """Change administrative status or visibility without publishing."""
    return _call(lambda: service.update_status(dataset_id, payload))


@router.get(
    "/{dataset_id}/resources",
    response_model=DatasetLinkedResources,
    summary="Recursos del dataset",
)
def list_linked_resources(
    dataset_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DatasetService, Depends(get_dataset_service)],
) -> DatasetLinkedResources:
    """Return the registered resource associated with the dataset."""
    return _call(lambda: service.linked_resources(dataset_id))


def _call[T](action: Callable[[], T]) -> T:
    try:
        return action()
    except DatasetRejected as exc:
        status_code, code, message = _ERRORS[exc.code]
        raise IdeError(message, code=code, status_code=status_code) from None
