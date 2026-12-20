"""FastAPI application factory.

Importing this module builds the ASGI application. It loads settings and does
not open a PostgreSQL connection or fetch identity-provider keys.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from ide import __version__
from ide.api.router import build_api_router
from ide.api.schemas import HealthResponse
from ide.core.config import Settings, get_settings
from ide.core.correlation import CorrelationIdMiddleware
from ide.core.exceptions import register_exception_handlers
from ide.core.logging import configure_logging

logger = logging.getLogger(__name__)

# Methods and headers the API already accepts. Authorization is intentionally
# absent: browser calls use the session cookie, and Bearer stays a non-browser path.
_CORS_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]
_CORS_HEADERS = ["Accept", "Content-Type", "X-CSRF-Token", "X-Request-ID"]
_CORS_EXPOSE_HEADERS = ["X-Request-ID"]

API_DESCRIPTION = (
    "API de la Infraestructura de Datos Espaciales. "
    "Expone la verificación de vida del proceso, la documentación OpenAPI "
    "y la administración de conexiones y recursos externos registrados. "
    "No acepta contraseñas ni modifica bases geográficas externas. "
    "Los tokens del proveedor permanecen en el servidor."
)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create a FastAPI application without connecting to external services."""
    resolved = settings if settings is not None else get_settings()
    configure_logging(resolved.log_level)
    if _oidc_configuration_is_partial(resolved):
        logger.warning("OIDC configuration is incomplete. Protected routes will reject requests.")
    if _bff_configuration_is_partial(resolved):
        logger.warning("Browser login configuration is incomplete. The session cookie is disabled.")

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        yield
        for name in ("jwks_client", "oidc_client"):
            client = getattr(application.state, name, None)
            close = getattr(client, "close", None)
            if callable(close):
                close()

    application = FastAPI(
        title="IDE API",
        version=__version__,
        description=API_DESCRIPTION,
        debug=False,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
        openapi_tags=[
            {
                "name": "health",
                "description": (
                    "Verificación de vida del proceso. "
                    "No comprueba PostgreSQL, GeoServer, GeoNetwork ni el proveedor de identidad."
                ),
            },
            {
                "name": "data-sources",
                "description": (
                    "Conexiones PostgreSQL/PostGIS registradas en el catálogo interno. "
                    "Requiere el permiso data_sources:manage."
                ),
            },
            {
                "name": "data-resources",
                "description": (
                    "Descubrimiento y registro de tablas y vistas externas. "
                    "Descubrir requiere data_resources:discover. "
                    "Registrar y verificar requiere data_resources:manage."
                ),
            },
            {
                "name": "geoserver",
                "description": (
                    "Instancias GeoServer registradas en el catálogo interno. "
                    "Requiere el permiso geoserver:manage. "
                    "Administra instancias. La publicación de capas usa publications:manage."
                ),
            },
            {
                "name": "publications",
                "description": (
                    "Publicación de datasets públicos en GeoServer. "
                    "Requiere el permiso publications:manage."
                ),
            },
            {
                "name": "auth",
                "description": (
                    "Identidad derivada de un access token o de una cookie de sesión HttpOnly. "
                    "Los tokens del proveedor permanecen en el servidor. "
                    "No acepta contraseñas."
                ),
            },
        ],
    )
    application.state.settings = resolved
    register_exception_handlers(application)
    # Registered after correlation so CORS runs first and can mark error responses.
    application.add_middleware(CorrelationIdMiddleware)
    _add_cors(application, resolved)
    application.include_router(build_api_router(), prefix=resolved.api_v1_prefix)

    @application.get(
        "/health",
        tags=["health"],
        response_model=HealthResponse,
        summary="Liveness",
    )
    async def health() -> HealthResponse:
        """Return process liveness. This route does not open a database connection."""
        return HealthResponse(status="ok")

    return application


def _add_cors(application: FastAPI, settings: Settings) -> None:
    """Allow explicit browser origins to call the API with the session cookie.

    Settings rejects a wildcard, so credentialed responses never use
    ``Access-Control-Allow-Origin: *``.
    """
    origins = settings.cors_allowed_origins
    if not origins:
        return
    logger.info("Browser origins allowed to call the API: %s", ", ".join(origins))
    application.add_middleware(
        CORSMiddleware,
        allow_origins=list(origins),
        allow_credentials=True,
        allow_methods=_CORS_METHODS,
        allow_headers=_CORS_HEADERS,
        expose_headers=_CORS_EXPOSE_HEADERS,
        max_age=600,
    )


def _bff_configuration_is_partial(settings: Settings) -> bool:
    values = (
        settings.oidc_client_id,
        settings.oidc_client_secret,
        settings.oidc_redirect_uri,
        settings.auth_frontend_url,
        settings.auth_session_key,
    )
    present = sum(value is not None for value in values)
    return present not in {0, len(values)} or (
        present == len(values) and not settings.authentication_configured
    )


def _oidc_configuration_is_partial(settings: Settings) -> bool:
    present = bool(settings.oidc_base_url or settings.oidc_realm or settings.oidc_audiences)
    return present and not settings.authentication_configured


app = create_app()
