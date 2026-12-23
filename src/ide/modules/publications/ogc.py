"""Discover public OGC services for one published layer.

Checks are unauthenticated. A service that answers only with administrative
credentials is not reported as publicly available. Announced links are used
only when they stay on the authorized GeoServer origin.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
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


VIEWER_CRS = "EPSG:3857"
INFO_FORMAT_JSON = "application/json"
_WMS_CACHE_SECONDS = 30.0
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
_GEOGRAPHIC_CRS = {"EPSG:4326", "CRS:84", "EPSG:4269", "CRS:83"}
_MERCATOR_CRS = {"EPSG:3857", "EPSG:900913", "EPSG:102100", "EPSG:102113", "EPSG:3785"}
_MERCATOR_LIMIT = 20037508.342789244
_MAX_LEGEND_URL = 2048


@dataclass(frozen=True, slots=True)
class WmsLayerOffer:
    """One announced WMS layer and the public query flags inherited from capabilities."""

    crs_supported: bool
    queryable: bool
    legend_url: str | None = None
    extent: tuple[float, float, float, float] | None = None
    extent_crs: str | None = None


@dataclass(frozen=True, slots=True)
class WmsCatalog:
    """Public WMS capabilities reused by the viewer catalog."""

    layers: dict[str, WmsLayerOffer]
    info_formats: tuple[str, ...]


_wms_cache: dict[str, tuple[float, WmsCatalog | str]] = {}


def clear_wms_catalog_cache() -> None:
    """Drop cached public WMS capability reads. Tests use this between cases."""
    _wms_cache.clear()


def wms_capabilities_url(base_url: str, workspace: str) -> str:
    """Return the unauthenticated WMS GetCapabilities URL for one workspace."""
    return f"{base_url}/{workspace}/wms?SERVICE=WMS&VERSION=1.1.1&REQUEST=GetCapabilities"


def wms_service_url(base_url: str, workspace: str) -> str:
    """Return the browser WMS endpoint without GetMap parameters."""
    return f"{base_url}/{workspace}/wms"


def read_wms_offers(
    client: GeoserverClient,
    capabilities_url: str,
    base_url: str | None = None,
) -> tuple[WmsCatalog | None, str | None]:
    """Return announced layers, query flags, legends, extents, and GetFeatureInfo formats.

    The result is cached briefly so the public catalog does not poll GeoServer
    on every viewer load. Administrative credentials are not used.
    """
    cached = _wms_cache.get(capabilities_url)
    now = time.monotonic()
    if cached is not None and now - cached[0] < _WMS_CACHE_SECONDS:
        payload = cached[1]
        if isinstance(payload, str):
            return None, payload
        return payload, None
    document, status = _read(client, capabilities_url, _XML)
    if status is not None:
        _wms_cache[capabilities_url] = (now, status)
        return None, status
    assert document is not None
    offers = _wms_offers(document.text, capabilities_url, base_url or capabilities_url)
    if offers is None:
        _wms_cache[capabilities_url] = (now, UNEXPECTED)
        return None, UNEXPECTED
    _wms_cache[capabilities_url] = (now, offers)
    return offers, None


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


def _wms_offers(text: str, capabilities_url: str, base_url: str) -> WmsCatalog | None:
    try:
        root = ElementTree.fromstring(text)
    except ElementTree.ParseError:
        return None
    if "Capabilities" not in root.tag.rsplit("}", 1)[-1]:
        return None
    offers: dict[str, WmsLayerOffer] = {}
    capability = _child(root, "Capability")
    start = capability if capability is not None else root
    legend_graphic = _legend_graphic_advertised(capability)
    service_url = _wms_get_url(capability, capabilities_url, base_url)
    for layer in _children(start, "Layer"):
        _collect_wms_offers(
            layer,
            set(),
            False,
            None,
            offers,
            capabilities_url,
            base_url,
            service_url,
            legend_graphic,
        )
    return WmsCatalog(layers=offers, info_formats=_info_formats(capability))


def _collect_wms_offers(
    layer: ElementTree.Element,
    inherited: set[str],
    inherited_queryable: bool,
    inherited_extent: tuple[tuple[float, float, float, float], str] | None,
    offers: dict[str, WmsLayerOffer],
    capabilities_url: str,
    base_url: str,
    service_url: str,
    legend_graphic: bool,
) -> None:
    crs = set(inherited)
    crs.update(_direct_crs(layer))
    queryable = _queryable(layer, inherited_queryable)
    extent = _layer_extent(layer) or inherited_extent
    name = _child_text(layer, "Name")
    if name:
        offers[name] = WmsLayerOffer(
            crs_supported=VIEWER_CRS in crs,
            queryable=queryable,
            legend_url=_legend_url(
                layer,
                name,
                capabilities_url,
                base_url,
                service_url,
                legend_graphic,
            ),
            extent=None if extent is None else extent[0],
            extent_crs=None if extent is None else extent[1],
        )
    for child in _children(layer, "Layer"):
        _collect_wms_offers(
            child,
            crs,
            queryable,
            extent,
            offers,
            capabilities_url,
            base_url,
            service_url,
            legend_graphic,
        )


def _queryable(layer: ElementTree.Element, inherited: bool) -> bool:
    raw = layer.attrib.get("queryable")
    if raw is None:
        return inherited
    return raw.strip() in {"1", "true", "True"}


def _info_formats(capability: ElementTree.Element | None) -> tuple[str, ...]:
    if capability is None:
        return ()
    request = _child(capability, "Request")
    if request is None:
        return ()
    feature_info = _child(request, "GetFeatureInfo")
    if feature_info is None:
        return ()
    formats: list[str] = []
    for child in _children(feature_info, "Format"):
        if child.text and child.text.strip():
            formats.append(child.text.strip())
    return tuple(formats)


def _legend_graphic_advertised(capability: ElementTree.Element | None) -> bool:
    if capability is None:
        return False
    request = _child(capability, "Request")
    return request is not None and _child(request, "GetLegendGraphic") is not None


def _wms_get_url(
    capability: ElementTree.Element | None,
    capabilities_url: str,
    base_url: str,
) -> str:
    fallback = capabilities_url.split("?", 1)[0]
    if capability is None:
        return fallback
    request = _child(capability, "Request")
    if request is None:
        return fallback
    for operation in ("GetMap", "GetLegendGraphic", "GetCapabilities"):
        node = _child(request, operation)
        href = _online_href(node) if node is not None else None
        if href is None:
            continue
        authorized = authorize_announced_url(base_url, href, capabilities_url)
        if authorized is not None:
            return authorized.split("?", 1)[0]
    return fallback


def _legend_url(
    layer: ElementTree.Element,
    name: str,
    capabilities_url: str,
    base_url: str,
    service_url: str,
    legend_graphic: bool,
) -> str | None:
    announced = _announced_legend_url(layer, capabilities_url, base_url)
    if announced is not None:
        return announced
    if not legend_graphic:
        return None
    query = urlencode(
        {
            "SERVICE": "WMS",
            "VERSION": "1.1.1",
            "REQUEST": "GetLegendGraphic",
            "FORMAT": "image/png",
            "LAYER": name,
        }
    )
    candidate = f"{service_url}?{query}"
    return _usable_legend_url(base_url, candidate, capabilities_url)


def _announced_legend_url(
    layer: ElementTree.Element,
    capabilities_url: str,
    base_url: str,
) -> str | None:
    for style in _children(layer, "Style"):
        legend = _child(style, "LegendURL")
        if legend is None:
            continue
        href = _online_href(legend)
        if href is None:
            continue
        usable = _usable_legend_url(base_url, href, capabilities_url)
        if usable is not None:
            return usable
    return None


def _usable_legend_url(base_url: str, href: str, current_url: str) -> str | None:
    authorized = authorize_announced_url(base_url, href, current_url)
    if authorized is None or len(authorized) > _MAX_LEGEND_URL:
        return None
    parts = urlsplit(authorized)
    query = {key.upper(): value for key, value in parse_qsl(parts.query, keep_blank_values=True)}
    request = query.get("REQUEST", "")
    if request and request.upper() != "GETLEGENDGRAPHIC":
        return None
    return authorized


def _online_href(element: ElementTree.Element | None) -> str | None:
    if element is None:
        return None
    for child in element.iter():
        if child.tag.rsplit("}", 1)[-1] != "OnlineResource":
            continue
        href = child.attrib.get(_XLINK_HREF) or child.attrib.get("href")
        if href and href.strip():
            return href.strip()
    return None


def _layer_extent(
    layer: ElementTree.Element,
) -> tuple[tuple[float, float, float, float], str] | None:
    geographic = _geographic_extent(layer)
    if geographic is not None:
        return geographic, "EPSG:4326"
    for box in _children(layer, "BoundingBox"):
        parsed = _bounding_box(box)
        if parsed is not None:
            return parsed
    return None


def _geographic_extent(layer: ElementTree.Element) -> tuple[float, float, float, float] | None:
    latlon = _child(layer, "LatLonBoundingBox")
    if latlon is not None:
        parsed = _box_values(latlon)
        if parsed is not None and _valid_geographic(*parsed):
            return parsed
    exo = _child(layer, "EX_GeographicBoundingBox")
    if exo is None:
        return None
    west = _float_text(_child(exo, "westBoundLongitude"))
    east = _float_text(_child(exo, "eastBoundLongitude"))
    south = _float_text(_child(exo, "southBoundLatitude"))
    north = _float_text(_child(exo, "northBoundLatitude"))
    if west is None or east is None or south is None or north is None:
        return None
    parsed = (west, south, east, north)
    return parsed if _valid_geographic(*parsed) else None


def _bounding_box(
    box: ElementTree.Element,
) -> tuple[tuple[float, float, float, float], str] | None:
    parsed = _box_values(box)
    crs = (box.attrib.get("SRS") or box.attrib.get("CRS") or "").strip()
    if parsed is None or crs == "":
        return None
    normalized = crs.upper()
    if normalized in _GEOGRAPHIC_CRS:
        if not _valid_geographic(*parsed):
            return None
        return parsed, "EPSG:4326" if normalized != "CRS:84" else "CRS:84"
    if normalized in _MERCATOR_CRS:
        if not _valid_mercator(*parsed):
            return None
        return parsed, "EPSG:3857" if normalized != "EPSG:900913" else "EPSG:900913"
    return parsed, crs


def _box_values(element: ElementTree.Element) -> tuple[float, float, float, float] | None:
    minx = _float_attr(element, "minx")
    miny = _float_attr(element, "miny")
    maxx = _float_attr(element, "maxx")
    maxy = _float_attr(element, "maxy")
    if minx is None or miny is None or maxx is None or maxy is None:
        return None
    if minx > maxx or miny > maxy:
        return None
    return (minx, miny, maxx, maxy)


def _valid_geographic(west: float, south: float, east: float, north: float) -> bool:
    if not all(math.isfinite(value) for value in (west, south, east, north)):
        return False
    if west < -180 or east > 180 or south < -90 or north > 90:
        return False
    return west <= east and south <= north


def _valid_mercator(minx: float, miny: float, maxx: float, maxy: float) -> bool:
    if not all(math.isfinite(value) for value in (minx, miny, maxx, maxy)):
        return False
    if min(minx, maxx) < -_MERCATOR_LIMIT or max(minx, maxx) > _MERCATOR_LIMIT:
        return False
    return min(miny, maxy) >= -_MERCATOR_LIMIT and max(miny, maxy) <= _MERCATOR_LIMIT


def _float_attr(element: ElementTree.Element, name: str) -> float | None:
    raw = element.attrib.get(name)
    return _as_float(raw)


def _float_text(element: ElementTree.Element | None) -> float | None:
    if element is None:
        return None
    return _as_float(element.text)


def _as_float(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        number = float(value.strip())
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _direct_crs(layer: ElementTree.Element) -> set[str]:
    values: set[str] = set()
    for child in list(layer):
        tag = child.tag.rsplit("}", 1)[-1]
        if tag in {"SRS", "CRS"} and child.text and child.text.strip():
            values.add(child.text.strip())
    return values


def _child(element: ElementTree.Element, name: str) -> ElementTree.Element | None:
    for child in list(element):
        if child.tag.rsplit("}", 1)[-1] == name:
            return child
    return None


def _children(element: ElementTree.Element, name: str) -> list[ElementTree.Element]:
    return [child for child in list(element) if child.tag.rsplit("}", 1)[-1] == name]


def _child_text(element: ElementTree.Element, name: str) -> str | None:
    child = _child(element, name)
    if child is None or child.text is None:
        return None
    text = child.text.strip()
    return text or None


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
