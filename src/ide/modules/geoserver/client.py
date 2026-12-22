"""GeoServer REST client used only by the backend.

TLS verification stays enabled. Redirects are not followed, so credentials
cannot be forwarded to another host. Passwords are not written to logs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger(__name__)


class GeoserverUnavailable(Exception):
    """The instance did not answer within the configured timeout or at all."""


class GeoserverTimeout(GeoserverUnavailable):
    """The instance did not answer before the timeout."""


class GeoserverAuthFailed(Exception):
    """The instance rejected the stored credentials."""


class GeoserverRedirect(Exception):
    """The instance answered with a redirect that will not be followed."""


class GeoserverUnexpected(Exception):
    """The instance answered, but not with a usable catalog response."""


@dataclass(frozen=True, slots=True)
class GeoserverProbe:
    """Successful catalog check. ``version`` is absent when GeoServer omits it."""

    version: str | None


@dataclass(frozen=True, slots=True)
class PublicDocument:
    """Unauthenticated GeoServer response used to judge public OGC availability."""

    status_code: int
    content_type: str
    text: str
    location: str | None = None


class GeoserverClient(Protocol):
    """GeoServer REST operations used by instance checks and publication."""

    def probe(self, base_url: str, username: str, password: str) -> GeoserverProbe:
        """Check reachability and authentication."""

    def list_workspaces(self, base_url: str, username: str, password: str) -> list[str]:
        """Return workspace names. This call does not create or change them."""

    def workspace_exists(self, base_url: str, username: str, password: str, workspace: str) -> bool:
        """Return whether the workspace already exists. This call does not create it."""

    def list_datastores(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
    ) -> list[str]:
        """Return datastore names in one workspace. This call does not change them."""

    def get_datastore(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
    ) -> dict[str, str] | None:
        """Return non-secret datastore connection fields, or none when absent."""

    def create_datastore(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
        connection: dict[str, str],
    ) -> None:
        """Create one PostGIS datastore. The password stays in the request body."""

    def list_feature_types(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
    ) -> list[str]:
        """Return feature type names in one datastore."""

    def get_feature_type(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
        feature_type: str,
    ) -> dict[str, str] | None:
        """Return a published feature type, or none when it is absent."""

    def get_layer(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        layer: str,
    ) -> dict[str, str] | None:
        """Return a published layer, or none when it is absent."""

    def create_feature_type(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
        feature_type: str,
        native_name: str,
        srs: str,
    ) -> None:
        """Publish one feature type. This call does not overwrite an existing layer."""

    def delete_feature_type(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
        feature_type: str,
    ) -> None:
        """Remove a feature type created by the current publication attempt."""

    def delete_datastore(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
    ) -> None:
        """Remove an empty datastore created by the current publication attempt."""

    def service_lists_layer(
        self,
        base_url: str,
        workspace: str,
        layer: str,
        service: str,
    ) -> bool:
        """Return whether an unauthenticated GetCapabilities lists the layer."""

    def fetch_public(self, url: str, accept: str) -> PublicDocument:
        """Read one public URL without credentials and without following redirects."""

    def inspect_public(self, url: str, accept: str) -> PublicDocument:
        """Read one public URL and keep a redirect status without following it."""


class HttpxGeoserverClient:
    """Call GeoServer REST with an explicit timeout and no redirect following."""

    def __init__(
        self,
        timeout_seconds: float,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._timeout = timeout_seconds
        self._transport = transport

    def probe(self, base_url: str, username: str, password: str) -> GeoserverProbe:
        payload = self._get(base_url, "/rest/about/version.json", username, password)
        return GeoserverProbe(version=_version(payload))

    def list_workspaces(self, base_url: str, username: str, password: str) -> list[str]:
        payload = self._get(base_url, "/rest/workspaces.json", username, password)
        return _workspace_names(payload)

    def workspace_exists(self, base_url: str, username: str, password: str, workspace: str) -> bool:
        response = self._send(
            "GET",
            base_url,
            f"/rest/workspaces/{workspace}.json",
            username,
            password,
        )
        if response.status_code == 404:
            return False
        self._require_ok(response)
        return True

    def list_datastores(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
    ) -> list[str]:
        response = self._send(
            "GET",
            base_url,
            f"/rest/workspaces/{workspace}/datastores.json",
            username,
            password,
        )
        if response.status_code == 404:
            return []
        return _named_items(self._json(response), "dataStores", "dataStore")

    def get_datastore(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
    ) -> dict[str, str] | None:
        response = self._send(
            "GET",
            base_url,
            f"/rest/workspaces/{workspace}/datastores/{datastore}.json",
            username,
            password,
        )
        if response.status_code == 404:
            return None
        payload = self._json(response)
        return _datastore_fields(payload)

    def create_datastore(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
        connection: dict[str, str],
    ) -> None:
        body = {
            "dataStore": {
                "name": datastore,
                "connectionParameters": {
                    "entry": [{"@key": key, "$": value} for key, value in connection.items()]
                },
            }
        }
        response = self._send(
            "POST",
            base_url,
            f"/rest/workspaces/{workspace}/datastores",
            username,
            password,
            json_body=body,
        )
        if response.status_code not in {200, 201}:
            self._require_ok(response)

    def list_feature_types(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
    ) -> list[str]:
        response = self._send(
            "GET",
            base_url,
            f"/rest/workspaces/{workspace}/datastores/{datastore}/featuretypes.json",
            username,
            password,
        )
        if response.status_code == 404:
            return []
        return _feature_type_names(self._json(response))

    def get_feature_type(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
        feature_type: str,
    ) -> dict[str, str] | None:
        response = self._send(
            "GET",
            base_url,
            (
                f"/rest/workspaces/{workspace}/datastores/{datastore}"
                f"/featuretypes/{feature_type}.json"
            ),
            username,
            password,
        )
        if response.status_code == 404:
            return None
        return _feature_type_fields(self._json(response))

    def get_layer(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        layer: str,
    ) -> dict[str, str] | None:
        response = self._send(
            "GET",
            base_url,
            f"/rest/layers/{workspace}:{layer}.json",
            username,
            password,
        )
        if response.status_code == 404:
            return None
        return _layer_fields(self._json(response))

    def create_feature_type(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
        feature_type: str,
        native_name: str,
        srs: str,
    ) -> None:
        body = {
            "featureType": {
                "name": feature_type,
                "nativeName": native_name,
                "srs": srs,
                "enabled": True,
            }
        }
        response = self._send(
            "POST",
            base_url,
            f"/rest/workspaces/{workspace}/datastores/{datastore}/featuretypes",
            username,
            password,
            json_body=body,
        )
        if response.status_code not in {200, 201}:
            self._require_ok(response)

    def delete_feature_type(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
        feature_type: str,
    ) -> None:
        response = self._send(
            "DELETE",
            base_url,
            (
                f"/rest/workspaces/{workspace}/datastores/{datastore}"
                f"/featuretypes/{feature_type}?recurse=false"
            ),
            username,
            password,
        )
        if response.status_code not in {200, 404}:
            self._require_ok(response)

    def delete_datastore(
        self,
        base_url: str,
        username: str,
        password: str,
        workspace: str,
        datastore: str,
    ) -> None:
        response = self._send(
            "DELETE",
            base_url,
            f"/rest/workspaces/{workspace}/datastores/{datastore}?recurse=false",
            username,
            password,
        )
        if response.status_code not in {200, 404}:
            self._require_ok(response)

    def service_lists_layer(
        self,
        base_url: str,
        workspace: str,
        layer: str,
        service: str,
    ) -> bool:
        path = f"/{workspace}/ows?service={service}&request=GetCapabilities"
        response = self._send("GET", base_url, path, None, None, accept="application/xml")
        if response.status_code != 200:
            return False
        qualified = f"{workspace}:{layer}"
        return qualified in response.text or f"<Name>{layer}</Name>" in response.text

    def fetch_public(self, url: str, accept: str) -> PublicDocument:
        document = self.inspect_public(url, accept)
        if 300 <= document.status_code < 400:
            logger.warning("GeoServer returned a redirect that was not followed.")
            raise GeoserverRedirect
        return document

    def inspect_public(self, url: str, accept: str) -> PublicDocument:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or parts.hostname is None
            or parts.username is not None
            or parts.password is not None
        ):
            raise GeoserverUnexpected
        try:
            with httpx.Client(
                timeout=self._timeout,
                follow_redirects=False,
                verify=True,
                transport=self._transport,
            ) as client:
                response = client.get(url, headers={"Accept": accept})
        except httpx.TimeoutException as exc:
            logger.warning("GeoServer request timed out.")
            raise GeoserverTimeout from exc
        except httpx.HTTPError as exc:
            logger.warning("GeoServer request failed.")
            raise GeoserverUnavailable from exc
        if len(response.content) > 2_000_000:
            raise GeoserverUnexpected
        location = response.headers.get("location")
        return PublicDocument(
            status_code=response.status_code,
            content_type=response.headers.get("content-type", ""),
            text=response.text,
            location=location,
        )

    def _get(self, base_url: str, path: str, username: str, password: str) -> object:
        response = self._send("GET", base_url, path, username, password)
        return self._json(response)

    def _json(self, response: httpx.Response) -> object:
        self._require_ok(response)
        try:
            return response.json()
        except ValueError as exc:
            raise GeoserverUnexpected from exc

    def _require_ok(self, response: httpx.Response) -> None:
        if response.is_redirect:
            logger.warning("GeoServer returned a redirect that was not followed.")
            raise GeoserverRedirect
        if response.status_code in {401, 403}:
            logger.warning("GeoServer rejected the credentials.")
            raise GeoserverAuthFailed
        if response.status_code != 200:
            logger.warning("GeoServer returned HTTP %s.", response.status_code)
            raise GeoserverUnexpected

    def _send(
        self,
        method: str,
        base_url: str,
        path: str,
        username: str | None,
        password: str | None,
        *,
        json_body: object | None = None,
        accept: str = "application/json",
    ) -> httpx.Response:
        url = f"{base_url}{path}"
        auth = None if username is None or password is None else (username, password)
        headers = {"Accept": accept}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        try:
            with httpx.Client(
                timeout=self._timeout,
                follow_redirects=False,
                verify=True,
                transport=self._transport,
            ) as client:
                return client.request(
                    method,
                    url,
                    auth=auth,
                    headers=headers,
                    json=json_body,
                )
        except httpx.TimeoutException as exc:
            logger.warning("GeoServer request timed out.")
            raise GeoserverTimeout from exc
        except httpx.HTTPError as exc:
            logger.warning("GeoServer request failed.")
            raise GeoserverUnavailable from exc


def _version(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    about = payload.get("about")
    if not isinstance(about, dict):
        return None
    resource = about.get("resource")
    rows = resource if isinstance(resource, list) else [resource]
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("@name") or row.get("name") or "")
        version = row.get("Version") or row.get("version")
        if name.casefold() == "geoserver" and isinstance(version, str) and version.strip():
            return version.strip()
    return None


def _workspace_names(payload: object) -> list[str]:
    if not isinstance(payload, dict):
        raise GeoserverUnexpected
    workspaces = payload.get("workspaces")
    if workspaces in ({}, None, ""):
        return []
    if not isinstance(workspaces, dict):
        raise GeoserverUnexpected
    items = workspaces.get("workspace")
    if items is None:
        return []
    rows = items if isinstance(items, list) else [items]
    names: list[str] = []
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"].strip():
            names.append(row["name"].strip())
    return names


def _datastore_fields(payload: object) -> dict[str, str]:
    if not isinstance(payload, dict) or not isinstance(payload.get("dataStore"), dict):
        raise GeoserverUnexpected
    store = payload["dataStore"]
    fields = {"name": str(store.get("name") or "")}
    params = store.get("connectionParameters")
    entries: list[object] = []
    if isinstance(params, dict):
        raw = params.get("entry")
        if isinstance(raw, list):
            entries = raw
        elif isinstance(raw, dict):
            entries = [raw]
        else:
            entries = [{"@key": key, "$": value} for key, value in params.items() if key != "entry"]
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("@key") or entry.get("key") or "")
        value = entry.get("$") if "$" in entry else entry.get("value")
        if key and key.casefold() not in {"passwd", "password"} and value is not None:
            fields[key] = str(value)
    return fields


def _named_items(payload: object, group: str, item: str) -> list[str]:
    if not isinstance(payload, dict):
        raise GeoserverUnexpected
    container = payload.get(group)
    if container in ({}, None, ""):
        return []
    if not isinstance(container, dict):
        raise GeoserverUnexpected
    rows = container.get(item)
    if rows is None:
        return []
    entries = rows if isinstance(rows, list) else [rows]
    names: list[str] = []
    for row in entries:
        if isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"].strip():
            names.append(row["name"].strip())
        elif isinstance(row, str) and row.strip():
            names.append(row.strip())
    return names


def _feature_type_names(payload: object) -> list[str]:
    if not isinstance(payload, dict):
        raise GeoserverUnexpected
    feature_types = payload.get("featureTypes")
    if feature_types in ({}, None, ""):
        return []
    if not isinstance(feature_types, dict):
        raise GeoserverUnexpected
    items = feature_types.get("featureType")
    if items is None:
        return []
    rows = items if isinstance(items, list) else [items]
    names: list[str] = []
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"].strip():
            names.append(row["name"].strip())
        elif isinstance(row, str) and row.strip():
            names.append(row.strip())
    return names


def _layer_fields(payload: object) -> dict[str, str]:
    if not isinstance(payload, dict) or not isinstance(payload.get("layer"), dict):
        raise GeoserverUnexpected
    layer = payload["layer"]
    resource = layer.get("resource")
    resource_name = ""
    if isinstance(resource, dict):
        resource_name = str(resource.get("name") or "")
    elif isinstance(resource, str):
        resource_name = resource
    return {
        "name": str(layer.get("name") or ""),
        "resource": resource_name,
    }


def _feature_type_fields(payload: object) -> dict[str, str]:
    if not isinstance(payload, dict) or not isinstance(payload.get("featureType"), dict):
        raise GeoserverUnexpected
    feature = payload["featureType"]
    return {
        "name": str(feature.get("name") or ""),
        "nativeName": str(feature.get("nativeName") or ""),
        "srs": str(feature.get("srs") or ""),
    }
