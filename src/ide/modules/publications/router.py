"""HTTP publication of datasets to GeoServer."""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from ide.core.database import get_db
from ide.core.exceptions import IdeError
from ide.modules.auth.dependencies import require_permission
from ide.modules.auth.identity import AuthenticatedUser, Permission
from ide.modules.data_resources.introspection import PostgresIntrospector
from ide.modules.data_sources.destinations import DestinationPolicy
from ide.modules.data_sources.secrets import build_secret_store
from ide.modules.data_sources.service import InternalCatalog
from ide.modules.geoserver.client import HttpxGeoserverClient
from ide.modules.publications.geometry import CatalogGeometryInspector
from ide.modules.publications.repository import PublicationRepository
from ide.modules.publications.schemas import (
    LayerInspection,
    LayerPage,
    PublicationCreate,
    PublicationLink,
    PublicationPage,
    PublicationResponse,
    PublicationServices,
    PublicationTarget,
    PublicationTargetPage,
    WorkspacePage,
)
from ide.modules.publications.service import PublicationRejected, PublicationService

router = APIRouter(prefix="/publications", tags=["publications"])

_MANAGE = require_permission(Permission.PUBLICATIONS_MANAGE)
_ERRORS = {
    "not_found": (404, "not_found", "The dataset does not exist."),
    "publication_not_found": (404, "publication_not_found", "The publication does not exist."),
    "geoserver_not_found": (404, "geoserver_not_found", "The GeoServer instance does not exist."),
    "workspace_not_found": (404, "workspace_not_found", "The workspace does not exist."),
    "dataset_inactive": (422, "dataset_inactive", "The dataset is not active."),
    "dataset_private": (422, "dataset_private", "The dataset is not public."),
    "resource_not_valid": (422, "resource_not_valid", "The resource is not active and valid."),
    "source_inactive": (422, "source_inactive", "The data source is not active."),
    "schema_not_allowed": (422, "schema_not_allowed", "The schema is not authorized."),
    "geometry_missing": (422, "geometry_missing", "The resource has no publishable geometry."),
    "geometry_ambiguous": (
        422,
        "geometry_ambiguous",
        "The resource has more than one geometry and no primary geometry.",
    ),
    "srid_invalid": (422, "srid_invalid", "The native SRID is missing or not defined."),
    "srid_unavailable": (422, "srid_unavailable", "The spatial catalog is not available."),
    "destination_not_allowed": (
        422,
        "destination_not_allowed",
        "The publication destination is not allowed.",
    ),
    "publication_name_invalid": (
        422,
        "publication_name_invalid",
        "The remote name is not valid.",
    ),
    "publication_exists": (409, "publication_exists", "The dataset is already published."),
    "datastore_conflict": (
        409,
        "datastore_conflict",
        "The datastore exists with a different configuration.",
    ),
    "layer_conflict": (409, "layer_conflict", "The layer name is already used."),
    "layer_missing": (422, "layer_missing", "The published layer is not available."),
    "layer_not_postgis": (
        422,
        "layer_not_postgis",
        "The layer is not a PostGIS feature type.",
    ),
    "layer_origin_mismatch": (
        422,
        "layer_origin_mismatch",
        "The layer does not match the registered resource.",
    ),
    "srid_mismatch": (422, "srid_mismatch", "The layer SRID does not match the resource."),
    "publication_not_ready": (409, "publication_not_ready", "The publication is not complete."),
    "publication_status_invalid": (
        422,
        "publication_status_invalid",
        "The publication status filter is not valid.",
    ),
    "datastore_missing": (422, "datastore_missing", "The published datastore is not available."),
    "publication_inconsistent": (
        422,
        "publication_inconsistent",
        "The published layer does not match the recorded configuration.",
    ),
    "publication_managed": (
        409,
        "publication_managed",
        "A layer created by the IDE must be unpublished.",
    ),
    "publication_not_managed": (
        409,
        "publication_not_managed",
        "A linked layer cannot be unpublished.",
    ),
    "publication_identity_unconfirmed": (
        409,
        "publication_identity_unconfirmed",
        "The remote layer identity could not be confirmed.",
    ),
    "unpublish_incomplete": (
        409,
        "unpublish_incomplete",
        "The unpublish operation did not finish.",
    ),
    "publication_failed": (422, "publication_failed", "The publication did not complete."),
    "compensation_failed": (
        422,
        "compensation_failed",
        "The publication did not complete and a created resource could not be removed.",
    ),
    "geoserver_unavailable": (
        422,
        "geoserver_unavailable",
        "The GeoServer instance is not available.",
    ),
    "connectivity_failed": (422, "connectivity_failed", "The database could not be reached."),
    "authentication_failed": (
        422,
        "authentication_failed",
        "The GeoServer credentials were rejected.",
    ),
    "geoserver_timeout": (
        422,
        "geoserver_timeout",
        "The GeoServer instance did not answer in time.",
    ),
    "redirect_not_allowed": (
        422,
        "redirect_not_allowed",
        "The GeoServer instance returned a redirect that was not followed.",
    ),
    "geoserver_unexpected": (
        422,
        "geoserver_unexpected",
        "The GeoServer instance returned an unexpected catalog response.",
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
    "master_key_invalid": (409, "master_key_invalid", "The local secret cannot be opened."),
}


def get_publication_service(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
) -> PublicationService:
    """Build the publication use cases for the current request."""
    settings = request.app.state.settings
    catalog = InternalCatalog.from_url(settings.database_url.get_secret_value())
    return PublicationService(
        repository=PublicationRepository(session),
        geoserver_policy=DestinationPolicy.from_entries(settings.geoserver_allowed_targets),
        source_policy=DestinationPolicy.from_entries(settings.data_source_allowed_targets),
        secrets=build_secret_store(
            None
            if settings.secret_master_key is None
            else settings.secret_master_key.get_secret_value(),
            settings.secret_store_dir,
        ),
        client=HttpxGeoserverClient(settings.geoserver_http_timeout_seconds),
        geometry=CatalogGeometryInspector(
            PostgresIntrospector(
                timeout_seconds=settings.data_source_connect_timeout_seconds,
                sslmode=settings.data_source_sslmode,
            )
        ),
        catalog_role=catalog.role_name,
    )


@router.get("/targets", response_model=PublicationTargetPage, summary="Destinos de publicación")
def list_publication_targets(
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> PublicationTargetPage:
    """Return active and verified GeoServer instances."""
    return PublicationTargetPage(
        items=[
            PublicationTarget(id=row.id, name=row.name, base_url=row.base_url)
            for row in service.list_targets()
        ]
    )


@router.get(
    "/targets/{instance_id}/workspaces",
    response_model=WorkspacePage,
    summary="Workspaces del destino",
)
def list_publication_workspaces(
    instance_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> WorkspacePage:
    """Return existing workspaces. This route does not create them."""
    return WorkspacePage(items=_call(lambda: service.list_workspaces(instance_id)))


@router.get(
    "/targets/{instance_id}/layers",
    response_model=LayerPage,
    summary="Capas existentes",
)
def list_existing_layers(
    instance_id: Annotated[int, Path(ge=1)],
    workspace: Annotated[str, Query(min_length=1, max_length=256)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> LayerPage:
    """Return existing vector layers. This route does not change GeoServer."""
    return LayerPage(items=_call(lambda: service.list_layers(instance_id, workspace)))


@router.get(
    "/targets/{instance_id}/layers/{workspace}/{datastore}/{layer}",
    response_model=LayerInspection,
    summary="Validar capa existente",
)
def inspect_existing_layer(
    instance_id: Annotated[int, Path(ge=1)],
    workspace: Annotated[str, Path(min_length=1, max_length=256)],
    datastore: Annotated[str, Path(min_length=1, max_length=256)],
    layer: Annotated[str, Path(min_length=1, max_length=256)],
    dataset_id: Annotated[int, Query(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> LayerInspection:
    """Validate one existing layer against the dataset resource."""
    return _call(
        lambda: service.inspect_layer(dataset_id, instance_id, workspace, datastore, layer)
    )


@router.post(
    "/link",
    response_model=PublicationResponse,
    status_code=201,
    summary="Vincular capa existente",
)
def link_publication(
    payload: PublicationLink,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> PublicationResponse:
    """Record a link to an existing layer without changing GeoServer."""
    publication = _call(lambda: service.link(payload))
    return service.present(publication)


@router.get("", response_model=PublicationPage, summary="Publicaciones")
def list_publications(
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
    dataset_id: Annotated[int | None, Query(ge=1)] = None,
    geoserver_id: Annotated[int | None, Query(ge=1)] = None,
    validation_status: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
    q: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PublicationPage:
    """Return recorded publications. Credentials are omitted."""
    rows, total = _call(
        lambda: service.list_publications(
            query=q,
            validation_status=validation_status,
            geoserver_id=geoserver_id,
            dataset_id=dataset_id,
            limit=limit,
            offset=offset,
        )
    )
    return PublicationPage(
        items=[service.present(row) for row in rows],
        limit=limit,
        offset=offset,
        total=total,
    )


@router.post("", response_model=PublicationResponse, status_code=201, summary="Publicar dataset")
def create_publication(
    payload: PublicationCreate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> PublicationResponse:
    """Publish one eligible dataset. A repeated successful request is returned as is."""
    publication = _call(lambda: service.publish(payload))
    return service.present(publication)


@router.get(
    "/{publication_id}",
    response_model=PublicationResponse,
    summary="Detalle de publicación",
)
def get_publication(
    publication_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> PublicationResponse:
    """Return one publication and its last status."""
    return service.present(_call(lambda: service.get(publication_id)))


@router.post(
    "/{publication_id}/verify",
    response_model=PublicationResponse,
    summary="Verificar publicación",
)
def verify_publication(
    publication_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> PublicationResponse:
    """Check that the published layer is still readable in GeoServer."""
    return service.present(_call(lambda: service.verify(publication_id)))


@router.get(
    "/{publication_id}/services",
    response_model=PublicationServices,
    summary="Servicios OGC de la publicación",
)
def publication_services(
    publication_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> PublicationServices:
    """Return public OGC availability and links without administrative credentials."""
    return _call(lambda: service.services(publication_id))


@router.delete(
    "/{publication_id}",
    status_code=204,
    summary="Desvincular publicación",
)
def unlink_publication(
    publication_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> None:
    """Remove a linked publication without changing GeoServer."""
    _call(lambda: service.unlink(publication_id))


@router.post(
    "/{publication_id}/unpublish",
    status_code=204,
    summary="Despublicar capa",
)
def unpublish_publication(
    publication_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> None:
    """Remove an IDE-owned layer after confirming its remote identity."""
    _call(lambda: service.unpublish(publication_id))


def _call[T](action: Callable[[], T]) -> T:
    try:
        return action()
    except PublicationRejected as exc:
        status_code, code, message = _ERRORS[exc.code]
        raise IdeError(message, code=code, status_code=status_code) from None
