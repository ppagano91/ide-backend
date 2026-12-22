"""GeoServer instance administration tests. They do not call a real GeoServer."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from access_support import grant_roles
from ide.main import create_app
from ide.modules.auth.jwks import JwksClient
from ide.modules.data_sources.destinations import DestinationNotAllowed, DestinationPolicy
from ide.modules.data_sources.secrets import LocalEncryptedStore
from ide.modules.geoserver.client import (
    GeoserverAuthFailed,
    GeoserverProbe,
    GeoserverRedirect,
    GeoserverTimeout,
    GeoserverUnavailable,
    GeoserverUnexpected,
    HttpxGeoserverClient,
    PublicDocument,
)
from ide.modules.geoserver.destinations import normalize_base_url
from ide.modules.geoserver.models import GeoserverInstance
from ide.modules.geoserver.router import get_geoserver_service
from ide.modules.geoserver.service import GeoserverService
from test_auth import JWK_A, _claims, _settings, _token

ALLOWED = ("203.0.113.20:8080", "127.0.0.1:8080")
SECRET = "geoserver-secret-value"
ROLE = "ide-geoserver-manager"


class MemoryRepository:
    def __init__(self) -> None:
        self.rows: dict[int, GeoserverInstance] = {}
        self._next = 1

    def list_instances(self, *, limit: int, offset: int) -> tuple[list[GeoserverInstance], int]:
        ordered = [self.rows[key] for key in sorted(self.rows)]
        return ordered[offset : offset + limit], len(ordered)

    def get(self, instance_id: int) -> GeoserverInstance | None:
        return self.rows.get(instance_id)

    def find_name(self, name: str) -> GeoserverInstance | None:
        return next((row for row in self.rows.values() if row.name == name), None)

    def find_url(self, base_url: str) -> GeoserverInstance | None:
        return next((row for row in self.rows.values() if row.base_url == base_url), None)

    def add(self, instance: GeoserverInstance) -> GeoserverInstance:
        now = datetime.now(UTC)
        instance.id = self._next
        instance.created_at = now
        instance.updated_at = now
        self.rows[instance.id] = instance
        self._next += 1
        return instance

    def save(self, instance: GeoserverInstance) -> GeoserverInstance:
        instance.updated_at = datetime.now(UTC)
        self.rows[instance.id] = instance
        return instance


class FakeClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str]] = []
        self.mode = "ok"
        self.workspaces = ["cadastre", "cite"]
        self.ogc_api = True
        self.service_doc = True
        self.openapi = True
        self.html_status = 200
        self.html_type = "text/html"
        self.web_location = "/geoserver/web/?0"
        self.foreign_web = False

    def probe(self, base_url: str, username: str, password: str) -> GeoserverProbe:
        self.calls.append(("probe", base_url, username, password))
        self._maybe_fail()
        return GeoserverProbe(version="2.25.2")

    def list_workspaces(self, base_url: str, username: str, password: str) -> list[str]:
        self.calls.append(("workspaces", base_url, username, password))
        self._maybe_fail()
        return list(self.workspaces)

    def fetch_public(self, url: str, accept: str) -> PublicDocument:
        document = self.inspect_public(url, accept)
        if 300 <= document.status_code < 400:
            raise GeoserverRedirect
        return document

    def inspect_public(self, url: str, accept: str) -> PublicDocument:
        del accept
        if url.rstrip("/").endswith("/web"):
            location = (
                "http://169.254.169.254/"
                if self.foreign_web
                else f"http://203.0.113.20:8080{self.web_location}"
            )
            return PublicDocument(302, "text/html", "", location)
        if not self.ogc_api or "/ogc/features/v1" not in url:
            return PublicDocument(404, "text/plain", "missing")
        base = "http://203.0.113.20:8080/geoserver/ogc/features/v1"
        if url.rstrip("/").endswith("/ogc/features/v1") or "/ogc/features/v1?" in url:
            links = [
                {"href": f"{base}?f=application/json", "rel": "self", "type": "application/json"},
                {
                    "href": f"{base}/conformance?f=application/json",
                    "rel": "conformance",
                    "type": "application/json",
                },
                {
                    "href": f"{base}/collections?f=application/json",
                    "rel": "data",
                    "type": "application/json",
                },
            ]
            if self.openapi:
                links.append(
                    {
                        "href": f"{base}/openapi?f=application/json",
                        "rel": "service-desc",
                        "type": "application/vnd.oai.openapi+json",
                    }
                )
            if self.service_doc:
                links.append(
                    {
                        "href": f"{base}/openapi?f=text/html",
                        "rel": "service-doc",
                        "type": "text/html",
                    }
                )
            return PublicDocument(200, "application/json", json.dumps({"links": links}))
        if "/conformance" in url:
            return PublicDocument(200, "application/json", '{"conformsTo":[]}')
        if "/openapi" in url and "text/html" in url:
            return PublicDocument(self.html_status, self.html_type, "<html>docs</html>")
        if "/openapi" in url:
            return PublicDocument(200, "application/json", '{"openapi":"3.0.0"}')
        return PublicDocument(404, "text/plain", "missing")

    def _maybe_fail(self) -> None:
        if self.mode == "auth":
            raise GeoserverAuthFailed
        if self.mode == "timeout":
            raise GeoserverTimeout
        if self.mode == "down":
            raise GeoserverUnavailable


class JwksEndpoint:
    def transport(self) -> httpx.MockTransport:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"keys": [JWK_A]})

        return httpx.MockTransport(handler)


def _body(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "principal",
        "base_url": "http://203.0.113.20:8080/geoserver",
        "username": "admin",
        "password": SECRET,
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def api(tmp_path) -> Iterator[tuple[TestClient, MemoryRepository, FakeClient]]:
    settings = _settings(
        geoserver_allowed_targets=ALLOWED,
        auth_permission_roles={"geoserver:manage": [ROLE]},
    )
    application = create_app(settings)
    repository = MemoryRepository()
    client = FakeClient()
    store = LocalEncryptedStore(tmp_path, bytes(range(32)))
    grant_roles(application, settings.auth_permission_roles)
    application.state.jwks_client = JwksClient(
        "https://idp.example/realms/ide/protocol/openid-connect/certs",
        timeout_seconds=1,
        cache_seconds=300,
        transport=JwksEndpoint().transport(),
    )
    service = GeoserverService(
        repository,  # type: ignore[arg-type]
        DestinationPolicy.from_entries(settings.geoserver_allowed_targets),
        store,  # type: ignore[arg-type]
        client,  # type: ignore[arg-type]
    )
    application.dependency_overrides[get_geoserver_service] = lambda: service
    with TestClient(application) as test_client:
        yield test_client, repository, client


def _auth(roles: list[str] | None = None) -> dict[str, str]:
    claims = _claims(realm_access={"roles": [ROLE] if roles is None else roles})
    return {"Authorization": f"Bearer {_token(claims)}"}


def test_registration_requires_authentication(api) -> None:
    test_client, _repository, client = api
    response = test_client.post("/api/v1/geoserver/instances", json=_body())
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"
    assert client.calls == []


def test_authenticated_user_without_permission_is_forbidden(api) -> None:
    test_client, _repository, _client = api
    response = test_client.get("/api/v1/geoserver/instances", headers=_auth([]))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"


def test_register_lists_and_hides_the_secret(api) -> None:
    test_client, repository, _client = api
    created = test_client.post("/api/v1/geoserver/instances", json=_body(), headers=_auth())
    assert created.status_code == 201
    body = created.json()
    assert body["is_active"] is False
    assert body["availability_status"] == "UNKNOWN"
    assert body["username"] == "admin"
    assert body["base_url"] == "http://203.0.113.20:8080/geoserver"
    assert "password" not in body
    assert "credential_reference" not in body
    assert SECRET not in created.text
    stored = repository.rows[body["id"]]
    assert stored.credential_reference is not None
    assert SECRET not in stored.credential_reference
    listed = test_client.get("/api/v1/geoserver/instances", headers=_auth())
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert SECRET not in listed.text
    detail = test_client.get(f"/api/v1/geoserver/instances/{body['id']}", headers=_auth())
    assert detail.status_code == 200
    assert "credential_reference" not in detail.json()
    assert SECRET not in detail.text


def test_url_and_destination_validation(api) -> None:
    test_client, _repository, client = api
    headers = _auth()
    rejected = [
        "http://geoserver.example:8080/geoserver",
        "http://admin:secret@203.0.113.20:8080/geoserver",
        "http://203.0.113.20:8080/geoserver?x=1",
        "ftp://203.0.113.20:8080/geoserver",
        "http://203.0.113.99:8080/geoserver",
        "http://169.254.169.254/geoserver",
    ]
    for base_url in rejected:
        response = test_client.post(
            "/api/v1/geoserver/instances",
            json=_body(base_url=base_url),
            headers=headers,
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "destination_not_allowed"
        assert SECRET not in response.text
    assert client.calls == []


def test_verify_success_auth_failure_timeout_and_unavailable(api, caplog) -> None:
    test_client, repository, client = api
    headers = _auth()
    created = test_client.post("/api/v1/geoserver/instances", json=_body(), headers=headers)
    instance_id = created.json()["id"]
    verified = test_client.post(
        f"/api/v1/geoserver/instances/{instance_id}/verify",
        headers=headers,
    )
    assert verified.status_code == 200
    assert verified.json() == {"reachable": True, "authenticated": True, "version": "2.25.2"}
    assert repository.rows[instance_id].availability_status == "AVAILABLE"
    assert SECRET not in verified.text
    assert SECRET not in caplog.text

    client.mode = "auth"
    failed = test_client.post(
        f"/api/v1/geoserver/instances/{instance_id}/verify",
        headers=headers,
    )
    assert failed.status_code == 422
    assert failed.json()["error"]["code"] == "authentication_failed"
    assert repository.rows[instance_id].is_active is False
    assert SECRET not in failed.text

    client.mode = "timeout"
    timed = test_client.post(
        f"/api/v1/geoserver/instances/{instance_id}/verify",
        headers=headers,
    )
    assert timed.status_code == 422
    assert timed.json()["error"]["code"] == "geoserver_timeout"

    client.mode = "down"
    down = test_client.post(
        f"/api/v1/geoserver/instances/{instance_id}/verify",
        headers=headers,
    )
    assert down.status_code == 422
    assert down.json()["error"]["code"] == "connectivity_failed"


def test_workspaces_are_read_only(api) -> None:
    test_client, _repository, client = api
    headers = _auth()
    created = test_client.post("/api/v1/geoserver/instances", json=_body(), headers=headers)
    instance_id = created.json()["id"]
    response = test_client.get(
        f"/api/v1/geoserver/instances/{instance_id}/workspaces",
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json() == {"items": ["cadastre", "cite"]}
    assert client.calls[-1][0] == "workspaces"
    assert SECRET not in response.text


def test_update_credential_and_activation(api) -> None:
    test_client, repository, client = api
    headers = _auth()
    created = test_client.post("/api/v1/geoserver/instances", json=_body(), headers=headers)
    instance_id = created.json()["id"]
    updated = test_client.patch(
        f"/api/v1/geoserver/instances/{instance_id}",
        json={"name": "catalogo"},
        headers=headers,
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "catalogo"
    activated = test_client.patch(
        f"/api/v1/geoserver/instances/{instance_id}/status",
        json={"is_active": True},
        headers=headers,
    )
    assert activated.status_code == 200
    assert activated.json()["is_active"] is True
    replaced = test_client.post(
        f"/api/v1/geoserver/instances/{instance_id}/credential",
        json={"password": "rotated-secret"},
        headers=headers,
    )
    assert replaced.status_code == 200
    assert replaced.json()["is_active"] is False
    assert "rotated-secret" not in replaced.text
    assert "password" not in replaced.json()
    deactivated = test_client.patch(
        f"/api/v1/geoserver/instances/{instance_id}/status",
        json={"is_active": False},
        headers=headers,
    )
    assert deactivated.status_code == 200
    assert deactivated.json()["is_active"] is False
    assert repository.rows[instance_id].credential_reference is not None
    assert client.calls


def test_normalize_rejects_hostnames_and_accepts_allowlisted_http() -> None:
    policy = DestinationPolicy.from_entries(ALLOWED)
    assert (
        normalize_base_url("http://127.0.0.1:8080/geoserver/", policy)
        == "http://127.0.0.1:8080/geoserver"
    )
    with pytest.raises(DestinationNotAllowed):
        normalize_base_url("https://geo.example/geoserver", policy)


def test_http_client_handles_auth_timeout_redirect_and_omits_secrets(caplog) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert SECRET not in str(request.url)
        if request.url.path.endswith("/about/version.json"):
            if request.headers.get("authorization") is None:
                return httpx.Response(401)
            return httpx.Response(
                200,
                json={"about": {"resource": [{"@name": "GeoServer", "Version": "2.24.0"}]}},
            )
        if request.url.path.endswith("/workspaces.json"):
            return httpx.Response(200, json={"workspaces": {"workspace": [{"name": "topp"}]}})
        return httpx.Response(404)

    client = HttpxGeoserverClient(1.0, transport=httpx.MockTransport(handler))
    probe = client.probe("http://127.0.0.1:8080/geoserver", "admin", SECRET)
    assert probe.version == "2.24.0"
    assert client.list_workspaces("http://127.0.0.1:8080/geoserver", "admin", SECRET) == ["topp"]
    assert SECRET not in caplog.text

    def unauthorized(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    failing = HttpxGeoserverClient(1.0, transport=httpx.MockTransport(unauthorized))
    with pytest.raises(GeoserverAuthFailed):
        failing.probe("http://127.0.0.1:8080/geoserver", "admin", SECRET)
    assert SECRET not in caplog.text

    def redirect(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://169.254.169.254/"})

    redirected = HttpxGeoserverClient(1.0, transport=httpx.MockTransport(redirect))
    with pytest.raises(GeoserverRedirect):
        redirected.probe("http://127.0.0.1:8080/geoserver", "admin", SECRET)

    def timeout(_request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("slow")

    slow = HttpxGeoserverClient(1.0, transport=httpx.MockTransport(timeout))
    with pytest.raises(GeoserverTimeout):
        slow.probe("http://127.0.0.1:8080/geoserver", "admin", SECRET)

    def public(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") is None
        if request.url.path.endswith("/wms"):
            return httpx.Response(
                200, text="<Capabilities><Name>manzanas_caba</Name></Capabilities>"
            )
        return httpx.Response(404)

    reader = HttpxGeoserverClient(1.0, transport=httpx.MockTransport(public))
    document = reader.fetch_public(
        "http://127.0.0.1:8080/geoserver/ide/wms?service=WMS&request=GetCapabilities",
        "application/xml",
    )
    assert document.status_code == 200
    assert "manzanas_caba" in document.text
    with pytest.raises(GeoserverUnexpected):
        reader.fetch_public("file:///etc/passwd", "application/xml")
    with pytest.raises(GeoserverUnexpected):
        reader.fetch_public(
            "http://admin:secret@127.0.0.1:8080/geoserver/ide/wms", "application/xml"
        )


def _registered(test_client: TestClient) -> int:
    created = test_client.post("/api/v1/geoserver/instances", json=_body(), headers=_auth())
    assert created.status_code == 201
    return created.json()["id"]


def test_instance_access_returns_verified_external_links(api) -> None:
    test_client, _repository, client = api
    instance_id = _registered(test_client)
    response = test_client.get(
        f"/api/v1/geoserver/instances/{instance_id}/access",
        headers=_auth(),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["web_url"] == "http://203.0.113.20:8080/geoserver/web/"
    assert body["ogc_api_status"] == "AVAILABLE"
    assert body["documentation_url"].endswith("/openapi?f=text/html")
    assert body["openapi_url"].endswith("/openapi?f=application/json")
    assert body["documentation_url"] != body["openapi_url"]
    assert "password" not in response.text
    assert SECRET not in response.text
    assert client.calls == []


def test_instance_access_hides_missing_html_and_rejects_foreign_redirects(api) -> None:
    test_client, _repository, client = api
    instance_id = _registered(test_client)
    client.html_status = 500
    client.html_type = "application/json"
    failed = test_client.get(
        f"/api/v1/geoserver/instances/{instance_id}/access",
        headers=_auth(),
    )
    assert failed.status_code == 200
    assert failed.json()["documentation_url"] is None
    assert failed.json()["openapi_url"].endswith("/openapi?f=application/json")
    client.html_status = 200
    client.html_type = "application/json"
    substituted = test_client.get(
        f"/api/v1/geoserver/instances/{instance_id}/access",
        headers=_auth(),
    )
    assert substituted.json()["documentation_url"] is None
    client.foreign_web = True
    foreign = test_client.get(
        f"/api/v1/geoserver/instances/{instance_id}/access",
        headers=_auth(),
    )
    assert foreign.json()["web_url"] is None
    assert "169.254.169.254" not in foreign.text
    client.ogc_api = False
    absent = test_client.get(
        f"/api/v1/geoserver/instances/{instance_id}/access",
        headers=_auth(),
    )
    assert absent.json()["ogc_api_status"] == "UNAVAILABLE"
    assert absent.json()["documentation_url"] is None
    anonymous = test_client.get(f"/api/v1/geoserver/instances/{instance_id}/access")
    assert anonymous.status_code == 401
    forbidden = test_client.get(
        f"/api/v1/geoserver/instances/{instance_id}/access",
        headers=_auth([]),
    )
    assert forbidden.status_code == 403
