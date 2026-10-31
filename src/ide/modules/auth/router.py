"""Authenticated identity route.

This route does not issue tokens and does not accept a password.
"""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from ide.modules.auth.dependencies import get_current_user
from ide.modules.auth.identity import AuthenticatedUser

router = APIRouter(prefix="/auth", tags=["auth"])


class AuthenticatedUserResponse(BaseModel):
    """Non-sensitive identity derived from a verified access token."""

    subject: str
    issuer: str
    permissions: list[str] = Field(default_factory=list)


@router.get(
    "/me",
    response_model=AuthenticatedUserResponse,
    summary="Identidad autenticada",
    description=(
        "Devuelve el sujeto y los permisos de aplicación del access token. "
        "No devuelve el token, el correo ni los roles crudos del proveedor."
    ),
)
def read_current_user(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
) -> AuthenticatedUserResponse:
    """Return the authenticated caller."""
    return AuthenticatedUserResponse(
        subject=user.subject,
        issuer=user.issuer,
        permissions=sorted(permission.value for permission in user.permissions),
    )
