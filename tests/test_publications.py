"""Dataset publication tests. They do not call GeoServer or an external database."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from access_support import grant_roles
from ide.main import create_app
from ide.modules.auth.jwks import JwksClient
from ide.modules.data_sources.destinations import DestinationPolicy
from ide.modules.data_sources.secrets import LocalEncryptedStore
from ide.modules.geoserver.client import GeoserverProbe, GeoserverUnavailable, PublicDocument
from ide.modules.geoserver.models import DatasetPublication, GeoserverInstance
from ide.modules.publications.geometry import PublishableGeometry
from ide.modules.publications.router import get_publication_service
from ide.modules.publications.service import PublicationService
from test_auth import JWK_A, _claims, _settings, _token

ROLE = "ide-publication-manager"
GEO_SECRET = "geoserver-secret-value"
STORE_SECRET = "datastore-secret-value"
SOURCE_SECRET = "source-secret-value"


class MemoryPublicationRepository:
    def __init__(self) -> None:
        self.datasets: dict[int, object] = {}
        self.instances: dict[int, GeoserverInstance] = {}
        self.publications: dict[int, DatasetPublication] = {}
        self.enabled = {1: {"catastro"}}
        self.fail_delete = False
        self._next = 1

    def get_dataset(self, dataset_id: int) -> object | None:
        return self.datasets.get(dataset_id)

    def get_instance(self, instance_id: int) -> GeoserverInstance | None:
        return self.instances.get(instance_id)

    def list_targets(self) -> list[GeoserverInstance]:
        return [
            row
            for row in self.instances.values()
            if row.is_active and row.availability_status == "AVAILABLE"
        ]

    def schema_enabled(self, source_id: int, schema_name: str) -> bool:
        return schema_name in self.enabled.get(source_id, set())

    def list_for_dataset(self, dataset_id: int) -> list[DatasetPublication]:
        return [row for row in self.publications.values() if row.dataset_id == dataset_id]

    def get(self, publication_id: int) -> DatasetPublication | None:
        return self.publications.get(publication_id)

    def list_viewer_candidates(self) -> list[DatasetPublication]:
        rows = []
        for publication in self.publications.values():
            dataset = self.datasets.get(publication.dataset_id)
            instance = self.instances.get(publication.geoserver_id)
            if dataset is None or instance is None:
                continue
            resource = dataset.resource
            source = resource.source
            if (
                dataset.status == "ACTIVE"
                and dataset.visibility == "PUBLIC"
                and publication.is_active
                and publication.validation_status == "VALID"
                and resource.is_active
                and source.is_active
                and instance.is_active
            ):
                rows.append(publication)
        rows.sort(
            key=lambda row: (
                self.datasets[row.dataset_id].name,
                row.id,
            )
        )
        return rows

    def list_publications(
        self,
        *,
        query: str | None,
        validation_status: str | None,
        geoserver_id: int | None,
        dataset_id: int | None,
        limit: int,
        offset: int,
    ) -> tuple[list[DatasetPublication], int]:
        rows = [self.publications[key] for key in sorted(self.publications)]
        if dataset_id is not None:
            rows = [row for row in rows if row.dataset_id == dataset_id]
        if geoserver_id is not None:
            rows = [row for row in rows if row.geoserver_id == geoserver_id]
        if validation_status is not None:
            rows = [row for row in rows if row.validation_status == validation_status]
        if query:
            needle = query.casefold()
            matched = []
            for row in rows:
                dataset = self.datasets.get(row.dataset_id)
                code = "" if dataset is None else str(getattr(dataset, "code", ""))
                name = "" if dataset is None else str(getattr(dataset, "name", "") or "")
                haystack = " ".join((code, name, row.layer_name, row.workspace_name)).casefold()
                if needle in haystack:
                    matched.append(row)
            rows = matched
        return rows[offset : offset + limit], len(rows)

    def count_datastore(
        self,
        geoserver_id: int,
        workspace_name: str,
        datastore_name: str,
    ) -> int:
        return sum(
            1
            for row in self.publications.values()
            if row.geoserver_id == geoserver_id
            and row.workspace_name == workspace_name
            and row.datastore_name == datastore_name
        )

    def delete(self, publication: DatasetPublication) -> None:
        if self.fail_delete:
            self.fail_delete = False
            raise RuntimeError("catalog unavailable")
        self.publications.pop(publication.id, None)

    def find_layer(
        self,
        geoserver_id: int,
        workspace_name: str,
        layer_name: str,
    ) -> DatasetPublication | None:
        return next(
            (
                row
                for row in self.publications.values()
                if row.geoserver_id == geoserver_id
                and row.workspace_name == workspace_name
                and row.layer_name == layer_name
            ),
            None,
        )

    def find_datastore(
        self,
        geoserver_id: int,
        workspace_name: str,
        datastore_name: str,
    ) -> DatasetPublication | None:
        return next(
            (
                row
                for row in self.publications.values()
                if row.geoserver_id == geoserver_id
                and row.workspace_name == workspace_name
                and row.datastore_name == datastore_name
            ),
            None,
        )

    def add(self, publication: DatasetPublication) -> DatasetPublication:
        now = datetime.now(UTC)
        publication.id = self._next
        publication.created_at = now
        publication.updated_at = now
        publication.datastore_managed = bool(publication.datastore_managed)
        publication.layer_managed = bool(publication.layer_managed)
        self.publications[publication.id] = publication
        self._next += 1
        return publication

    def save(self, publication: DatasetPublication) -> DatasetPublication:
        publication.updated_at = datetime.now(UTC)
        self.publications[publication.id] = publication
        return publication


class FakeGeometry:
    def __init__(self) -> None:
        self.error: str | None = None

    def inspect(self, source, resource, password: str, catalog_role: str | None):
        del source, resource, password, catalog_role
        if self.error:
            from ide.modules.publications.geometry import GeometryRejected

            raise GeometryRejected(self.error)
        return PublishableGeometry("geom", "MULTIPOLYGON", 97433)


class FakePublisher:
    def __init__(self) -> None:
        self.workspaces = {"ide"}
        self.datastores: dict[tuple[str, str], dict[str, str]] = {}
        self.layers: dict[tuple[str, str, str], dict[str, str]] = {}
        self.created_stores = 0
        self.created_layers = 0
        self.deleted_layers = 0
        self.deleted_stores = 0
        self.fail_layer = False
        self.down = False
        self.auth_failed = False
        self.wmts_layers: set[str] | None = None
        self.ogc_api = True
        self.ogc_collections: set[str] | None = None
        self.openapi = True
        self.service_doc = True
        self.public_status: dict[str, int] = {}
        self.public_bodies: dict[str, str] = {}
        self.foreign_link = False
        self.wms_srs = {"EPSG:3857"}
        self.wms_queryable = True
        self.wms_info_formats = ["application/json"]
        self.wms_legend = True
        self.wms_legend_graphic = True
        self.wms_legend_href: str | None = None
        self.wms_extent = True
        self.wms_extent_crs = "EPSG:4326"
        self.wms_latlon = True
        self.public_calls = 0

    def probe(self, base_url: str, username: str, password: str) -> GeoserverProbe:
        del base_url, username, password
        return GeoserverProbe(version="2.25.2")

    def list_workspaces(self, base_url: str, username: str, password: str) -> list[str]:
        del base_url, username, password
        self._ready()
        return sorted(self.workspaces)

    def workspace_exists(self, base_url: str, username: str, password: str, workspace: str) -> bool:
        del base_url, username, password
        self._ready()
        return workspace in self.workspaces

    def list_datastores(self, base_url, username, password, workspace):
        del base_url, username, password
        self._ready()
        return sorted(
            {store for item_workspace, store in self.datastores if item_workspace == workspace}
        )

    def get_datastore(self, base_url, username, password, workspace, datastore):
        del base_url, username, password
        self._ready()
        return self.datastores.get((workspace, datastore))

    def create_datastore(self, base_url, username, password, workspace, datastore, connection):
        del base_url, username, password
        self._ready()
        stored = {key: value for key, value in connection.items() if key != "passwd"}
        self.datastores[(workspace, datastore)] = stored
        self.created_stores += 1

    def list_feature_types(self, base_url, username, password, workspace, datastore):
        del base_url, username, password
        self._ready()
        return [
            name
            for (item_workspace, item_store, name) in self.layers
            if item_workspace == workspace and item_store == datastore
        ]

    def get_feature_type(self, base_url, username, password, workspace, datastore, feature_type):
        del base_url, username, password
        self._ready()
        return self.layers.get((workspace, datastore, feature_type))

    def get_layer(self, base_url, username, password, workspace, layer):
        del base_url, username, password
        self._ready()
        for (item_workspace, _store, name), _feature in self.layers.items():
            if item_workspace == workspace and name == layer:
                return {"name": name, "resource": f"{workspace}:{name}"}
        return None

    def create_feature_type(
        self,
        base_url,
        username,
        password,
        workspace,
        datastore,
        feature_type,
        native_name,
        srs,
    ):
        del base_url, username, password
        self._ready()
        if self.fail_layer:
            raise GeoserverUnavailable
        self.layers[(workspace, datastore, feature_type)] = {
            "name": feature_type,
            "nativeName": native_name,
            "srs": srs,
        }
        self.created_layers += 1

    def delete_feature_type(self, base_url, username, password, workspace, datastore, feature_type):
        del base_url, username, password
        self._ready()
        self.layers.pop((workspace, datastore, feature_type), None)
        self.deleted_layers += 1

    def delete_datastore(self, base_url, username, password, workspace, datastore):
        del base_url, username, password
        self._ready()
        self.datastores.pop((workspace, datastore), None)
        self.deleted_stores += 1

    def service_lists_layer(self, base_url, workspace, layer, service) -> bool:
        del base_url, service
        return any(
            name == layer and item_workspace == workspace for item_workspace, _, name in self.layers
        )

    def _wms_layer_xml(self, name: str, queryable: str) -> str:
        extent = ""
        if self.wms_extent:
            if self.wms_latlon:
                extent += (
                    '<LatLonBoundingBox minx="-58.53" miny="-34.71" maxx="-58.33" maxy="-34.52"/>'
                )
            if self.wms_extent_crs == "EPSG:3857":
                extent += (
                    '<BoundingBox SRS="EPSG:3857" minx="-6515000" miny="-4118000" '
                    'maxx="-6493000" maxy="-4092000"/>'
                )
            elif not self.wms_latlon:
                extent += (
                    f'<BoundingBox SRS="{self.wms_extent_crs}" minx="-58.53" miny="-34.71" '
                    'maxx="-58.33" maxy="-34.52"/>'
                )
        legend = ""
        if self.wms_legend:
            href = self.wms_legend_href or (
                "http://203.0.113.20:8080/geoserver/ide/wms?request=GetLegendGraphic"
                f"&amp;version=1.1.1&amp;format=image%2Fpng&amp;layer={name}"
            )
            legend = (
                '<Style><Name>default</Name><LegendURL width="20" height="20">'
                "<Format>image/png</Format>"
                '<OnlineResource xmlns:xlink="http://www.w3.org/1999/xlink" '
                f'xlink:href="{href}"/>'
                "</LegendURL></Style>"
            )
        return f'<Layer queryable="{queryable}"><Name>{name}</Name>{extent}{legend}</Layer>'

    def fetch_public(self, url: str, accept: str) -> PublicDocument:
        self._ready()
        self.public_calls += 1
        for marker, status in self.public_status.items():
            if marker in url:
                return PublicDocument(status, "text/plain", "denied")
        for marker, body in self.public_bodies.items():
            if marker in url:
                return PublicDocument(200, "text/html", body)
        if accept == "text/html" and "/openapi" in url and "text/html" in url:
            return PublicDocument(
                500, "application/json", '{"title":"No acceptable representation"}'
            )
        if "/wms?" in url or "/wfs?" in url:
            crs = "".join(f"<SRS>{code}</SRS>" for code in sorted(self.wms_srs))
            queryable = "1" if self.wms_queryable else "0"
            names = "".join(self._wms_layer_xml(name, queryable) for _, _, name in self.layers)
            formats = "".join(f"<Format>{item}</Format>" for item in self.wms_info_formats)
            legend = (
                "<GetLegendGraphic><Format>image/png</Format></GetLegendGraphic>"
                if self.wms_legend_graphic
                else ""
            )
            body = (
                "<Capabilities><Capability>"
                "<Request>"
                f"<GetFeatureInfo>{formats}</GetFeatureInfo>"
                f"{legend}"
                "</Request>"
                f"<Layer>{crs}{names}</Layer>"
                "</Capability></Capabilities>"
            )
            return PublicDocument(200, "application/xml", body)
        if "/gwc/service/wmts" in url:
            listed = self.wmts_layers
            if listed is None:
                listed = {f"{workspace}:{name}" for workspace, _, name in self.layers}
            names = "".join(f"<Identifier>{name}</Identifier>" for name in sorted(listed))
            return PublicDocument(200, "application/xml", f"<Capabilities>{names}</Capabilities>")
        if "/ogc/features/v1" not in url:
            return PublicDocument(404, "text/plain", "missing")
        if not self.ogc_api:
            return PublicDocument(404, "text/plain", "missing")
        base = "http://203.0.113.20:8080/geoserver/ogc/features/v1"
        if url.rstrip("/").endswith("/ogc/features/v1") or "/ogc/features/v1?" in url:
            openapi = f"{base}/openapi?f=application/json"
            doc = f"{base}/openapi?f=text/html"
            if self.foreign_link:
                openapi = "http://169.254.169.254/latest/meta-data"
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
                        "href": openapi,
                        "rel": "service-desc",
                        "type": "application/vnd.oai.openapi+json",
                    }
                )
            if self.service_doc:
                links.append({"href": doc, "rel": "service-doc", "type": "text/html"})
            return PublicDocument(200, "application/json", json.dumps({"links": links}))
        if "/conformance" in url:
            return PublicDocument(200, "application/json", '{"conformsTo":[]}')
        if "/openapi" in url:
            if not self.openapi and "f=application" in url:
                return PublicDocument(404, "text/plain", "missing")
            if "text/html" in url and not self.service_doc:
                return PublicDocument(404, "text/plain", "missing")
            if "text/html" in url:
                return PublicDocument(200, "text/html", "<html>docs</html>")
            return PublicDocument(200, "application/json", '{"openapi":"3.0.0"}')
        if url.split("?", 1)[0].endswith("/collections"):
            listed = self.ogc_collections
            if listed is None:
                listed = {f"{workspace}:{name}" for workspace, _, name in self.layers}
            rows = []
            for collection_id in sorted(listed):
                rows.append(
                    {
                        "id": collection_id,
                        "links": [
                            {
                                "href": f"{base}/collections/{collection_id}?f=application/json",
                                "rel": "self",
                                "type": "application/json",
                            },
                            {
                                "href": f"{base}/collections/{collection_id}?f=text/html",
                                "rel": "alternate",
                                "type": "text/html",
                            },
                        ],
                    }
                )
            return PublicDocument(200, "application/json", json.dumps({"collections": rows}))
        if "/collections/" in url:
            collection_id = url.split("/collections/", 1)[1].split("?", 1)[0]
            listed = self.ogc_collections
            if listed is None:
                listed = {f"{workspace}:{name}" for workspace, _, name in self.layers}
            if collection_id not in listed:
                return PublicDocument(404, "text/plain", "missing")
            if "text/html" in url:
                return PublicDocument(200, "text/html", "<html>collection</html>")
            return PublicDocument(200, "application/json", json.dumps({"id": collection_id}))
        return PublicDocument(404, "text/plain", "missing")

    def _ready(self) -> None:
        if self.auth_failed:
            from ide.modules.geoserver.client import GeoserverAuthFailed

            raise GeoserverAuthFailed
        if self.down:
            raise GeoserverUnavailable


class JwksEndpoint:
    def transport(self) -> httpx.MockTransport:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"keys": [JWK_A]})

        return httpx.MockTransport(handler)


def _dataset(**overrides: object) -> SimpleNamespace:
    source = SimpleNamespace(
        id=1,
        host="203.0.113.10",
        port=5432,
        database_name="geo",
        username="ide_reader",
        credential_reference="local:source",
        is_active=True,
    )
    resource = SimpleNamespace(
        source_id=1,
        schema_name="catastro",
        object_name="ct_manzanas",
        is_active=True,
        validation_status="VALID",
        source=source,
        columns=[],
        display_srid=4326,
    )
    dataset = SimpleNamespace(
        id=4,
        code="manzanas_caba",
        name="Manzanas de CABA",
        description=None,
        status="ACTIVE",
        visibility="PUBLIC",
        resource=resource,
    )
    for key, value in overrides.items():
        setattr(dataset, key, value)
    return dataset


def _instance(store: LocalEncryptedStore) -> GeoserverInstance:
    instance = GeoserverInstance(
        name="principal",
        base_url="http://203.0.113.20:8080/geoserver",
        username="admin",
        credential_reference=store.put(GEO_SECRET),
        is_active=True,
        availability_status="AVAILABLE",
    )
    instance.id = 2
    return instance


def _body(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "dataset_id": 4,
        "geoserver_id": 2,
        "workspace_name": "ide",
        "datastore_host": "203.0.113.10",
        "datastore_port": 5432,
        "datastore_database": "geo",
        "datastore_schema": "catastro",
        "datastore_username": "geoserver_reader",
        "datastore_password": STORE_SECRET,
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def api(
    tmp_path,
) -> Iterator[tuple[TestClient, MemoryPublicationRepository, FakePublisher, FakeGeometry]]:
    settings = _settings(
        geoserver_allowed_targets=("203.0.113.20:8080",),
        data_source_allowed_targets=("203.0.113.10:5432",),
        auth_permission_roles={"publications:manage": [ROLE]},
    )
    application = create_app(settings)
    repository = MemoryPublicationRepository()
    publisher = FakePublisher()
    geometry = FakeGeometry()
    store = LocalEncryptedStore(tmp_path, bytes(range(32)))
    dataset = _dataset()
    dataset.resource.source.credential_reference = store.put(SOURCE_SECRET)
    repository.datasets[4] = dataset
    repository.instances[2] = _instance(store)
    grant_roles(application, settings.auth_permission_roles)
    application.state.jwks_client = JwksClient(
        "https://idp.example/realms/ide/protocol/openid-connect/certs",
        timeout_seconds=1,
        cache_seconds=300,
        transport=JwksEndpoint().transport(),
    )
    service = PublicationService(
        repository,  # type: ignore[arg-type]
        DestinationPolicy.from_entries(settings.geoserver_allowed_targets),
        DestinationPolicy.from_entries(settings.data_source_allowed_targets),
        store,  # type: ignore[arg-type]
        publisher,  # type: ignore[arg-type]
        geometry,  # type: ignore[arg-type]
        None,
    )
    application.dependency_overrides[get_publication_service] = lambda: service
    with TestClient(application) as test_client:
        yield test_client, repository, publisher, geometry


def _auth(roles: list[str] | None = None) -> dict[str, str]:
    claims = _claims(realm_access={"roles": [ROLE] if roles is None else roles})
    return {"Authorization": f"Bearer {_token(claims)}"}


def test_publication_requires_authentication(api) -> None:
    client, _repository, publisher, _geometry = api
    response = client.post("/api/v1/publications", json=_body())
    assert response.status_code == 401
    assert publisher.created_layers == 0


def test_publication_requires_permission(api) -> None:
    client, _repository, _publisher, _geometry = api
    response = client.get("/api/v1/publications/targets", headers=_auth([]))
    assert response.status_code == 403


def test_publish_creates_datastore_and_layer_without_secrets(api, caplog) -> None:
    client, repository, publisher, _geometry = api
    response = client.post("/api/v1/publications", json=_body(), headers=_auth())
    assert response.status_code == 201
    body = response.json()
    assert body["validation_status"] == "VALID"
    assert body["layer_name"] == "manzanas_caba"
    assert body["native_srid"] == 97433
    assert body["datastore_managed"] is True
    assert "datastore_password" not in body
    assert "datastore_credential_reference" not in body
    assert STORE_SECRET not in response.text
    assert GEO_SECRET not in response.text
    assert STORE_SECRET not in caplog.text
    assert publisher.created_stores == 1
    assert publisher.created_layers == 1
    stored = repository.publications[body["id"]]
    assert stored.datastore_credential_reference is not None
    again = client.post("/api/v1/publications", json=_body(), headers=_auth())
    assert again.status_code == 201
    assert again.json()["id"] == body["id"]
    assert publisher.created_layers == 1
    services = client.get(f"/api/v1/publications/{body['id']}/services", headers=_auth())
    assert services.status_code == 200
    assert services.json()["qualified_name"] == "ide:manzanas_caba"
    assert "password" not in services.text
    assert STORE_SECRET not in services.text


def test_ineligible_datasets_are_rejected(api) -> None:
    client, repository, publisher, geometry = api
    headers = _auth()
    repository.datasets[4].visibility = "PRIVATE"
    private = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert private.status_code == 422
    assert private.json()["error"]["code"] == "dataset_private"
    repository.datasets[4].visibility = "PUBLIC"
    repository.datasets[4].status = "INACTIVE"
    inactive = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert inactive.json()["error"]["code"] == "dataset_inactive"
    repository.datasets[4].status = "ACTIVE"
    repository.datasets[4].resource.is_active = False
    resource = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert resource.json()["error"]["code"] == "resource_not_valid"
    repository.datasets[4].resource.is_active = True
    repository.datasets[4].resource.source.is_active = False
    source = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert source.json()["error"]["code"] == "source_inactive"
    repository.datasets[4].resource.source.is_active = True
    repository.enabled[1] = set()
    schema = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert schema.json()["error"]["code"] == "schema_not_allowed"
    repository.enabled[1] = {"catastro"}
    geometry.error = "srid_invalid"
    srid = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert srid.json()["error"]["code"] == "srid_invalid"
    assert publisher.created_layers == 0


def test_workspace_datastore_conflict_and_partial_failure(api) -> None:
    client, repository, publisher, _geometry = api
    headers = _auth()
    missing = client.post(
        "/api/v1/publications",
        json=_body(workspace_name="ausente"),
        headers=headers,
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "workspace_not_found"
    publisher.datastores[("ide", "ds_1")] = {
        "host": "203.0.113.99",
        "port": "5432",
        "database": "geo",
        "schema": "catastro",
        "user": "geoserver_reader",
        "dbtype": "postgis",
    }
    conflict = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "datastore_conflict"
    publisher.datastores.clear()
    publisher.fail_layer = True
    failed = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert failed.status_code == 422
    assert publisher.deleted_stores == 1
    row = next(iter(repository.publications.values()))
    assert row.validation_status == "ERROR"
    assert row.is_active is False


def test_matching_datastore_is_reused_and_foreign_layer_is_rejected(api) -> None:
    client, _repository, publisher, _geometry = api
    headers = _auth()
    publisher.datastores[("ide", "ds_1")] = {
        "host": "203.0.113.10",
        "port": "5432",
        "database": "geo",
        "schema": "catastro",
        "user": "geoserver_reader",
        "dbtype": "postgis",
    }
    reused = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert reused.status_code == 201
    assert reused.json()["datastore_managed"] is False
    assert publisher.created_stores == 0
    publisher.layers[("ide", "ds_1", "otra")] = {
        "name": "otra",
        "nativeName": "otra",
        "srs": "EPSG:4326",
    }
    conflict = client.post(
        "/api/v1/publications",
        json=_body(dataset_id=4, layer_name="otra"),
        headers=headers,
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] in {"publication_exists", "layer_conflict"}


def test_retry_after_partial_failure_and_verify(api) -> None:
    client, repository, publisher, _geometry = api
    headers = _auth()
    publisher.fail_layer = True
    failed = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert failed.status_code == 422
    row = next(iter(repository.publications.values()))
    assert row.validation_status == "ERROR"
    publisher.fail_layer = False
    retried = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert retried.status_code == 201
    assert retried.json()["id"] == row.id
    assert retried.json()["validation_status"] == "VALID"
    verified = client.post(f"/api/v1/publications/{row.id}/verify", headers=headers)
    assert verified.status_code == 200
    assert verified.json()["validation_status"] == "VALID"
    listed = client.get("/api/v1/publications?dataset_id=4", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["items"][0]["layer_name"] == "manzanas_caba"


def test_unavailable_instance_and_destination(api) -> None:
    client, repository, publisher, _geometry = api
    headers = _auth()
    repository.instances[2].is_active = False
    inactive = client.post("/api/v1/publications", json=_body(), headers=headers)
    assert inactive.json()["error"]["code"] == "geoserver_unavailable"
    repository.instances[2].is_active = True
    blocked = client.post(
        "/api/v1/publications",
        json=_body(datastore_host="203.0.113.77"),
        headers=headers,
    )
    assert blocked.status_code == 422
    assert blocked.json()["error"]["code"] == "destination_not_allowed"
    publisher.down = True
    down = client.get("/api/v1/publications/targets/2/workspaces", headers=headers)
    assert down.status_code == 422


def _seed_external_layer(publisher: FakePublisher, **overrides: object) -> None:
    store = {
        "host": "198.51.100.8",
        "port": "5432",
        "database": "geo",
        "schema": "catastro",
        "user": "externo",
        "dbtype": "postgis",
    }
    layer = {
        "name": "manzanas_ext",
        "nativeName": "ct_manzanas",
        "srs": "EPSG:97433",
    }
    store.update(overrides.get("store", {}))  # type: ignore[arg-type]
    layer.update(overrides.get("layer", {}))  # type: ignore[arg-type]
    publisher.datastores[("ide", "externo")] = store
    publisher.layers[("ide", "externo", "manzanas_ext")] = layer


def _link_body(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "dataset_id": 4,
        "geoserver_id": 2,
        "workspace_name": "ide",
        "datastore_name": "externo",
        "layer_name": "manzanas_ext",
    }
    payload.update(overrides)
    return payload


def test_link_existing_layer_without_changing_geoserver(api) -> None:
    client, repository, publisher, _geometry = api
    headers = _auth()
    _seed_external_layer(publisher)
    listed = client.get(
        "/api/v1/publications/targets/2/layers?workspace=ide",
        headers=headers,
    )
    assert listed.status_code == 200
    assert listed.json()["items"] == [
        {
            "workspace_name": "ide",
            "datastore_name": "externo",
            "layer_name": "manzanas_ext",
        }
    ]
    inspected = client.get(
        "/api/v1/publications/targets/2/layers/ide/externo/manzanas_ext?dataset_id=4",
        headers=headers,
    )
    assert inspected.status_code == 200
    assert inspected.json()["native_name"] == "ct_manzanas"
    assert inspected.json()["srid"] == 97433
    assert inspected.json()["dbtype"] == "postgis"
    linked = client.post("/api/v1/publications/link", json=_link_body(), headers=headers)
    assert linked.status_code == 201
    body = linked.json()
    assert body["validation_status"] == "VALID"
    assert body["layer_name"] == "manzanas_ext"
    assert body["native_name"] == "ct_manzanas"
    assert body["datastore_managed"] is False
    assert body["layer_managed"] is False
    assert "datastore_password" not in body
    assert "datastore_credential_reference" not in body
    stored = repository.publications[body["id"]]
    assert stored.datastore_credential_reference is None
    assert publisher.created_stores == 0
    assert publisher.created_layers == 0
    assert publisher.deleted_stores == 0
    assert publisher.deleted_layers == 0
    again = client.post("/api/v1/publications/link", json=_link_body(), headers=headers)
    assert again.status_code == 201
    assert again.json()["id"] == body["id"]
    services = client.get(f"/api/v1/publications/{body['id']}/services", headers=headers)
    assert services.status_code == 200
    assert services.json()["qualified_name"] == "ide:manzanas_ext"


def test_link_rejects_conflicts_origin_srid_and_ineligible_datasets(api) -> None:
    client, repository, publisher, _geometry = api
    headers = _auth()
    _seed_external_layer(publisher)
    publisher.datastores[("ide", "externo")]["dbtype"] = "shapefile"
    not_postgis = client.post("/api/v1/publications/link", json=_link_body(), headers=headers)
    assert not_postgis.status_code == 422
    assert not_postgis.json()["error"]["code"] == "layer_not_postgis"
    publisher.datastores[("ide", "externo")]["dbtype"] = "postgis"
    publisher.layers[("ide", "externo", "manzanas_ext")]["nativeName"] = "otra_tabla"
    origin = client.post("/api/v1/publications/link", json=_link_body(), headers=headers)
    assert origin.json()["error"]["code"] == "layer_origin_mismatch"
    publisher.layers[("ide", "externo", "manzanas_ext")]["nativeName"] = "ct_manzanas"
    publisher.layers[("ide", "externo", "manzanas_ext")]["srs"] = "EPSG:4326"
    srid = client.post("/api/v1/publications/link", json=_link_body(), headers=headers)
    assert srid.json()["error"]["code"] == "srid_mismatch"
    publisher.layers[("ide", "externo", "manzanas_ext")]["srs"] = "EPSG:97433"
    repository.datasets[4].visibility = "PRIVATE"
    private = client.post("/api/v1/publications/link", json=_link_body(), headers=headers)
    assert private.json()["error"]["code"] == "dataset_private"
    repository.datasets[4].visibility = "PUBLIC"
    repository.datasets[4].status = "INACTIVE"
    inactive = client.post("/api/v1/publications/link", json=_link_body(), headers=headers)
    assert inactive.json()["error"]["code"] == "dataset_inactive"
    repository.datasets[4].status = "ACTIVE"
    linked = client.post("/api/v1/publications/link", json=_link_body(), headers=headers)
    assert linked.status_code == 201
    other = _dataset()
    other.id = 5
    other.code = "otro"
    other.resource.source.credential_reference = repository.datasets[
        4
    ].resource.source.credential_reference
    repository.datasets[5] = other
    conflict = client.post(
        "/api/v1/publications/link",
        json=_link_body(dataset_id=5),
        headers=headers,
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "layer_conflict"
    publisher.layers[("ide", "externo", "otra_capa")] = {
        "name": "otra_capa",
        "nativeName": "ct_manzanas",
        "srs": "EPSG:97433",
    }
    exists = client.post(
        "/api/v1/publications/link",
        json=_link_body(layer_name="otra_capa"),
        headers=headers,
    )
    assert exists.status_code == 409
    assert exists.json()["error"]["code"] == "publication_exists"
    assert publisher.created_stores == 0
    assert publisher.created_layers == 0
    assert publisher.deleted_layers == 0
    assert publisher.deleted_stores == 0


def test_list_filters_and_verify_outcomes(api) -> None:
    client, repository, publisher, _geometry = api
    headers = _auth()
    created = client.post("/api/v1/publications", json=_body(), headers=headers)
    publication_id = created.json()["id"]
    listed = client.get("/api/v1/publications?q=manzanas&validation_status=VALID", headers=headers)
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["dataset_code"] == "manzanas_caba"
    assert listed.json()["items"][0]["geoserver_name"] == "principal"
    assert listed.json()["limit"] == 50
    empty = client.get("/api/v1/publications?geoserver_id=9", headers=headers)
    assert empty.json()["total"] == 0
    verified = client.post(f"/api/v1/publications/{publication_id}/verify", headers=headers)
    assert verified.status_code == 200
    assert verified.json()["validation_status"] == "VALID"
    publisher.layers.clear()
    missing = client.post(f"/api/v1/publications/{publication_id}/verify", headers=headers)
    assert missing.status_code == 422
    assert missing.json()["error"]["code"] == "layer_missing"
    assert repository.publications[publication_id].validation_status == "NOT_FOUND"
    publisher.layers[("ide", "ds_1", "manzanas_caba")] = {
        "name": "manzanas_caba",
        "nativeName": "ct_manzanas",
        "srs": "EPSG:97433",
    }
    restored = client.post(f"/api/v1/publications/{publication_id}/verify", headers=headers)
    assert restored.status_code == 200
    publisher.layers[("ide", "ds_1", "manzanas_caba")]["srs"] = "EPSG:4326"
    inconsistent = client.post(f"/api/v1/publications/{publication_id}/verify", headers=headers)
    assert inconsistent.json()["error"]["code"] == "srid_mismatch"
    assert repository.publications[publication_id].validation_status == "ERROR"
    publisher.layers[("ide", "ds_1", "manzanas_caba")]["srs"] = "EPSG:97433"
    client.post(f"/api/v1/publications/{publication_id}/verify", headers=headers)
    publisher.down = True
    down = client.post(f"/api/v1/publications/{publication_id}/verify", headers=headers)
    assert down.json()["error"]["code"] == "geoserver_unavailable"
    assert repository.publications[publication_id].validation_status == "VALID"
    publisher.down = False
    publisher.auth_failed = True
    denied = client.post(f"/api/v1/publications/{publication_id}/verify", headers=headers)
    assert denied.json()["error"]["code"] == "authentication_failed"
    assert repository.publications[publication_id].validation_status == "VALID"
    anonymous = client.get("/api/v1/publications")
    assert anonymous.status_code == 401
    forbidden = client.delete(f"/api/v1/publications/{publication_id}", headers=_auth([]))
    assert forbidden.status_code == 403


def test_unlink_does_not_change_geoserver_and_managed_layer_is_rejected(api) -> None:
    client, repository, publisher, _geometry = api
    headers = _auth()
    _seed_external_layer(publisher)
    linked = client.post("/api/v1/publications/link", json=_link_body(), headers=headers)
    publication_id = linked.json()["id"]
    removed = client.delete(f"/api/v1/publications/{publication_id}", headers=headers)
    assert removed.status_code == 204
    assert publication_id not in repository.publications
    assert ("ide", "externo", "manzanas_ext") in publisher.layers
    assert ("ide", "externo") in publisher.datastores
    assert publisher.deleted_layers == 0
    assert publisher.deleted_stores == 0
    again = client.delete(f"/api/v1/publications/{publication_id}", headers=headers)
    assert again.status_code == 404
    created = client.post("/api/v1/publications", json=_body(), headers=headers)
    managed = client.delete(f"/api/v1/publications/{created.json()['id']}", headers=headers)
    assert managed.status_code == 409
    assert managed.json()["error"]["code"] == "publication_managed"
    assert publisher.deleted_layers == 0


def test_unpublish_own_layer_shared_datastore_and_recovery(api) -> None:
    client, repository, publisher, _geometry = api
    headers = _auth()
    created = client.post("/api/v1/publications", json=_body(), headers=headers)
    publication_id = created.json()["id"]
    publisher.layers[("ide", "ds_1", "otra")] = {
        "name": "otra",
        "nativeName": "otra",
        "srs": "EPSG:4326",
    }
    unpublished = client.post(f"/api/v1/publications/{publication_id}/unpublish", headers=headers)
    assert unpublished.status_code == 204
    assert publication_id not in repository.publications
    assert ("ide", "ds_1", "manzanas_caba") not in publisher.layers
    assert ("ide", "ds_1") in publisher.datastores
    assert publisher.deleted_stores == 0
    again = client.post(f"/api/v1/publications/{publication_id}/unpublish", headers=headers)
    assert again.status_code == 404
    publisher.layers.pop(("ide", "ds_1", "otra"))
    created = client.post("/api/v1/publications", json=_body(), headers=headers)
    publication_id = created.json()["id"]
    repository.fail_delete = True
    partial = client.post(f"/api/v1/publications/{publication_id}/unpublish", headers=headers)
    assert partial.status_code == 409
    assert partial.json()["error"]["code"] == "unpublish_incomplete"
    assert repository.publications[publication_id].last_error_code == "unpublish_pending"
    assert ("ide", "ds_1", "manzanas_caba") not in publisher.layers
    recovered = client.post(f"/api/v1/publications/{publication_id}/unpublish", headers=headers)
    assert recovered.status_code == 204
    assert publication_id not in repository.publications
    assert ("ide", "ds_1", "manzanas_caba") not in publisher.layers
    _seed_external_layer(publisher)
    linked = client.post("/api/v1/publications/link", json=_link_body(), headers=headers)
    rejected = client.post(
        f"/api/v1/publications/{linked.json()['id']}/unpublish",
        headers=headers,
    )
    assert rejected.status_code == 409
    assert rejected.json()["error"]["code"] == "publication_not_managed"
    assert ("ide", "externo", "manzanas_ext") in publisher.layers
    unlinked = client.delete(f"/api/v1/publications/{linked.json()['id']}", headers=headers)
    assert unlinked.status_code == 204
    created = client.post("/api/v1/publications", json=_body(), headers=headers)
    publication_id = created.json()["id"]
    publisher.layers[("ide", "ds_1", "manzanas_caba")]["nativeName"] = "otra_tabla"
    blocked = client.post(f"/api/v1/publications/{publication_id}/unpublish", headers=headers)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "publication_identity_unconfirmed"
    assert ("ide", "ds_1", "manzanas_caba") in publisher.layers
    assert STORE_SECRET not in blocked.text
    assert GEO_SECRET not in blocked.text


def test_link_requires_permission_and_maps_rest_failures(api) -> None:
    client, _repository, publisher, _geometry = api
    _seed_external_layer(publisher)
    anonymous = client.post("/api/v1/publications/link", json=_link_body())
    assert anonymous.status_code == 401
    forbidden = client.post(
        "/api/v1/publications/link",
        json=_link_body(),
        headers=_auth([]),
    )
    assert forbidden.status_code == 403
    publisher.down = True
    failed = client.get(
        "/api/v1/publications/targets/2/layers?workspace=ide",
        headers=_auth(),
    )
    assert failed.status_code == 422
    assert failed.json()["error"]["code"] == "geoserver_unavailable"
    linked = client.post("/api/v1/publications/link", json=_link_body(), headers=_auth())
    assert linked.status_code == 422
    assert linked.json()["error"]["code"] == "geoserver_unavailable"
    assert publisher.created_layers == 0
    assert publisher.deleted_layers == 0


def _published(client) -> int:
    created = client.post("/api/v1/publications", json=_body(), headers=_auth())
    assert created.status_code == 201
    return created.json()["id"]


def _service(payload: dict, name: str) -> dict:
    return next(item for item in payload["items"] if item["service"] == name)


def test_ogc_services_report_public_availability(api) -> None:
    client, _repository, publisher, _geometry = api
    publication_id = _published(client)
    response = client.get(f"/api/v1/publications/{publication_id}/services", headers=_auth())
    assert response.status_code == 200
    body = response.json()
    assert body["wms_available"] is True
    assert body["wfs_available"] is True
    assert _service(body, "WMS")["status"] == "AVAILABLE"
    assert _service(body, "WFS")["status"] == "AVAILABLE"
    assert _service(body, "WMTS")["status"] == "AVAILABLE"
    ogc = _service(body, "OGC_API_FEATURES")
    assert ogc["status"] == "AVAILABLE"
    assert ogc["collection_url"].endswith("ide:manzanas_caba?f=text/html")
    assert ogc["openapi_url"].endswith("/openapi?f=application/json")
    assert ogc["documentation_url"].endswith("/openapi?f=text/html")
    assert "password" not in response.text
    assert STORE_SECRET not in response.text
    assert GEO_SECRET not in response.text
    publisher.wmts_layers = set()
    publisher.ogc_collections = set()
    publisher.openapi = False
    publisher.service_doc = False
    missing = client.get(f"/api/v1/publications/{publication_id}/services", headers=_auth())
    missing_body = missing.json()
    assert _service(missing_body, "WMTS")["status"] == "LAYER_NOT_ANNOUNCED"
    assert _service(missing_body, "OGC_API_FEATURES")["status"] == "LAYER_NOT_ANNOUNCED"
    assert _service(missing_body, "OGC_API_FEATURES")["collection_url"] is None
    assert _service(missing_body, "OGC_API_FEATURES")["openapi_url"] is None
    publisher.ogc_api = False
    absent = client.get(f"/api/v1/publications/{publication_id}/services", headers=_auth())
    assert _service(absent.json(), "OGC_API_FEATURES")["status"] == "UNAVAILABLE"
    publisher.ogc_api = True
    publisher.service_doc = True
    publisher.openapi = True
    publisher.public_status["f=text/html"] = 500
    html_failed = client.get(f"/api/v1/publications/{publication_id}/services", headers=_auth())
    html_body = _service(html_failed.json(), "OGC_API_FEATURES")
    assert html_body["documentation_url"] is None
    assert html_body["openapi_url"].endswith("/openapi?f=application/json")
    publisher.public_status.clear()
    publisher.public_bodies["/wms?"] = "<html>unexpected</html>"
    unexpected = client.get(f"/api/v1/publications/{publication_id}/services", headers=_auth())
    assert _service(unexpected.json(), "WMS")["status"] == "UNEXPECTED"
    assert unexpected.json()["wms_available"] is False


def test_ogc_services_classify_auth_errors_timeouts_and_foreign_links(api) -> None:
    client, _repository, publisher, _geometry = api
    publication_id = _published(client)
    publisher.public_status["/wms?"] = 401
    publisher.public_status["/wfs?"] = 403
    publisher.public_status["/wmts?"] = 503
    denied = client.get(f"/api/v1/publications/{publication_id}/services", headers=_auth())
    body = denied.json()
    assert _service(body, "WMS")["status"] == "UNAUTHORIZED"
    assert body["wms_available"] is False
    assert _service(body, "WFS")["status"] == "UNAUTHORIZED"
    assert _service(body, "WMTS")["status"] == "TEMPORARY_ERROR"
    publisher.public_status.clear()
    publisher.foreign_link = True
    foreign = client.get(f"/api/v1/publications/{publication_id}/services", headers=_auth())
    assert _service(foreign.json(), "OGC_API_FEATURES")["openapi_url"] is None
    assert "169.254.169.254" not in foreign.text
    publisher.down = True
    down = client.get(f"/api/v1/publications/{publication_id}/services", headers=_auth())
    assert down.status_code == 200
    assert _service(down.json(), "WMS")["status"] == "TEMPORARY_ERROR"
    anonymous = client.get(f"/api/v1/publications/{publication_id}/services")
    assert anonymous.status_code == 401
    forbidden = client.get(
        f"/api/v1/publications/{publication_id}/services",
        headers=_auth([]),
    )
    assert forbidden.status_code == 403
