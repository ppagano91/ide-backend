"""FastAPI dependencies that authenticate and authorize a request."""

import logging
from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.requests import HTTPConnection

from ide.core.config import Settings
from ide.core.exceptions import IdeError
from ide.modules.auth.errors import AuthenticationUnavailable, InvalidAccessToken
from ide.modules.auth.identity import AuthenticatedUser, Permission
from ide.modules.auth.jwks import JwksClient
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
        if separator != " " or scheme.lower() != "bearer":
            return None
        if (
            not token
            or any(character.isspace() for character in token)
            or len(token) > _MAX_TOKEN_LENGTH
        ):
            return None
        return HTTPAuthorizationCredentials(scheme=scheme, credentials=token)


_access_token_scheme = AccessTokenScheme()


def get_access_token(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_access_token_scheme)],
) -> str:
    """Return the bearer token or reject the request."""
    if credentials is None:
        raise _unauthenticated()
    return credentials.credentials


def get_current_user(
    request: Request,
    token: Annotated[str, Depends(get_access_token)],
) -> AuthenticatedUser:
    """Validate the access token and return the authenticated caller."""
    settings: Settings = request.app.state.settings
    if not settings.authentication_configured:
        raise _unauthenticated()
    try:
        return authenticate(token, settings, _jwks_client(request, settings))
    except AuthenticationUnavailable:
        logger.warning("Authentication could not be verified.")
        raise _unavailable() from None
    except InvalidAccessToken as exc:
        logger.info("Rejected access token reason=%s", exc.reason)
        raise _unauthenticated() from None


def require_permission(permission: Permission) -> Callable[..., AuthenticatedUser]:
    """Build a dependency that allows only callers holding ``permission``."""

    def enforce(
        user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    ) -> AuthenticatedUser:
        if permission not in user.permissions:
            raise _forbidden()
        return user

    return enforce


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


def _unavailable() -> IdeError:
    return IdeError(
        "Authentication could not be verified.",
        code="authentication_unavailable",
        status_code=503,
    )
