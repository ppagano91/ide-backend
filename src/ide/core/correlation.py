"""Request correlation identifiers."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token
from uuid import uuid4

from starlette.types import ASGIApp, Message, Receive, Scope, Send

_REQUEST_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_request_id: ContextVar[str] = ContextVar("request_id", default="-")
_request_path: ContextVar[str] = ContextVar("request_path", default="-")


def current_request_id() -> str:
    """Return the correlation id for the active request, or '-' outside a request."""
    return _request_id.get()


def current_request_path() -> str:
    """Return the active request path without the query string."""
    return _request_path.get()


def resolve_request_id(incoming: str | None) -> str:
    """Accept a safe caller-supplied id or generate a new one."""
    if incoming is not None and _REQUEST_ID.fullmatch(incoming):
        return incoming
    return str(uuid4())


class CorrelationIdMiddleware:
    """Assign a correlation id and return it on the response."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = resolve_request_id(_header(scope, b"x-request-id"))
        path = scope.get("path", "-")
        _remember_request_id(scope, request_id)
        request_token = _request_id.set(request_id)
        path_token = _request_path.set(path if isinstance(path, str) else "-")

        async def send_with_correlation(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"x-request-id", request_id.encode("ascii")))
                message["headers"] = headers
            await send(message)

        try:
            await self.app(scope, receive, send_with_correlation)
        finally:
            _reset(request_token, path_token)


@contextmanager
def bind_request_context(scope: Scope) -> Iterator[str]:
    """Restore the correlation id while handling an error outside the middleware.

    FastAPI reports unhandled exceptions from a middleware that runs outside
    user middleware, after this middleware has already reset its context.
    The id stored on the ASGI scope remains available.
    """
    request_id = _request_id_from_scope(scope)
    path = scope.get("path", "-")
    request_token = _request_id.set(request_id)
    path_token = _request_path.set(path if isinstance(path, str) else "-")
    try:
        yield request_id
    finally:
        _reset(request_token, path_token)


def _remember_request_id(scope: Scope, request_id: str) -> None:
    state = scope.get("state")
    if not isinstance(state, dict):
        state = {}
        scope["state"] = state
    state["request_id"] = request_id


def _request_id_from_scope(scope: Scope) -> str:
    state = scope.get("state")
    if isinstance(state, dict):
        request_id = state.get("request_id")
        if isinstance(request_id, str) and request_id:
            return request_id
    return current_request_id()


def _reset(request_token: Token[str], path_token: Token[str]) -> None:
    _request_id.reset(request_token)
    _request_path.reset(path_token)


def _header(scope: Scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            try:
                return value.decode("ascii")
            except UnicodeDecodeError:
                return None
    return None
