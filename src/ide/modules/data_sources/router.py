"""HTTP administration of external PostgreSQL connections."""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request, Response
from sqlalchemy.orm import Session

from ide.core.database import get_db
from ide.core.exceptions import IdeError
from ide.modules.auth.dependencies import require_permission
from ide.modules.auth.identity import AuthenticatedUser, Permission
from ide.modules.data_sources.connectivity import PostgresConnectivity
from ide.modules.data_sources.destinations import DestinationPolicy
from ide.modules.data_sources.repository import DataSourceRepository
from ide.modules.data_sources.schemas import (
    ConnectivityResponse,
    DataSourceCreate,
    DataSourcePage,
    DataSourceResponse,
    DataSourceStatusUpdate,
    DataSourceUpdate,
)
from ide.modules.data_sources.secrets import EnvSecretResolver
from ide.modules.data_sources.service import DataSourceRejected, DataSourceService, InternalCatalog

router = APIRouter(prefix="/data-sources", tags=["data-sources"])

_MANAGE = require_permission(Permission.DATA_SOURCES_MANAGE)
_ERRORS = {
    "not_found": (404, "not_found", "The data source does not exist."),
    "name_conflict": (409, "name_conflict", "A data source with this name already exists."),
    "source_in_use": (409, "source_in_use", "The data source has registered resources."),
    "destination_not_allowed": (
        422,
        "destination_not_allowed",
        "The database destination is not allowed.",
    ),
    "internal_catalog_forbidden": (
        422,
        "internal_catalog_forbidden",
        "The internal IDE database cannot be registered as a data source.",
    ),
    "credential_unavailable": (
        409,
        "credential_unavailable",
        "The credential reference cannot be resolved.",
    ),
    "connectivity_failed": (422, "connectivity_failed", "The database could not be reached."),
}


def get_data_source_service(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
) -> DataSourceService:
    """Build the data source use cases for the current request."""
    settings = request.app.state.settings
    return DataSourceService(
        repository=DataSourceRepository(session),
        policy=DestinationPolicy.from_entries(settings.data_source_allowed_targets),
        secrets=EnvSecretResolver(),
        connectivity=PostgresConnectivity(
            timeout_seconds=settings.data_source_connect_timeout_seconds,
            sslmode=settings.data_source_sslmode,
        ),
        catalog=InternalCatalog.from_url(settings.database_url.get_secret_value()),
    )


@router.get("", response_model=DataSourcePage, summary="Listar conexiones")
def list_data_sources(
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataSourceService, Depends(get_data_source_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DataSourcePage:
    """Return one page of registered connections."""
    rows, total = service.list_sources(limit=limit, offset=offset)
    return DataSourcePage(
        items=[DataSourceResponse.model_validate(row) for row in rows],
        limit=limit,
        offset=offset,
        total=total,
    )


@router.post("", response_model=DataSourceResponse, status_code=201, summary="Registrar conexión")
def create_data_source(
    payload: DataSourceCreate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataSourceService, Depends(get_data_source_service)],
) -> DataSourceResponse:
    """Store connection metadata. The new connection stays inactive."""
    return DataSourceResponse.model_validate(_call(lambda: service.create(payload)))


@router.get("/{source_id}", response_model=DataSourceResponse, summary="Detalle de conexión")
def get_data_source(
    source_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataSourceService, Depends(get_data_source_service)],
) -> DataSourceResponse:
    """Return one registered connection."""
    return DataSourceResponse.model_validate(_call(lambda: service.get(source_id)))


@router.patch("/{source_id}", response_model=DataSourceResponse, summary="Actualizar conexión")
def update_data_source(
    source_id: Annotated[int, Path(ge=1)],
    payload: DataSourceUpdate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataSourceService, Depends(get_data_source_service)],
) -> DataSourceResponse:
    """Change metadata. A connection change deactivates an active source."""
    return DataSourceResponse.model_validate(_call(lambda: service.update(source_id, payload)))


@router.post(
    "/{source_id}/verify",
    response_model=ConnectivityResponse,
    summary="Verificar conectividad",
)
def verify_data_source(
    source_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataSourceService, Depends(get_data_source_service)],
) -> ConnectivityResponse:
    """Check the external database without changing its data or activating it."""
    report = _call(lambda: service.verify(source_id))
    return ConnectivityResponse(
        reachable=True,
        server_version=report.server_version,
        postgis_available=report.postgis_available,
    )


@router.patch(
    "/{source_id}/status",
    response_model=DataSourceResponse,
    summary="Habilitar o deshabilitar",
)
def update_data_source_status(
    source_id: Annotated[int, Path(ge=1)],
    payload: DataSourceStatusUpdate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataSourceService, Depends(get_data_source_service)],
) -> DataSourceResponse:
    """Enable only after destination, credential, and connectivity checks."""
    source = _call(lambda: service.set_active(source_id, is_active=payload.is_active))
    return DataSourceResponse.model_validate(source)


@router.delete("/{source_id}", status_code=204, summary="Eliminar conexión")
def delete_data_source(
    source_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataSourceService, Depends(get_data_source_service)],
) -> Response:
    """Delete a connection that has no registered resources."""
    _call(lambda: service.delete(source_id))
    return Response(status_code=204)


def _call[T](action: Callable[[], T]) -> T:
    try:
        return action()
    except DataSourceRejected as exc:
        status_code, code, message = _ERRORS[exc.code]
        raise IdeError(message, code=code, status_code=status_code) from None
