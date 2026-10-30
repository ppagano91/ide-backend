"""Central HTTP error responses."""

import logging
import re

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from ide.core.correlation import bind_request_context, current_request_id
from ide.core.security import redact_sensitive_text

logger = logging.getLogger(__name__)

_ERROR_CODE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


class IdeError(Exception):
    """Client-safe application error.

    `message` is returned to the caller. It must describe the failure without
    secrets, SQL, or stack traces. Known secret patterns are still redacted.
    """

    def __init__(self, message: str, *, code: str, status_code: int) -> None:
        if not _ERROR_CODE.fullmatch(code):
            raise ValueError("IdeError code must be a lowercase identifier.")
        if not message or len(message) > 512:
            raise ValueError("IdeError message must be between 1 and 512 characters.")
        if status_code < 400 or status_code > 599:
            raise ValueError("IdeError status_code must be an HTTP error status.")
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code


def register_exception_handlers(app: FastAPI) -> None:
    """Register the shared error responses."""

    @app.exception_handler(IdeError)
    async def handle_ide_error(_request: Request, exc: IdeError) -> JSONResponse:
        logger.warning("Application error code=%s status=%s", exc.code, exc.status_code)
        return _error_response(
            status_code=exc.status_code,
            code=exc.code,
            message=redact_sensitive_text(exc.message),
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        details = [_public_validation_error(error) for error in exc.errors()]
        return _error_response(
            status_code=422,
            code="validation_error",
            message="The request is invalid.",
            details=details,
        )

    # The router raises Starlette's HTTPException for unknown paths.
    # FastAPI's HTTPException subclasses it, so this one registration covers both.
    @app.exception_handler(HTTPException)
    async def handle_http_exception(_request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.detail, str):
            message = redact_sensitive_text(exc.detail)
        else:
            message = "The request could not be completed."
        return _error_response(status_code=exc.status_code, code="http_error", message=message)

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        with bind_request_context(request.scope) as request_id:
            logger.exception("Unhandled application error.")
            response = _error_response(
                status_code=500,
                code="internal_error",
                message="An unexpected error occurred.",
            )
            response.headers["x-request-id"] = request_id
            return response


def _public_validation_error(error: object) -> dict[str, object]:
    if not isinstance(error, dict):
        return {"loc": [], "msg": "Invalid value.", "type": "value_error"}
    location = error.get("loc", [])
    loc = [str(part) for part in location] if isinstance(location, list | tuple) else []
    message = error.get("msg", "Invalid value.")
    error_type = error.get("type", "value_error")
    return {
        "loc": loc,
        "msg": redact_sensitive_text(str(message)),
        "type": str(error_type),
    }


def _error_response(
    *,
    status_code: int,
    code: str,
    message: str,
    details: list[dict[str, object]] | None = None,
) -> JSONResponse:
    body: dict[str, object] = {
        "error": {
            "code": code,
            "message": message,
            "request_id": current_request_id(),
        }
    }
    if details is not None:
        error = body["error"]
        if isinstance(error, dict):
            error["details"] = details
    return JSONResponse(status_code=status_code, content=body)
