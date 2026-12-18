"""HTTP administration of users, profiles, and functional permissions."""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from ide.core.database import get_db
from ide.core.exceptions import IdeError
from ide.modules.access.repository import AccessRepository
from ide.modules.access.schemas import (
    PermissionResponse,
    ProfileCreate,
    ProfileResponse,
    ProfileUpdate,
    UserPage,
    UserResponse,
    UserStatusUpdate,
)
from ide.modules.access.service import AccessRejected, AccessService
from ide.modules.auth.dependencies import require_any_permission, require_permission
from ide.modules.auth.identity import AuthenticatedUser, Permission

router = APIRouter(tags=["access"])

_USERS = require_permission(Permission.USERS_MANAGE)
_PROFILES = require_permission(Permission.PROFILES_MANAGE)
_ERRORS = {
    "not_found": (404, "not_found", "The user or profile does not exist."),
    "profile_code_conflict": (
        409,
        "profile_code_conflict",
        "A profile with this code already exists.",
    ),
    "permission_unknown": (422, "permission_unknown", "The permission is not available."),
    "permission_escalation": (
        403,
        "permission_escalation",
        "The caller cannot grant a permission they do not hold.",
    ),
    "last_admin": (
        409,
        "last_admin",
        "The last active administrator cannot lose access.",
    ),
}


def get_access_service(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
) -> AccessService:
    del request
    return AccessService(AccessRepository(session))


@router.get("/users", response_model=UserPage, summary="Listar usuarios")
def list_users(
    _: Annotated[AuthenticatedUser, Depends(_USERS)],
    service: Annotated[AccessService, Depends(get_access_service)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    q: Annotated[str | None, Query(max_length=128)] = None,
    is_active: Annotated[bool | None, Query()] = None,
) -> UserPage:
    query = None if q is None or q.strip() == "" else q.strip()
    return service.list_users(query=query, active=is_active, limit=limit, offset=offset)


@router.get("/users/{user_id}", response_model=UserResponse, summary="Detalle de usuario")
def get_user(
    user_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_USERS)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> UserResponse:
    return _call(lambda: service.get_user(user_id))


@router.patch("/users/{user_id}/status", response_model=UserResponse, summary="Estado del usuario")
def update_user_status(
    user_id: Annotated[int, Path(ge=1)],
    payload: UserStatusUpdate,
    _: Annotated[AuthenticatedUser, Depends(_USERS)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> UserResponse:
    return _call(lambda: service.set_user_active(user_id, payload.is_active))


@router.put(
    "/users/{user_id}/profiles/{profile_id}",
    response_model=UserResponse,
    summary="Asignar perfil",
)
def assign_user_profile(
    user_id: Annotated[int, Path(ge=1)],
    profile_id: Annotated[int, Path(ge=1)],
    user: Annotated[AuthenticatedUser, Depends(_USERS)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> UserResponse:
    return _call(lambda: service.assign_profile(user_id, profile_id, user.permissions))


@router.delete(
    "/users/{user_id}/profiles/{profile_id}",
    response_model=UserResponse,
    summary="Retirar perfil",
)
def remove_user_profile(
    user_id: Annotated[int, Path(ge=1)],
    profile_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_USERS)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> UserResponse:
    return _call(lambda: service.remove_profile(user_id, profile_id))


@router.get("/profiles", response_model=list[ProfileResponse], summary="Listar perfiles")
def list_profiles(
    user: Annotated[
        AuthenticatedUser,
        Depends(require_any_permission(Permission.USERS_MANAGE, Permission.PROFILES_MANAGE)),
    ],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> list[ProfileResponse]:
    del user
    return service.list_profiles()


@router.post("/profiles", response_model=ProfileResponse, status_code=201, summary="Crear perfil")
def create_profile(
    payload: ProfileCreate,
    _: Annotated[AuthenticatedUser, Depends(_PROFILES)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> ProfileResponse:
    return _call(lambda: service.create_profile(payload))


@router.get("/profiles/{profile_id}", response_model=ProfileResponse, summary="Detalle de perfil")
def get_profile(
    profile_id: Annotated[int, Path(ge=1)],
    _: Annotated[AuthenticatedUser, Depends(_PROFILES)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> ProfileResponse:
    return _call(lambda: service.get_profile(profile_id))


@router.patch("/profiles/{profile_id}", response_model=ProfileResponse, summary="Editar perfil")
def update_profile(
    profile_id: Annotated[int, Path(ge=1)],
    payload: ProfileUpdate,
    _: Annotated[AuthenticatedUser, Depends(_PROFILES)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> ProfileResponse:
    return _call(lambda: service.update_profile(profile_id, payload))


@router.put(
    "/profiles/{profile_id}/permissions/{permission_code}",
    response_model=ProfileResponse,
    summary="Asignar permiso",
)
def assign_profile_permission(
    profile_id: Annotated[int, Path(ge=1)],
    permission_code: Annotated[str, Path(min_length=1, max_length=64)],
    user: Annotated[AuthenticatedUser, Depends(_PROFILES)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> ProfileResponse:
    return _call(lambda: service.assign_permission(profile_id, permission_code, user.permissions))


@router.delete(
    "/profiles/{profile_id}/permissions/{permission_code}",
    response_model=ProfileResponse,
    summary="Retirar permiso",
)
def remove_profile_permission(
    profile_id: Annotated[int, Path(ge=1)],
    permission_code: Annotated[str, Path(min_length=1, max_length=64)],
    _: Annotated[AuthenticatedUser, Depends(_PROFILES)],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> ProfileResponse:
    return _call(lambda: service.remove_permission(profile_id, permission_code))


@router.get("/permissions", response_model=list[PermissionResponse], summary="Listar permisos")
def list_permissions(
    user: Annotated[
        AuthenticatedUser,
        Depends(require_any_permission(Permission.USERS_MANAGE, Permission.PROFILES_MANAGE)),
    ],
    service: Annotated[AccessService, Depends(get_access_service)],
) -> list[PermissionResponse]:
    del user
    return service.list_permissions()


def _call[T](action: Callable[[], T]) -> T:
    try:
        return action()
    except AccessRejected as exc:
        status_code, code, message = _ERRORS[exc.code]
        raise IdeError(message, code=code, status_code=status_code) from None
