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
    DataSourceCredentialReplace,
    DataSourcePage,
    DataSourceResponse,
    DataSourceSchemaPage,
    DataSourceSchemaResponse,
    DataSourceSchemaUpdate,
    DataSourceStatusUpdate,
    DataSourceUpdate,
)
from ide.modules.data_sources.secrets import build_secret_store
from ide.modules.data_sources.service import DataSourceRejected, DataSourceService, InternalCatalog

router = APIRouter(prefix="/data-sources", tags=["data-sources"])

_MANAGE = require_permission(Permission.DATA_SOURCES_MANAGE)
_ERRORS = {
    "not_found": (404, "not_found", "The data source does not exist."),
    "name_conflict": (409, "name_conflict", "A data source with this name already exists."),
    "source_in_use": (409, "source_in_use", "The data source has registered resources."),
    "publication_exposed": (
        409,
        "publication_exposed",
        "The data source still has a GeoServer publication.",
    ),
    "destination_not_allowed": (
        422,
        "destination_not_allowed",
        "The database destination is not allowed.",
    ),
    "catalog_role_forbidden": (
        422,
        "catalog_role_forbidden",
        "The database role can access the internal catalog or is not restricted.",
    ),
    "credential_unavailable": (
        409,
        "credential_unavailable",
        "The credential reference cannot be resolved.",
    ),
    "master_key_unavailable": (
        409,
        "master_key_unavailable",
        "The local secret store is not configured.",
    ),
    "master_key_invalid": (
        409,
        "master_key_invalid",
        "The local secret cannot be opened.",
    ),
    "schema_not_allowed": (422, "schema_not_allowed", "The schema name is not allowed."),
    "schema_not_found": (404, "schema_not_found", "The schema is not configured for this source."),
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
        secrets=build_secret_store(
            None
            if settings.secret_master_key is None
            else settings.secret_master_key.get_secret_value(),
            settings.secret_store_dir,
        ),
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


@router.post(
    "/{source_id}/credential",
    response_model=DataSourceResponse,
    summary="Reemplazar credencial",
)
def replace_data_source_credential(
    source_id: Annotated[int, Path(ge=1)],
    payload: DataSourceCredentialReplace,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataSourceService, Depends(get_data_source_service)],
) -> DataSourceResponse:
    """Store a new secret and leave the connection inactive until it is checked again."""
    source = _call(
        lambda: service.replace_credential(source_id, payload.password.get_secret_value())
    )
    return DataSourceResponse.model_validate(source)


@router.get(
    "/{source_id}/authorized-schemas",
    response_model=DataSourceSchemaPage,
    summary="Listar esquemas autorizados",
)
def list_authorized_schemas(
    source_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataSourceService, Depends(get_data_source_service)],
) -> DataSourceSchemaPage:
    """Return the schemas configured for one source."""
    rows = _call(lambda: service.list_source_schemas(source_id))
    return DataSourceSchemaPage(
        items=[DataSourceSchemaResponse.model_validate(row) for row in rows]
    )


@router.put(
    "/{source_id}/authorized-schemas/{schema_name}",
    response_model=DataSourceSchemaResponse,
    summary="Habilitar o deshabilitar esquema",
)
def set_authorized_schema(
    source_id: Annotated[int, Path(ge=1)],
    schema_name: Annotated[str, Path(pattern=r"^[a-z_][a-z0-9_]{0,62}$")],
    payload: DataSourceSchemaUpdate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataSourceService, Depends(get_data_source_service)],
) -> DataSourceSchemaResponse:
    """Record a schema for this source. PostgreSQL privileges are not granted."""
    row = _call(
        lambda: service.set_schema(
            source_id,
            schema_name,
            is_enabled=payload.is_enabled,
        )
    )
    return DataSourceSchemaResponse.model_validate(row)


@router.delete(
    "/{source_id}/authorized-schemas/{schema_name}",
    status_code=204,
    summary="Quitar esquema autorizado",
)
def delete_authorized_schema(
    source_id: Annotated[int, Path(ge=1)],
    schema_name: Annotated[str, Path(pattern=r"^[a-z_][a-z0-9_]{0,62}$")],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataSourceService, Depends(get_data_source_service)],
) -> Response:
    """Remove a schema from this source. PostgreSQL privileges are left unchanged."""
    _call(lambda: service.delete_schema(source_id, schema_name))
    return Response(status_code=204)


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
