"""HTTP discovery and registration of external PostgreSQL relations."""

from collections.abc import Callable
from json import JSONDecodeError, loads
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from pydantic import ValidationError
from sqlalchemy.orm import Session

from ide.core.database import get_db
from ide.core.exceptions import IdeError
from ide.modules.auth.dependencies import require_permission
from ide.modules.auth.identity import AuthenticatedUser, Permission
from ide.modules.data_resources.introspection import PostgresIntrospector
from ide.modules.data_resources.records import PostgresRecordReader
from ide.modules.data_resources.repository import DataResourceRepository
from ide.modules.data_resources.schemas import (
    ColumnConfigPatch,
    ColumnConfigUpdate,
    ColumnResponse,
    DataResourceCreate,
    DataResourcePage,
    DataResourceResponse,
    DataResourceVerification,
    DiscoveredRelationDetail,
    DiscoveredRelationPage,
    DiscoveredRelationResponse,
    DisplaySridUpdate,
    ForeignKeyResponse,
    GeometryResponse,
    KeyResponse,
    QueryableResourcePage,
    QueryableResourceResponse,
    RecordCell,
    RecordColumnView,
    RecordFilter,
    RecordItem,
    RecordPage,
    ResourceColumnPage,
    ResourceColumnResponse,
    ResourceStatusUpdate,
    SchemaPage,
)
from ide.modules.data_resources.service import (
    DataResourceRejected,
    DataResourceService,
    PresentedColumn,
    QueryableResource,
    RecordListing,
)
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
    "publication_exposed": (
        409,
        "publication_exposed",
        "The resource still has a GeoServer publication.",
    ),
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
    "column_not_found": (404, "column_not_found", "The column does not exist on the relation."),
    "primary_geometry_conflict": (
        409,
        "primary_geometry_conflict",
        "Another column is already the primary geometry.",
    ),
    "geometry_not_spatial": (
        422,
        "geometry_not_spatial",
        "Only a geometry or geography column can be the primary geometry.",
    ),
    "column_not_editable": (
        422,
        "column_not_editable",
        "The column cannot be marked editable.",
    ),
    "display_names_invalid": (
        422,
        "display_names_invalid",
        "Display names must contain between 1 and 8 labels.",
    ),
    "srid_not_found": (
        422,
        "srid_not_found",
        "The display SRID is not available in PostGIS.",
    ),
    "srid_unavailable": (
        422,
        "srid_unavailable",
        "PostGIS spatial references are not available.",
    ),
    "resource_inactive": (409, "resource_inactive", "The data resource is not active."),
    "resource_not_valid": (409, "resource_not_valid", "The data resource failed validation."),
    "unstable_order": (
        422,
        "unstable_order",
        "Select a sort column. The relation has no unique key for stable pagination.",
    ),
    "sort_not_allowed": (422, "sort_not_allowed", "The column cannot be used for sorting."),
    "filter_not_allowed": (422, "filter_not_allowed", "The filter is not valid for this column."),
    "geometry_unavailable": (
        422,
        "geometry_unavailable",
        "Geometry cannot be read as GeoJSON.",
    ),
    "query_timeout": (422, "query_timeout", "The record query timed out."),
    "record_read_failed": (422, "record_read_failed", "The records could not be read."),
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
        records=PostgresRecordReader(
            timeout_seconds=settings.data_source_connect_timeout_seconds,
            sslmode=settings.data_source_sslmode,
        ),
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


@router.get(
    "/queryable",
    response_model=QueryableResourcePage,
    summary="Listar recursos consultables",
)
def list_queryable_resources(
    _: Annotated[AuthenticatedUser, Depends(_DISCOVER)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
    source_id: Annotated[int | None, Query(ge=1)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> QueryableResourcePage:
    """Return registered resources a reader can identify. Credentials stay hidden."""
    rows, total = service.list_queryable(source_id=source_id, limit=limit, offset=offset)
    return QueryableResourcePage(
        items=[_queryable_response(row) for row in rows],
        limit=limit,
        offset=offset,
        total=total,
    )


@router.get(
    "/queryable/{resource_id}",
    response_model=QueryableResourceResponse,
    summary="Detalle consultable",
)
def get_queryable_resource(
    resource_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_DISCOVER)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
) -> QueryableResourceResponse:
    """Return one registered resource without connection secrets."""
    return _queryable_response(_call(lambda: service.get_queryable(resource_id)))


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


@router.get(
    "/{resource_id}/columns",
    response_model=ResourceColumnPage,
    summary="Consultar columnas",
)
def list_resource_columns(
    resource_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_DISCOVER)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
) -> ResourceColumnPage:
    """Read live column metadata and any stored presentation preferences."""
    listing = _call(lambda: service.list_columns(resource_id))
    return ResourceColumnPage(
        resource_id=listing.resource.id,
        object_type=listing.object_type,
        display_srid=listing.resource.display_srid,
        columns=[_column_response(column) for column in listing.columns],
    )


@router.put(
    "/{resource_id}/columns/{column_name}/config",
    response_model=ResourceColumnResponse,
    summary="Configurar columna",
)
def configure_resource_column(
    resource_id: Annotated[int, Path(ge=1)],
    column_name: Annotated[str, Path(pattern=_NAME)],
    payload: ColumnConfigUpdate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
) -> ResourceColumnResponse:
    """Store presentation preferences. The external column is not altered."""
    column = _call(lambda: service.configure_column(resource_id, column_name, payload))
    return _column_response(column)


@router.patch(
    "/{resource_id}/columns/{column_name}/config",
    response_model=ResourceColumnResponse,
    summary="Actualizar configuración de columna",
)
def patch_resource_column(
    resource_id: Annotated[int, Path(ge=1)],
    column_name: Annotated[str, Path(pattern=_NAME)],
    payload: ColumnConfigPatch,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
) -> ResourceColumnResponse:
    """Change the supplied preferences and keep every omitted property."""
    column = _call(lambda: service.patch_column(resource_id, column_name, payload))
    return _column_response(column)


@router.patch(
    "/{resource_id}/display-srid",
    response_model=DataResourceResponse,
    summary="Configurar SRID de visualización",
)
def update_display_srid(
    resource_id: Annotated[int, Path(ge=1)],
    payload: DisplaySridUpdate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
) -> DataResourceResponse:
    """Store a display SRID. Source geometry SRIDs stay unchanged."""
    resource = _call(lambda: service.set_display_srid(resource_id, payload.display_srid))
    return DataResourceResponse.model_validate(resource)


@router.patch(
    "/{resource_id}/status",
    response_model=DataResourceResponse,
    summary="Activar o desactivar recurso",
)
def update_resource_status(
    resource_id: Annotated[int, Path(ge=1)],
    payload: ResourceStatusUpdate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
) -> DataResourceResponse:
    """Enable only after verification. Disabling keeps the stored configuration."""
    resource = _call(lambda: service.set_resource_active(resource_id, is_active=payload.is_active))
    return DataResourceResponse.model_validate(resource)


@router.get(
    "/{resource_id}/records",
    response_model=RecordPage,
    summary="Consultar registros",
)
def list_resource_records(
    resource_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_DISCOVER)],
    service: Annotated[DataResourceService, Depends(get_data_resource_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    sort_by: Annotated[
        str | None,
        Query(pattern=_NAME, description="Visible or hidden column used as the first sort key."),
    ] = None,
    sort_order: Annotated[str, Query(pattern="^(?:asc|desc)$")] = "asc",
    filters: Annotated[
        str | None,
        Query(
            description=(
                "JSON array combined with AND. Each item has column, operator and value. "
                "Operators: eq, ne, gt, gte, lt, lte, is_null, contains."
            ),
            examples=['[{"column":"name","operator":"contains","value":"Parque"}]'],
        ),
    ] = None,
) -> RecordPage:
    """Read one page. The client cannot choose the schema or the table."""
    listing = _call(
        lambda: service.list_records(
            resource_id,
            limit=limit,
            offset=offset,
            sort_by=sort_by,
            sort_order=sort_order,
            filters=_filters(filters),
        )
    )
    return _record_page(listing)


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


def _filters(raw: str | None) -> tuple[RecordFilter, ...]:
    if raw is None or raw == "":
        return ()
    try:
        payload = loads(raw)
    except JSONDecodeError as exc:
        raise IdeError(
            "The filters parameter is not valid JSON.",
            code="validation_error",
            status_code=422,
        ) from exc
    if not isinstance(payload, list):
        raise IdeError(
            "Filters must be a JSON array.",
            code="validation_error",
            status_code=422,
        )
    parsed: list[RecordFilter] = []
    for item in payload:
        try:
            parsed.append(RecordFilter.model_validate(item))
        except ValidationError as exc:
            raise IdeError(
                "The filter is not valid.",
                code="validation_error",
                status_code=422,
            ) from exc
    return tuple(parsed)


def _record_page(listing: RecordListing) -> RecordPage:
    return RecordPage(
        items=[
            RecordItem(values=[RecordCell(column=name, value=value) for name, value in row.values])
            for row in listing.items
        ],
        columns=[
            RecordColumnView(
                name=column.name,
                ordinal=column.ordinal,
                display_order=column.display_order,
                display_names=column.display_names,
                is_primary_geometry=column.is_primary_geometry,
                geometry_srid=column.geometry_srid,
            )
            for column in listing.columns
        ],
        limit=listing.limit,
        offset=listing.offset,
        total=listing.total,
        pagination_stable=listing.pagination_stable,
    )


def _queryable_response(resource: QueryableResource) -> QueryableResourceResponse:
    return QueryableResourceResponse(
        id=resource.id,
        schema_name=resource.schema_name,
        object_name=resource.object_name,
        object_type=resource.object_type,
        source_name=resource.source_name,
        is_active=resource.is_active,
        available=resource.available,
    )


def _column_response(column: PresentedColumn) -> ResourceColumnResponse:
    geometry = column.geometry
    return ResourceColumnResponse(
        name=column.fact.name,
        data_type=column.fact.data_type,
        ordinal=column.fact.ordinal,
        nullable=column.fact.nullable,
        default_value=column.fact.default_value,
        generated=column.fact.generated,
        identity=column.fact.identity,
        in_primary_key=column.in_primary_key,
        in_foreign_key=column.in_foreign_key,
        geometry=None
        if geometry is None
        else GeometryResponse(
            name=geometry.name,
            storage=geometry.storage,
            geometry_type=geometry.geometry_type,
            srid=geometry.srid,
            dimensions=geometry.dimensions,
        ),
        display_names=column.display_names,
        display_order=column.display_order,
        is_visible=column.is_visible,
        is_editable=column.is_editable,
        is_required=column.is_required,
        is_primary_geometry=column.is_primary_geometry,
        structurally_editable=column.structurally_editable,
        configured=column.configured,
    )


def _call[T](action: Callable[[], T]) -> T:
    try:
        return action()
    except DataResourceRejected as exc:
        status_code, code, message = _ERRORS[exc.code]
        raise IdeError(message, code=code, status_code=status_code) from None
