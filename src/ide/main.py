"""FastAPI application factory.

Importing this module builds the ASGI application. It loads settings and does
not open a PostgreSQL connection.
"""

from fastapi import FastAPI

from ide import __version__
from ide.api.router import build_api_router
from ide.api.schemas import HealthResponse
from ide.core.config import Settings, get_settings
from ide.core.correlation import CorrelationIdMiddleware
from ide.core.exceptions import register_exception_handlers
from ide.core.logging import configure_logging

API_DESCRIPTION = (
    "API de la Infraestructura de Datos Espaciales. "
    "La versión 0.1 expone la verificación de vida del proceso y la documentación OpenAPI. "
    "No consulta PostgreSQL, GeoServer ni GeoNetwork."
)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create a FastAPI application without connecting to external services."""
    resolved = settings if settings is not None else get_settings()
    configure_logging(resolved.log_level)

    application = FastAPI(
        title="IDE API",
        version=__version__,
        description=API_DESCRIPTION,
        debug=False,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        openapi_tags=[
            {
                "name": "health",
                "description": (
                    "Verificación de vida del proceso. "
                    "No comprueba PostgreSQL, GeoServer ni GeoNetwork."
                ),
            }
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


app = create_app()
