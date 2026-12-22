"""Public viewer catalog of WMS publications."""

from typing import Annotated

from fastapi import APIRouter, Depends

from ide.core.exceptions import IdeError
from ide.modules.publications.router import get_publication_service
from ide.modules.publications.schemas import ViewerLayerPage
from ide.modules.publications.service import PublicationRejected, PublicationService

router = APIRouter(prefix="/viewer", tags=["viewer"])


@router.get("/layers", response_model=ViewerLayerPage, summary="Capas públicas del visor")
def list_viewer_layers(
    service: Annotated[PublicationService, Depends(get_publication_service)],
) -> ViewerLayerPage:
    """Return WMS layers an anonymous visitor may request.

    The response omits credentials, datastore addresses, and administrative
    GeoServer settings. Private or unpublished layers are not listed.
    """
    try:
        items = service.list_viewer_layers()
    except PublicationRejected as exc:
        if exc.code == "viewer_wms_unavailable":
            raise IdeError(
                "The map service could not be reached.",
                code="viewer_wms_unavailable",
                status_code=503,
            ) from None
        raise
    return ViewerLayerPage(items=items)
