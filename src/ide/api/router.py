"""Versioned HTTP API composition."""

from fastapi import APIRouter

from ide.modules.access.router import router as access_router
from ide.modules.auth.router import router as auth_router
from ide.modules.data_resources.router import discovery as resource_discovery_router
from ide.modules.data_resources.router import router as data_resource_router
from ide.modules.data_sources.router import router as data_source_router
from ide.modules.datasets.router import router as dataset_router
from ide.modules.geoserver.router import router as geoserver_router
from ide.modules.publications.router import router as publication_router
from ide.modules.publications.viewer_router import router as viewer_router


def build_api_router() -> APIRouter:
    """Return the versioned router with the routes available in this phase."""
    router = APIRouter()
    router.include_router(auth_router)
    router.include_router(data_source_router)
    router.include_router(resource_discovery_router)
    router.include_router(data_resource_router)
    router.include_router(dataset_router)
    router.include_router(access_router)
    router.include_router(geoserver_router)
    router.include_router(publication_router)
    router.include_router(viewer_router)
    return router
