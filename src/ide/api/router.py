"""Versioned HTTP API composition.

Feature modules will register their routers here in later phases.
Phase 0 intentionally registers no business routes.
"""

from fastapi import APIRouter


def build_api_router() -> APIRouter:
    """Return the versioned router with the routes available in this phase."""
    return APIRouter()
