"""FastAPI application factory.

Importing this module builds the ASGI application. It loads settings and does
not open a PostgreSQL connection or fetch identity-provider keys.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from ide import __version__
from ide.api.router import build_api_router
from ide.api.schemas import HealthResponse
from ide.core.config import Settings, get_settings
from ide.core.correlation import CorrelationIdMiddleware
from ide.core.exceptions import register_exception_handlers
from ide.core.logging import configure_logging

logger = logging.getLogger(__name__)

API_DESCRIPTION = (
    "API de la Infraestructura de Datos Espaciales. "
    "Expone la verificación de vida del proceso, la documentación OpenAPI "
    "y la administración de conexiones y recursos externos registrados. "
    "No emite tokens ni modifica bases geográficas externas."
)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create a FastAPI application without connecting to external services."""
    resolved = settings if settings is not None else get_settings()
    configure_logging(resolved.log_level)
    if _oidc_configuration_is_partial(resolved):
        logger.warning("OIDC configuration is incomplete. Protected routes will reject requests.")

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        yield
        jwks_client = getattr(application.state, "jwks_client", None)
        close = getattr(jwks_client, "close", None)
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
                "name": "auth",
                "description": (
                    "Identidad derivada de un access token validado. "
                    "No emite tokens ni acepta contraseñas."
                ),
            },
        ],
    )
    application.state.settings = resolved
    register_exception_handlers(application)
    application.add_middleware(CorrelationIdMiddleware)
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


def _oidc_configuration_is_partial(settings: Settings) -> bool:
    present = bool(settings.oidc_base_url or settings.oidc_realm or settings.oidc_audiences)
    return present and not settings.authentication_configured


app = create_app()
