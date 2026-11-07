"""Versioned HTTP API composition."""

from fastapi import APIRouter

from ide.modules.auth.router import router as auth_router
from ide.modules.data_sources.router import router as data_source_router


def build_api_router() -> APIRouter:
    """Return the versioned router with the routes available in this phase."""
    router = APIRouter()
    router.include_router(auth_router)
    router.include_router(data_source_router)
    return router
