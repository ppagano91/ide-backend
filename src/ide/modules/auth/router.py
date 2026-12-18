"""Authenticated identity and the browser login.

Bearer tokens stay available. A browser receives only an HttpOnly session
cookie. Provider tokens are not returned by these routes.
"""

from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field

from ide.core.exceptions import IdeError
from ide.modules.auth.bff import AuthFlowError
from ide.modules.auth.dependencies import authorize, get_auth_flow, get_current_user
from ide.modules.auth.identity import AuthenticatedUser

router = APIRouter(prefix="/auth", tags=["auth"])


class AuthenticatedUserResponse(BaseModel):
    """Non-sensitive identity derived from a verified access token."""

    subject: str
    issuer: str
    permissions: list[str] = Field(default_factory=list)
    display_name: str | None = None
    is_active: bool = True


@router.get(
    "/me",
    response_model=AuthenticatedUserResponse,
    summary="Identidad autenticada",
    description=(
        "Devuelve el sujeto, un nombre de presentación y los permisos de aplicación. "
        "No devuelve el token ni los roles crudos del proveedor."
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
        display_name=user.display_name,
        is_active=user.active,
    )


class SessionResponse(BaseModel):
    """Browser session. ``csrf_token`` is not an access token."""

    authenticated: bool
    subject: str | None = None
    issuer: str | None = None
    permissions: list[str] | None = None
    csrf_token: str | None = None
    expires_at: datetime | None = None
    display_name: str | None = None
    is_active: bool | None = None


class LogoutResponse(BaseModel):
    """Fixed Keycloak logout URL. The client cannot choose another destination."""

    end_session_url: str


@router.get("/login", summary="Iniciar sesión", response_class=RedirectResponse)
def begin_login(request: Request) -> RedirectResponse:
    """Redirect to Keycloak. A caller-supplied redirect is ignored."""
    try:
        location = get_auth_flow(request).begin_login()
    except AuthFlowError as exc:
        raise _flow_error(exc) from None
    response = RedirectResponse(location, status_code=302)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/callback", summary="Completar sesión", response_class=RedirectResponse)
def finish_login(
    request: Request,
    code: Annotated[str | None, Query()] = None,
    state: Annotated[str | None, Query()] = None,
) -> Response:
    """Exchange one authorization code and send the browser to the configured frontend."""
    flow = get_auth_flow(request)
    try:
        cookie = flow.complete_login(code, state)
    except AuthFlowError as exc:
        if exc.code == "login_failed":
            response = RedirectResponse(flow.failure_redirect(), status_code=303)
            response.headers["Cache-Control"] = "no-store"
            return response
        raise _flow_error(exc) from None
    response = RedirectResponse(request.app.state.settings.auth_frontend_url, status_code=303)
    _write_cookie(response, request, cookie)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get(
    "/session",
    response_model=SessionResponse,
    response_model_exclude_none=True,
    summary="Sesión del navegador",
)
def read_session(request: Request, response: Response) -> SessionResponse:
    """Return the cookie session without exposing provider tokens."""
    response.headers["Cache-Control"] = "no-store"
    try:
        view = get_auth_flow(request).view(request.cookies.get(_cookie_name(request)))
    except AuthFlowError as exc:
        raise _flow_error(exc) from None
    if view is None:
        return SessionResponse(authenticated=False)
    user = authorize(
        request,
        AuthenticatedUser(
            subject=view.subject,
            issuer=view.issuer,
            permissions=frozenset(),
            display_name=view.display_name,
            roles=view.roles,
        ),
    )
    return SessionResponse(
        authenticated=True,
        subject=user.subject,
        issuer=user.issuer,
        permissions=sorted(permission.value for permission in user.permissions),
        csrf_token=view.csrf_token,
        expires_at=view.expires_at,
        display_name=user.display_name,
        is_active=user.active,
    )


@router.post("/logout", response_model=LogoutResponse, summary="Cerrar sesión")
def logout(request: Request, response: Response) -> LogoutResponse:
    """Revoke the server session and return the fixed end-session URL."""
    flow = get_auth_flow(request)
    try:
        location = flow.logout(
            request.cookies.get(_cookie_name(request)),
            request.headers.get("x-csrf-token"),
        )
    except AuthFlowError as exc:
        raise _flow_error(exc) from None
    _write_cookie(response, request, None)
    response.headers["Cache-Control"] = "no-store"
    return LogoutResponse(end_session_url=location)


def _cookie_name(request: Request) -> str:
    return str(request.app.state.settings.auth_cookie_name)


def _write_cookie(response: Response, request: Request, value: str | None) -> None:
    settings = request.app.state.settings
    response.set_cookie(
        key=settings.auth_cookie_name,
        value="" if value is None else value,
        max_age=0 if value is None else settings.auth_session_ttl_seconds,
        path=settings.auth_cookie_path,
        domain=settings.auth_cookie_domain,
        secure=settings.auth_cookie_secure,
        httponly=True,
        samesite=settings.auth_cookie_samesite,
    )


def _flow_error(exc: AuthFlowError) -> IdeError:
    status, message = _FLOW_ERRORS.get(
        exc.code,
        (401, "Authentication is required."),
    )
    return IdeError(message, code=exc.code, status_code=status)


_FLOW_ERRORS = {
    "bff_not_configured": (503, "Browser login is not configured."),
    "login_state_invalid": (400, "The login request is no longer valid."),
    "login_failed": (401, "The identity provider did not complete the login."),
    "csrf_required": (403, "A CSRF token is required."),
    "unauthenticated": (401, "Authentication is required."),
    "authentication_unavailable": (503, "Authentication could not be verified."),
}
