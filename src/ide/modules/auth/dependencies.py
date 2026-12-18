"""FastAPI dependencies that authenticate and authorize a request."""

import logging
from collections.abc import Callable
from dataclasses import replace
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.requests import HTTPConnection

from ide.core.config import Settings
from ide.core.database import get_session_factory
from ide.core.exceptions import IdeError
from ide.modules.access.directory import AccessDirectory, PostgresAccessDirectory
from ide.modules.auth.bff import AuthFlow, AuthFlowError
from ide.modules.auth.errors import AuthenticationUnavailable, InvalidAccessToken
from ide.modules.auth.identity import AuthenticatedUser, Permission
from ide.modules.auth.jwks import JwksClient
from ide.modules.auth.oidc import OidcClient
from ide.modules.auth.repository import PostgresAuthRepository
from ide.modules.auth.tokens import authenticate

logger = logging.getLogger(__name__)

_MAX_TOKEN_LENGTH = 16_384


class AccessTokenScheme(HTTPBearer):
    """Read a bearer access token without emitting FastAPI's default error."""

    def __init__(self) -> None:
        super().__init__(
            auto_error=False,
            description="Access token emitido por el proveedor de identidad.",
        )

    async def __call__(self, request: HTTPConnection) -> HTTPAuthorizationCredentials | None:
        header = request.headers.get("authorization")
        if header is None:
            return None
        scheme, separator, token = header.partition(" ")
        if (
            separator != " "
            or scheme.lower() != "bearer"
            or not token
            or any(character.isspace() for character in token)
            or len(token) > _MAX_TOKEN_LENGTH
        ):
            raise _unauthenticated()
        return HTTPAuthorizationCredentials(scheme=scheme, credentials=token)


_access_token_scheme = AccessTokenScheme()


def get_access_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_access_token_scheme)],
) -> str | None:
    """Return a bearer token when the header is present."""
    if credentials is None:
        return None
    return credentials.credentials


def get_current_user(
    request: Request,
    token: Annotated[str | None, Depends(get_access_token)],
) -> AuthenticatedUser:
    """Validate a bearer token or, when it is absent, the BFF session cookie."""
    settings: Settings = request.app.state.settings
    if token is not None:
        if not settings.authentication_configured:
            raise _unauthenticated()
        try:
            user = authenticate(token, settings, _jwks_client(request, settings))
        except AuthenticationUnavailable:
            logger.warning("Authentication could not be verified.")
            raise _unavailable() from None
        except InvalidAccessToken as exc:
            logger.info("Rejected access token reason=%s", exc.reason)
            raise _unauthenticated() from None
        return authorize(request, user)
    cookie = request.cookies.get(settings.auth_cookie_name)
    if not cookie:
        raise _unauthenticated()
    try:
        user = get_auth_flow(request).restore(
            cookie,
            mutating=request.method in {"POST", "PUT", "PATCH", "DELETE"},
            csrf_token=request.headers.get("x-csrf-token"),
        )
    except AuthFlowError as exc:
        if exc.code == "csrf_required":
            raise _csrf_required() from None
        if exc.code == "authentication_unavailable":
            logger.warning("Authentication could not be verified.")
            raise _unavailable() from None
        raise _unauthenticated() from None
    return authorize(request, user)


def authorize(request: Request, user: AuthenticatedUser) -> AuthenticatedUser:
    """Replace token permissions with the catalog grant for this identity."""
    directory = _access_directory(request)
    try:
        grant = directory.resolve(
            issuer=user.issuer,
            subject=user.subject,
            display_name=user.display_name,
            email=user.email,
            roles=user.roles,
        )
    except Exception:
        logger.warning("Authorization could not be resolved.")
        raise _unavailable() from None
    permissions = grant.permissions if grant.active else frozenset()
    return replace(user, permissions=permissions, active=grant.active)


def require_permission(permission: Permission) -> Callable[..., AuthenticatedUser]:
    """Build a dependency that allows only callers holding ``permission``."""

    def enforce(
        user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    ) -> AuthenticatedUser:
        if not user.active:
            raise _disabled()
        if permission not in user.permissions:
            raise _forbidden()
        return user

    return enforce


def require_any_permission(*permissions: Permission) -> Callable[..., AuthenticatedUser]:
    """Allow a caller who holds at least one of the listed permissions."""

    def enforce(
        user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    ) -> AuthenticatedUser:
        if not user.active:
            raise _disabled()
        if not any(permission in user.permissions for permission in permissions):
            raise _forbidden()
        return user

    return enforce


def _access_directory(request: Request) -> AccessDirectory:
    existing = getattr(request.app.state, "access_directory", None)
    if existing is not None:
        return existing
    return PostgresAccessDirectory(get_session_factory())


def get_auth_flow(request: Request) -> AuthFlow:
    """Build the browser login flow, reusing a repository or OIDC client pinned on the app."""
    settings: Settings = request.app.state.settings
    repository = getattr(request.app.state, "auth_repository", None)
    if repository is None:
        repository = PostgresAuthRepository(get_session_factory())
    oidc = getattr(request.app.state, "oidc_client", None)
    if oidc is None:
        oidc = OidcClient(settings)
        request.app.state.oidc_client = oidc
    return AuthFlow(settings, repository, oidc, _jwks_client(request, settings))


def _jwks_client(request: Request, settings: Settings) -> JwksClient:
    existing = getattr(request.app.state, "jwks_client", None)
    if isinstance(existing, JwksClient):
        return existing
    client = JwksClient(
        settings.oidc_jwks_url,
        timeout_seconds=settings.oidc_http_timeout_seconds,
        cache_seconds=settings.oidc_jwks_cache_seconds,
    )
    request.app.state.jwks_client = client
    return client


def _unauthenticated() -> IdeError:
    return IdeError(
        "Authentication is required.",
        code="unauthenticated",
        status_code=401,
    )


def _forbidden() -> IdeError:
    return IdeError(
        "You do not have permission to perform this action.",
        code="forbidden",
        status_code=403,
    )


def _disabled() -> IdeError:
    return IdeError(
        "The user is disabled.",
        code="user_disabled",
        status_code=403,
    )


def _csrf_required() -> IdeError:
    return IdeError(
        "A CSRF token is required.",
        code="csrf_required",
        status_code=403,
    )


def _unavailable() -> IdeError:
    return IdeError(
        "Authentication could not be verified.",
        code="authentication_unavailable",
        status_code=503,
    )
