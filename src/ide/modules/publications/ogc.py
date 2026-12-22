"""Discover public OGC services for one published layer.

Checks are unauthenticated. A service that answers only with administrative
credentials is not reported as publicly available. Announced links are used
only when they stay on the authorized GeoServer origin.
"""

from __future__ import annotations

import json
from urllib.parse import urljoin, urlsplit, urlunsplit
from xml.etree import ElementTree

from ide.modules.geoserver.client import (
    GeoserverClient,
    GeoserverRedirect,
    GeoserverTimeout,
    GeoserverUnavailable,
    GeoserverUnexpected,
    PublicDocument,
)
from ide.modules.publications.schemas import OgcServiceResponse

AVAILABLE = "AVAILABLE"
LAYER_NOT_ANNOUNCED = "LAYER_NOT_ANNOUNCED"
UNAVAILABLE = "UNAVAILABLE"
UNAUTHORIZED = "UNAUTHORIZED"
TEMPORARY_ERROR = "TEMPORARY_ERROR"
UNEXPECTED = "UNEXPECTED"

_JSON = "application/json"
_XML = "application/xml"


def discover_instance_access(client: GeoserverClient, base_url: str) -> dict[str, str | None]:
    """Return verified public entry points for one GeoServer instance."""
    ogc = _ogc_landing(client, base_url)
    return {
        "web_url": _web_url(client, base_url),
        "ogc_api_status": None if ogc["status"] is None else str(ogc["status"]),
        "api_url": None if ogc["api_url"] is None else str(ogc["api_url"]),
        "documentation_url": (
            None if ogc["documentation_url"] is None else str(ogc["documentation_url"])
        ),
        "openapi_url": None if ogc["openapi_url"] is None else str(ogc["openapi_url"]),
    }


def discover_services(
    client: GeoserverClient,
    base_url: str,
    workspace: str,
    layer: str,
) -> list[OgcServiceResponse]:
    """Return the public status of WMS, WFS, WMTS, and OGC API Features."""
    wms_url = f"{base_url}/{workspace}/wms?service=WMS&request=GetCapabilities"
    wfs_url = f"{base_url}/{workspace}/wfs?service=WFS&request=GetCapabilities"
    wmts_url = f"{base_url}/gwc/service/wmts?SERVICE=WMTS&REQUEST=GetCapabilities"
    return [
        _capabilities(client, "WMS", wms_url, workspace, layer, {"Name"}),
        _capabilities(client, "WFS", wfs_url, workspace, layer, {"Name"}),
        _capabilities(client, "WMTS", wmts_url, workspace, layer, {"Identifier", "Name"}),
        _ogc_api(client, base_url, workspace, layer),
    ]


def authorize_announced_url(base_url: str, href: str, current_url: str) -> str | None:
    """Return an absolute URL on the same authorized origin, or none."""
    if href.strip() == "" or any(character.isspace() for character in href):
        return None
    absolute = urljoin(current_url, href.strip())
    parts = urlsplit(absolute)
    base = urlsplit(base_url)
    if parts.scheme not in {"http", "https"} or parts.scheme != base.scheme:
        return None
    if parts.username is not None or parts.password is not None or parts.fragment:
        return None
    if parts.hostname is None or base.hostname is None:
        return None
    if parts.hostname != base.hostname:
        return None
    port = parts.port or (443 if parts.scheme == "https" else 80)
    base_port = base.port or (443 if base.scheme == "https" else 80)
    if port != base_port:
        return None
    base_path = base.path.rstrip("/")
    if base_path and parts.path != base_path and not parts.path.startswith(f"{base_path}/"):
        return None
    if ".." in parts.path or "//" in parts.path:
        return None
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def _capabilities(
    client: GeoserverClient,
    service: str,
    url: str,
    workspace: str,
    layer: str,
    tags: set[str],
) -> OgcServiceResponse:
    document, status = _read(client, url, _XML)
    if status is not None:
        return OgcServiceResponse(service=service, status=status)
    assert document is not None
    names = _xml_values(document.text, tags)
    if names is None:
        return OgcServiceResponse(service=service, status=UNEXPECTED, capabilities_url=url)
    listed = layer in names or f"{workspace}:{layer}" in names
    return OgcServiceResponse(
        service=service,
        status=AVAILABLE if listed else LAYER_NOT_ANNOUNCED,
        capabilities_url=url,
    )


def _ogc_landing(client: GeoserverClient, base_url: str) -> dict[str, str | bool | None]:
    landing_url = f"{base_url}/ogc/features/v1"
    empty: dict[str, str | bool | None] = {
        "status": UNAVAILABLE,
        "api_url": None,
        "openapi_url": None,
        "documentation_url": None,
        "collections_url": None,
        "conformance_ok": False,
    }
    document, status = _read(client, landing_url, _JSON)
    if status is not None:
        empty["status"] = status
        return empty
    assert document is not None
    payload = _json_object(document.text)
    if payload is None:
        empty["status"] = UNEXPECTED
        empty["api_url"] = landing_url
        return empty
    links = _links(payload)
    api_url = _verified_link(client, base_url, landing_url, links, "self", _JSON) or landing_url
    openapi_url = _verified_link(
        client,
        base_url,
        landing_url,
        links,
        "service-desc",
        "application/vnd.oai.openapi+json",
        expect="openapi",
    ) or _verified_link(
        client,
        base_url,
        landing_url,
        links,
        "service-desc",
        _JSON,
        expect="openapi",
    )
    documentation_url = _verified_link(
        client,
        base_url,
        landing_url,
        links,
        "service-doc",
        "text/html",
        expect="html",
    )
    if documentation_url is not None and documentation_url == openapi_url:
        documentation_url = None
    conformance = _verified_link(client, base_url, landing_url, links, "conformance", _JSON)
    collections_url = _link_href(base_url, landing_url, links, "data", _JSON)
    return {
        "status": AVAILABLE,
        "api_url": api_url,
        "openapi_url": openapi_url,
        "documentation_url": documentation_url,
        "collections_url": collections_url,
        "conformance_ok": conformance is not None,
    }


def _web_url(client: GeoserverClient, base_url: str) -> str | None:
    candidate = authorize_announced_url(base_url, f"{base_url}/web/", base_url)
    if candidate is None:
        return None
    try:
        document = client.inspect_public(candidate, "*/*")
    except (GeoserverTimeout, GeoserverUnavailable, GeoserverUnexpected):
        return None
    if document.status_code == 200:
        return candidate
    if document.status_code not in {301, 302, 303, 307, 308} or document.location is None:
        return None
    if authorize_announced_url(base_url, document.location, candidate) is None:
        return None
    return candidate


def _ogc_api(
    client: GeoserverClient,
    base_url: str,
    workspace: str,
    layer: str,
) -> OgcServiceResponse:
    landing = _ogc_landing(client, base_url)
    if landing["status"] != AVAILABLE:
        return OgcServiceResponse(
            service="OGC_API_FEATURES",
            status=str(landing["status"]),
            api_url=_optional_text(landing["api_url"]),
            openapi_url=_optional_text(landing["openapi_url"]),
            documentation_url=_optional_text(landing["documentation_url"]),
        )
    api_url = _optional_text(landing["api_url"])
    openapi_url = _optional_text(landing["openapi_url"])
    documentation_url = _optional_text(landing["documentation_url"])
    collections_url = landing["collections_url"]
    conformance_ok = landing["conformance_ok"]
    if not conformance_ok or collections_url is None:
        return OgcServiceResponse(
            service="OGC_API_FEATURES",
            status=UNEXPECTED,
            api_url=api_url,
            openapi_url=openapi_url,
            documentation_url=documentation_url,
        )
    if not isinstance(collections_url, str):
        return OgcServiceResponse(
            service="OGC_API_FEATURES",
            status=UNEXPECTED,
            api_url=api_url,
            openapi_url=openapi_url,
            documentation_url=documentation_url,
        )
    collections_document, collections_status = _read(client, collections_url, _JSON)
    if collections_status is not None:
        return OgcServiceResponse(
            service="OGC_API_FEATURES",
            status=collections_status,
            api_url=api_url,
            openapi_url=openapi_url,
            documentation_url=documentation_url,
        )
    assert collections_document is not None
    collections = _json_object(collections_document.text)
    if collections is None or not isinstance(collections.get("collections"), list):
        return OgcServiceResponse(
            service="OGC_API_FEATURES",
            status=UNEXPECTED,
            api_url=api_url,
            openapi_url=openapi_url,
            documentation_url=documentation_url,
        )
    collection = _collection(collections["collections"], workspace, layer)
    if collection is None:
        return OgcServiceResponse(
            service="OGC_API_FEATURES",
            status=LAYER_NOT_ANNOUNCED,
            api_url=api_url,
            openapi_url=openapi_url,
            documentation_url=documentation_url,
        )
    collection_url = _collection_url(client, base_url, collections_url, collection)
    if collection_url is None:
        return OgcServiceResponse(
            service="OGC_API_FEATURES",
            status=UNEXPECTED,
            api_url=api_url,
            openapi_url=openapi_url,
            documentation_url=documentation_url,
        )
    return OgcServiceResponse(
        service="OGC_API_FEATURES",
        status=AVAILABLE,
        api_url=api_url,
        collection_url=collection_url,
        openapi_url=openapi_url,
        documentation_url=documentation_url,
    )


def _collection_url(
    client: GeoserverClient,
    base_url: str,
    collections_url: str,
    collection: dict[str, object],
) -> str | None:
    links = _links(collection)
    html = _verified_link(
        client,
        base_url,
        collections_url,
        links,
        "alternate",
        "text/html",
        expect="html",
    )
    if html is not None:
        return html
    self_url = _verified_link(client, base_url, collections_url, links, "self", _JSON)
    if self_url is not None:
        return self_url
    collection_id = collection.get("id")
    if not isinstance(collection_id, str) or collection_id.strip() == "":
        return None
    candidate = authorize_announced_url(
        base_url,
        f"{collections_url.rstrip('/')}/{collection_id}",
        collections_url,
    )
    if candidate is None:
        return None
    document, status = _read(client, candidate, _JSON)
    if status is not None or document is None:
        return None
    return candidate


def _collection(
    rows: list[object],
    workspace: str,
    layer: str,
) -> dict[str, object] | None:
    wanted = (f"{workspace}:{layer}", layer)
    found: dict[str, object] | None = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        collection_id = row.get("id")
        if collection_id in wanted:
            if collection_id == wanted[0]:
                return row
            found = row
    return found


def _verified_link(
    client: GeoserverClient,
    base_url: str,
    current_url: str,
    links: list[dict[str, str]],
    rel: str,
    preferred_type: str,
    expect: str | None = None,
) -> str | None:
    href = _link_href(base_url, current_url, links, rel, preferred_type)
    if href is None:
        return None
    # GeoServer selects the representation from the announced URL. A narrow
    # Accept header can make its HTML documentation answer HTTP 500.
    document, status = _read(client, href, "*/*")
    if status is not None or document is None:
        return None
    media = document.content_type.lower()
    if expect == "html" and "text/html" not in media:
        return None
    if expect == "openapi" and ("text/html" in media or not _openapi_media(media)):
        return None
    return href


def _openapi_media(media: str) -> bool:
    return "json" in media or "yaml" in media


def _optional_text(value: str | bool | None) -> str | None:
    if isinstance(value, str):
        return value
    return None


def _link_href(
    base_url: str,
    current_url: str,
    links: list[dict[str, str]],
    rel: str,
    preferred_type: str,
) -> str | None:
    chosen: str | None = None
    for link in links:
        if link.get("rel") != rel:
            continue
        href = authorize_announced_url(base_url, link.get("href", ""), current_url)
        if href is None:
            continue
        link_type = link.get("type", "")
        if preferred_type in link_type or link_type == "":
            return href
        if chosen is None:
            chosen = href
    return chosen


def _links(payload: dict[str, object]) -> list[dict[str, str]]:
    rows = payload.get("links")
    if not isinstance(rows, list):
        return []
    links: list[dict[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        href = row.get("href")
        rel = row.get("rel")
        if isinstance(href, str) and isinstance(rel, str):
            links.append(
                {
                    "href": href,
                    "rel": rel,
                    "type": str(row.get("type") or ""),
                }
            )
    return links


def _read(
    client: GeoserverClient,
    url: str,
    accept: str,
) -> tuple[PublicDocument | None, str | None]:
    try:
        document = client.fetch_public(url, accept)
    except GeoserverTimeout:
        return None, TEMPORARY_ERROR
    except GeoserverUnavailable:
        return None, TEMPORARY_ERROR
    except GeoserverRedirect:
        return None, UNEXPECTED
    except GeoserverUnexpected:
        return None, UNEXPECTED
    if document.status_code in {401, 403}:
        return None, UNAUTHORIZED
    if document.status_code == 404:
        return None, UNAVAILABLE
    if document.status_code >= 500:
        return None, TEMPORARY_ERROR
    if document.status_code != 200:
        return None, UNEXPECTED
    return document, None


def _xml_values(text: str, tags: set[str]) -> set[str] | None:
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return None
    if "Capabilities" not in root.tag.rsplit("}", 1)[-1]:
        return None
    values: set[str] = set()
    for element in root.iter():
        if element.tag.rsplit("}", 1)[-1] in tags and element.text and element.text.strip():
            values.add(element.text.strip())
    return values


def _json_object(text: str) -> dict[str, object] | None:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, dict):
        return payload
    return None
