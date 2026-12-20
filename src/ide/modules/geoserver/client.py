"""GeoServer REST client used only by the backend.

TLS verification stays enabled. Redirects are not followed, so credentials
cannot be forwarded to another host. Passwords are not written to logs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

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


class GeoserverClient(Protocol):
    """Read-only GeoServer REST operations."""

    def probe(self, base_url: str, username: str, password: str) -> GeoserverProbe:
        """Check reachability and authentication."""

    def list_workspaces(self, base_url: str, username: str, password: str) -> list[str]:
        """Return workspace names. This call does not create or change them."""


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

    def _get(self, base_url: str, path: str, username: str, password: str) -> object:
        url = f"{base_url}{path}"
        try:
            with httpx.Client(
                timeout=self._timeout,
                follow_redirects=False,
                verify=True,
                transport=self._transport,
            ) as client:
                response = client.get(
                    url,
                    auth=(username, password),
                    headers={"Accept": "application/json"},
                )
        except httpx.TimeoutException as exc:
            logger.warning("GeoServer request timed out.")
            raise GeoserverTimeout from exc
        except httpx.HTTPError as exc:
            logger.warning("GeoServer request failed.")
            raise GeoserverUnavailable from exc
        if response.is_redirect:
            logger.warning("GeoServer returned a redirect that was not followed.")
            raise GeoserverRedirect
        if response.status_code in {401, 403}:
            logger.warning("GeoServer rejected the credentials.")
            raise GeoserverAuthFailed
        if response.status_code != 200:
            logger.warning("GeoServer returned HTTP %s.", response.status_code)
            raise GeoserverUnexpected
        try:
            return response.json()
        except ValueError as exc:
            raise GeoserverUnexpected from exc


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
