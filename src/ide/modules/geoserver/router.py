"""HTTP administration of registered GeoServer instances."""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from ide.core.database import get_db
from ide.core.exceptions import IdeError
from ide.modules.auth.dependencies import require_permission
from ide.modules.auth.identity import AuthenticatedUser, Permission
from ide.modules.data_sources.destinations import DestinationPolicy
from ide.modules.data_sources.secrets import build_secret_store
from ide.modules.geoserver.client import HttpxGeoserverClient
from ide.modules.geoserver.repository import GeoserverRepository
from ide.modules.geoserver.schemas import (
    GeoserverAccessResponse,
    GeoserverCreate,
    GeoserverCredentialReplace,
    GeoserverPage,
    GeoserverResponse,
    GeoserverStatusUpdate,
    GeoserverUpdate,
    GeoserverVerifyResponse,
    GeoserverWorkspacePage,
)
from ide.modules.geoserver.service import GeoserverRejected, GeoserverService

router = APIRouter(prefix="/geoserver/instances", tags=["geoserver"])

_MANAGE = require_permission(Permission.GEOSERVER_MANAGE)
_ERRORS = {
    "not_found": (404, "not_found", "The GeoServer instance does not exist."),
    "name_conflict": (409, "name_conflict", "A GeoServer instance with this name already exists."),
    "url_conflict": (409, "url_conflict", "A GeoServer instance with this URL already exists."),
    "destination_not_allowed": (
        422,
        "destination_not_allowed",
        "The GeoServer destination is not allowed.",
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
    "connectivity_failed": (
        422,
        "connectivity_failed",
        "The GeoServer instance could not be reached.",
    ),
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
    "validation_error": (422, "validation_error", "The request is not valid."),
}


def get_geoserver_service(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
) -> GeoserverService:
    """Build the GeoServer use cases for the current request."""
    settings = request.app.state.settings
    return GeoserverService(
        repository=GeoserverRepository(session),
        policy=DestinationPolicy.from_entries(settings.geoserver_allowed_targets),
        secrets=build_secret_store(
            None
            if settings.secret_master_key is None
            else settings.secret_master_key.get_secret_value(),
            settings.secret_store_dir,
        ),
        client=HttpxGeoserverClient(settings.geoserver_http_timeout_seconds),
    )


@router.get("", response_model=GeoserverPage, summary="Listar instancias")
def list_geoserver_instances(
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[GeoserverService, Depends(get_geoserver_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> GeoserverPage:
    """Return one page of registered GeoServer instances."""
    rows, total = service.list_instances(limit=limit, offset=offset)
    return GeoserverPage(
        items=[GeoserverResponse.model_validate(row) for row in rows],
        limit=limit,
        offset=offset,
        total=total,
    )


@router.post("", response_model=GeoserverResponse, status_code=201, summary="Registrar instancia")
def create_geoserver_instance(
    payload: GeoserverCreate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[GeoserverService, Depends(get_geoserver_service)],
) -> GeoserverResponse:
    """Store instance metadata. The new instance stays inactive."""
    return GeoserverResponse.model_validate(_call(lambda: service.create(payload)))


@router.get("/{instance_id}", response_model=GeoserverResponse, summary="Detalle de instancia")
def get_geoserver_instance(
    instance_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[GeoserverService, Depends(get_geoserver_service)],
) -> GeoserverResponse:
    """Return one registered instance."""
    return GeoserverResponse.model_validate(_call(lambda: service.get(instance_id)))


@router.patch("/{instance_id}", response_model=GeoserverResponse, summary="Actualizar instancia")
def update_geoserver_instance(
    instance_id: Annotated[int, Path(ge=1)],
    payload: GeoserverUpdate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[GeoserverService, Depends(get_geoserver_service)],
) -> GeoserverResponse:
    """Change allowed configuration. A connection change deactivates the instance."""
    return GeoserverResponse.model_validate(_call(lambda: service.update(instance_id, payload)))


@router.post(
    "/{instance_id}/verify",
    response_model=GeoserverVerifyResponse,
    summary="Verificar conectividad",
)
def verify_geoserver_instance(
    instance_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[GeoserverService, Depends(get_geoserver_service)],
) -> GeoserverVerifyResponse:
    """Check reachability and authentication without publishing layers."""
    probe = _call(lambda: service.verify(instance_id))
    return GeoserverVerifyResponse(
        reachable=True,
        authenticated=True,
        version=probe.version,
    )


@router.patch(
    "/{instance_id}/status",
    response_model=GeoserverResponse,
    summary="Habilitar o deshabilitar",
)
def update_geoserver_status(
    instance_id: Annotated[int, Path(ge=1)],
    payload: GeoserverStatusUpdate,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[GeoserverService, Depends(get_geoserver_service)],
) -> GeoserverResponse:
    """Enable only after destination, credential, and connectivity checks."""
    instance = _call(lambda: service.set_active(instance_id, is_active=payload.is_active))
    return GeoserverResponse.model_validate(instance)


@router.post(
    "/{instance_id}/credential",
    response_model=GeoserverResponse,
    summary="Reemplazar credencial",
)
def replace_geoserver_credential(
    instance_id: Annotated[int, Path(ge=1)],
    payload: GeoserverCredentialReplace,
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[GeoserverService, Depends(get_geoserver_service)],
) -> GeoserverResponse:
    """Store a new secret and leave the instance inactive until it is checked again."""
    instance = _call(
        lambda: service.replace_credential(instance_id, payload.password.get_secret_value())
    )
    return GeoserverResponse.model_validate(instance)


@router.get(
    "/{instance_id}/access",
    response_model=GeoserverAccessResponse,
    summary="Consultar accesos externos",
)
def read_geoserver_access(
    instance_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[GeoserverService, Depends(get_geoserver_service)],
) -> GeoserverAccessResponse:
    """Return verified public links. This route does not use stored credentials."""
    return _call(lambda: service.access(instance_id))


@router.get(
    "/{instance_id}/workspaces",
    response_model=GeoserverWorkspacePage,
    summary="Consultar workspaces",
)
def list_geoserver_workspaces(
    instance_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_MANAGE)],
    service: Annotated[GeoserverService, Depends(get_geoserver_service)],
) -> GeoserverWorkspacePage:
    """Return existing workspace names. This route does not create workspaces."""
    names = _call(lambda: service.list_workspaces(instance_id))
    return GeoserverWorkspacePage(items=names)


def _call[T](action: Callable[[], T]) -> T:
    try:
        return action()
    except GeoserverRejected as exc:
        status_code, code, message = _ERRORS[exc.code]
        raise IdeError(message, code=code, status_code=status_code) from None
