"""HTTP discovery and registration of external PostgreSQL relations."""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from ide.core.database import get_db
from ide.core.exceptions import IdeError
from ide.modules.auth.dependencies import require_permission
from ide.modules.auth.identity import AuthenticatedUser, Permission
from ide.modules.data_resources.introspection import PostgresIntrospector
from ide.modules.data_resources.repository import DataResourceRepository
from ide.modules.data_resources.schemas import (
    ColumnResponse,
    DataResourceCreate,
    DataResourcePage,
    DataResourceResponse,
    DataResourceVerification,
    DiscoveredRelationDetail,
    DiscoveredRelationPage,
    DiscoveredRelationResponse,
    ForeignKeyResponse,
    GeometryResponse,
    KeyResponse,
    SchemaPage,
)
from ide.modules.data_resources.service import DataResourceRejected, DataResourceService
from ide.modules.data_sources.destinations import DestinationPolicy
from ide.modules.data_sources.secrets import build_secret_store
from ide.modules.data_sources.service import InternalCatalog

_NAME = r"^[a-z_][a-z0-9_]{0,62}$"
_DISCOVER = require_permission(Permission.DATA_RESOURCES_DISCOVER)
_MANAGE = require_permission(Permission.DATA_RESOURCES_MANAGE)

discovery = APIRouter(prefix="/data-sources", tags=["data-resources"])
router = APIRouter(prefix="/data-resources", tags=["data-resources"])

_ERRORS = {
    "not_found": (404, "not_found", "The data resource does not exist."),
    "source_not_found": (404, "source_not_found", "The data source does not exist."),
    "object_not_found": (404, "object_not_found", "The external relation is not visible."),
    "source_inactive": (409, "source_inactive", "The data source is not active."),
    "resource_conflict": (409, "resource_conflict", "The relation is already registered."),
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
    "destination_not_allowed": (
        422,
        "destination_not_allowed",
        "The database destination is not allowed.",
    ),
    "schema_not_allowed": (422, "schema_not_allowed", "The schema is not allowed."),
    "discovery_forbidden": (
        422,
        "discovery_forbidden",
        "The database role cannot be used for discovery.",
    ),
    "connectivity_failed": (422, "connectivity_failed", "The database could not be reached."),
}


def get_data_resource_service(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
) -> DataResourceService:
    """Build the resource use cases for the current request."""
    settings = request.app.state.settings
    return DataResourceService(
        repository=DataResourceRepository(session),
        policy=DestinationPolicy.from_entries(settings.data_source_allowed_targets),
        secrets=build_secret_store(
            None
            if settings.secret_master_key is None
            else settings.secret_master_key.get_secret_value(),
            settings.secret_store_dir,
        ),
        introspector=PostgresIntrospector(
            timeout_seconds=settings.data_source_connect_timeout_seconds,
            sslmode=settings.data_source_sslmode,
        ),
        catalog=InternalCatalog.from_url(settings.database_url.get_secret_value()),
    )


@discovery.get("/{source_id}/schemas", response_model=SchemaPage, summary="Descubrir esquemas")
def list_schemas(
    source_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_DISCOVER)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> SchemaPage:
    """List allowed schemas visible to the source role. Nothing is registered."""
    items, total = _call(lambda: service.list_schemas(source_id, limit=limit, offset=offset))
    return SchemaPage(items=items, limit=limit, offset=offset, total=total)


@discovery.get(
    "/{source_id}/resources",
    response_model=DiscoveredRelationPage,
    summary="Descubrir relaciones",
)
def list_discovered_relations(
    source_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_DISCOVER)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
    schema_name: Annotated[str | None, Query(pattern=_NAME)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DiscoveredRelationPage:
    """List visible tables and views. Nothing is registered."""
    rows, total = _call(
        lambda: service.list_discovered(
            source_id,
            schema_name=schema_name,
            limit=limit,
            offset=offset,
        )
    )
    return DiscoveredRelationPage(
        items=[
            DiscoveredRelationResponse(
                schema_name=row.schema_name,
                object_name=row.object_name,
                object_type=row.object_type,
            )
            for row in rows
        ],
        limit=limit,
        offset=offset,
        total=total,
    )


@discovery.get(
    "/{source_id}/resources/{schema_name}/{object_name}",
    response_model=DiscoveredRelationDetail,
    summary="Describir una relación",
)
def describe_relation(
    source_id: Annotated[int, Path(ge=1)],
    schema_name: Annotated[str, Path(pattern=_NAME)],
    object_name: Annotated[str, Path(pattern=_NAME)],
    _: Annotated[AuthenticatedUser, Depends(_DISCOVER)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
) -> DiscoveredRelationDetail:
    """Read catalog metadata for one relation without registering it."""
    detail = _call(lambda: service.describe(source_id, schema_name, object_name))
    return DiscoveredRelationDetail(
        schema_name=detail.schema_name,
        object_name=detail.object_name,
        object_type=detail.object_type,
        columns=[
            ColumnResponse(
                name=column.name,
                data_type=column.data_type,
                nullable=column.nullable,
                ordinal=column.ordinal,
            )
            for column in detail.columns
        ],
        primary_key=None
        if detail.primary_key is None
        else KeyResponse(name=detail.primary_key.name, columns=list(detail.primary_key.columns)),
        foreign_keys=[
            ForeignKeyResponse(
                name=key.name,
                columns=list(key.columns),
                referenced_schema=key.referenced_schema,
                referenced_table=key.referenced_table,
                referenced_columns=list(key.referenced_columns),
            )
            for key in detail.foreign_keys
        ],
        geometries=[
            GeometryResponse(
                name=column.name,
                storage=column.storage,
                geometry_type=column.geometry_type,
                srid=column.srid,
                dimensions=column.dimensions,
            )
            for column in detail.geometries
        ],
    )


@router.get("", response_model=DataResourcePage, summary="Listar recursos registrados")
def list_data_resources(
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
    source_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> DataResourcePage:
    """Return registered resources from the internal catalog."""
    rows, total = service.list_registered(source_id=source_id, limit=limit, offset=offset)
    return DataResourcePage(
        items=[DataResourceResponse.model_validate(row) for row in rows],
        limit=limit,
        offset=offset,
        total=total,
    )


@router.post("", response_model=DataResourceResponse, status_code=201, summary="Registrar recurso")
def create_data_resource(
    payload: DataResourceCreate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
) -> DataResourceResponse:
    """Register one existing relation. The new resource stays inactive."""
    return DataResourceResponse.model_validate(_call(lambda: service.register(payload)))


@router.get("/{resource_id}", response_model=DataResourceResponse, summary="Detalle registrado")
def get_data_resource(
    resource_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
) -> DataResourceResponse:
    """Return one registered resource without contacting the external database."""
    return DataResourceResponse.model_validate(_call(lambda: service.get_registered(resource_id)))


@router.post(
    "/{resource_id}/verify",
    response_model=DataResourceVerification,
    summary="Verificar recurso",
)
def verify_data_resource(
    resource_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
) -> DataResourceVerification:
    """Check whether the registered relation is still visible."""
    resource, outcome = _call(lambda: service.verify(resource_id))
    body = DataResourceResponse.model_validate(resource).model_dump()
    return DataResourceVerification(outcome=outcome, **body)


def _call[T](action: Callable[[], T]) -> T:
    try:
        return action()
    except DataResourceRejected as exc:
        status_code, code, message = _ERRORS[exc.code]
        raise IdeError(message, code=code, status_code=status_code) from None
