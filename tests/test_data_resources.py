"""Discovery and registration tests. They do not open an external database."""

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

from access_support import grant_roles
from ide.main import create_app
from ide.modules.auth.jwks import JwksClient
from ide.modules.data_resources.introspection import (
    ColumnFact,
    ConnectivityFailed,
    DiscoveredRelation,
    ForeignKeyFact,
    GeometryFact,
    KeyFact,
    PrivilegeRejected,
    RelationDetail,
    SpatialCatalogUnavailable,
)
from ide.modules.data_resources.models import DataResource, DataResourceColumn
from ide.modules.data_resources.router import get_data_resource_service
from ide.modules.data_resources.service import DataResourceService
from ide.modules.data_sources.destinations import DestinationPolicy
from ide.modules.data_sources.models import DataSource
from ide.modules.data_sources.secrets import CredentialUnavailable
from ide.modules.data_sources.service import InternalCatalog
from test_auth import JWK_A, _claims, _settings, _token

DISCOVER_ROLE = "ide-resource-reader"
MANAGE_ROLE = "ide-resource-manager"
SECRET = "super-secret-value"
ROOT = Path(__file__).resolve().parents[1]
_WRITE_SQL = re.compile(r"(?im)^\s*(insert|update|delete|drop|truncate|alter|create)\b")


class MemoryRepository:
    def __init__(self) -> None:
        self.sources: dict[int, DataSource] = {}
        self.rows: dict[int, DataResource] = {}
        self.columns: dict[tuple[int, str], DataResourceColumn] = {}
        self.enabled: dict[int, set[str]] = {}
        self._next = 1
        self._next_column = 1
        self.fail_insert = False
        self.published_resources: set[int] = set()
        self.published_sources: set[int] = set()

    def has_publication_for_resource(self, resource_id: int) -> bool:
        return resource_id in self.published_resources

    def has_publication_for_source(self, source_id: int) -> bool:
        return source_id in self.published_sources

    def list_resources(
        self,
        *,
        source_id: int | None,
        limit: int,
        offset: int,
    ) -> tuple[list[DataResource], int]:
        ordered = [self.rows[key] for key in sorted(self.rows)]
        if source_id is not None:
            ordered = [row for row in ordered if row.source_id == source_id]
        return ordered[offset : offset + limit], len(ordered)

    def get(self, resource_id: int) -> DataResource | None:
        return self.rows.get(resource_id)

    def find_identity(
        self,
        source_id: int,
        schema_name: str,
        object_name: str,
    ) -> DataResource | None:
        for row in self.rows.values():
            if (
                row.source_id == source_id
                and row.schema_name == schema_name
                and row.object_name == object_name
            ):
                return row
        return None

    def get_source(self, source_id: int) -> DataSource | None:
        return self.sources.get(source_id)

    def add(self, resource: DataResource) -> DataResource:
        if self.fail_insert or self.find_identity(
            resource.source_id,
            resource.schema_name,
            resource.object_name,
        ):
            raise IntegrityError("insert", {}, Exception("duplicate"))
        now = datetime.now(UTC)
        resource.id = self._next
        resource.created_at = now
        resource.updated_at = now
        self.rows[resource.id] = resource
        self._next += 1
        return resource

    def save(self, resource: DataResource) -> DataResource:
        resource.updated_at = datetime.now(UTC)
        self.rows[resource.id] = resource
        return resource

    def save_source(self, source: DataSource) -> DataSource:
        source.updated_at = datetime.now(UTC)
        self.sources[source.id] = source
        return source

    def list_columns(self, resource_id: int) -> list[DataResourceColumn]:
        return [self.columns[key] for key in sorted(self.columns) if key[0] == resource_id]

    def get_column(self, resource_id: int, column_name: str) -> DataResourceColumn | None:
        return self.columns.get((resource_id, column_name))

    def primary_geometry(self, resource_id: int) -> DataResourceColumn | None:
        for key, row in self.columns.items():
            if key[0] == resource_id and row.is_primary_geometry:
                return row
        return None

    def add_column(self, column: DataResourceColumn) -> DataResourceColumn:
        if self.primary_geometry(column.resource_id) and column.is_primary_geometry:
            raise IntegrityError("insert", {}, Exception("primary geometry"))
        now = datetime.now(UTC)
        column.id = self._next_column
        column.created_at = now
        column.updated_at = now
        self.columns[(column.resource_id, column.column_name)] = column
        self._next_column += 1
        return column

    def save_column(self, column: DataResourceColumn) -> DataResourceColumn:
        current = self.primary_geometry(column.resource_id)
        if (
            current is not None
            and current.column_name != column.column_name
            and column.is_primary_geometry
        ):
            raise IntegrityError("update", {}, Exception("primary geometry"))
        column.updated_at = datetime.now(UTC)
        self.columns[(column.resource_id, column.column_name)] = column
        return column

    def enabled_schema_names(self, source_id: int) -> list[str]:
        return sorted(self.enabled.get(source_id, set()))


class FakeRecords:
    def __init__(self) -> None:
        self.reads: list[object] = []
        self.rows: list[tuple[object, ...]] = []
        self.total = 0
        self.error: Exception | None = None

    def read(self, **kwargs: object) -> tuple[list[tuple[object, ...]], int]:
        self.reads.append(kwargs["query"])
        if self.error is not None:
            raise self.error
        return self.rows, self.total


class FakeSecrets:
    def resolve(self, reference: str | None) -> str:
        if reference == "local:" + "ab" * 16:
            return SECRET
        raise CredentialUnavailable


class FakeIntrospector:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.passwords: list[str] = []
        self.error: Exception | None = None
        self.missing: set[str] = set()
        self.kind = "TABLE"
        self.spatial_catalog = True
        self.known_srids = {4326}
        self.extra: dict[str, RelationDetail] = {}

    def list_schemas(self, **kwargs: object) -> tuple[list[str], int]:
        self._touch("schemas", kwargs)
        allowed = [str(name) for name in kwargs["allowed_schemas"]]  # type: ignore[union-attr]
        return allowed, len(allowed)

    def list_relations(self, **kwargs: object) -> tuple[list[DiscoveredRelation], int]:
        self._touch("relations", kwargs)
        rows = [
            DiscoveredRelation("gis", "parcels", "TABLE"),
            DiscoveredRelation("gis", "parcel_names", "VIEW"),
            DiscoveredRelation("gis", "parcel_summary", "MATERIALIZED_VIEW"),
        ]
        return rows, len(rows)

    def describe(self, **kwargs: object) -> RelationDetail | None:
        self._touch("describe", kwargs)
        name = str(kwargs["object_name"])
        if name in self.missing:
            return None
        if name in self.extra:
            return self.extra[name]
        if name == "owners":
            return _owners()
        detail = _parcels()
        if name == "parcel_names":
            return RelationDetail(
                schema_name="gis",
                object_name="parcel_names",
                object_type="VIEW",
                columns=detail.columns[:3],
                primary_key=None,
                foreign_keys=(),
                geometries=(),
            )
        if name == "parcel_summary":
            return RelationDetail(
                schema_name="gis",
                object_name="parcel_summary",
                object_type="MATERIALIZED_VIEW",
                columns=(detail.columns[0],),
                primary_key=None,
                foreign_keys=(),
                geometries=(),
            )
        return RelationDetail(
            schema_name=detail.schema_name,
            object_name=name,
            object_type=self.kind,
            columns=detail.columns,
            primary_key=detail.primary_key,
            foreign_keys=detail.foreign_keys,
            geometries=detail.geometries,
        )

    def spatial_reference_exists(self, **kwargs: object) -> bool:
        self._touch("srid", kwargs)
        if not self.spatial_catalog:
            raise SpatialCatalogUnavailable
        return int(kwargs["srid"]) in self.known_srids  # type: ignore[arg-type]

    def _touch(self, operation: str, kwargs: dict[str, object]) -> None:
        self.calls.append(operation)
        self.kwargs = kwargs
        self.passwords.append(str(kwargs.get("password")))
        if self.error is not None:
            raise self.error


class JwksEndpoint:
    def transport(self) -> httpx.MockTransport:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"keys": [JWK_A]})

        return httpx.MockTransport(handler)


def _parcels() -> RelationDetail:
    return RelationDetail(
        schema_name="gis",
        object_name="parcels",
        object_type="TABLE",
        columns=(
            ColumnFact("country_code", "text", False, 1),
            ColumnFact("local_id", "integer", False, 2),
            ColumnFact("name", "text", True, 3),
            ColumnFact("geom", "geometry(Point,4326)", False, 4),
            ColumnFact("loose", "geometry", True, 5),
            ColumnFact("code", "integer", False, 6, None, False, "always"),
            ColumnFact("title", "text", True, 7, None, True, None, False),
        ),
        primary_key=KeyFact("parcels_pkey", ("country_code", "local_id")),
        foreign_keys=(),
        geometries=(
            GeometryFact("geom", "geometry", "POINT", 4326, 2),
            GeometryFact("loose", "geometry", None, None, None),
        ),
    )


def _owners() -> RelationDetail:
    return RelationDetail(
        schema_name="gis",
        object_name="owners",
        object_type="TABLE",
        columns=(
            ColumnFact("owner_id", "integer", False, 1),
            ColumnFact("country_code", "text", False, 2),
            ColumnFact("local_id", "integer", False, 3),
        ),
        primary_key=KeyFact("owners_pkey", ("owner_id",)),
        foreign_keys=(
            ForeignKeyFact(
                "owners_parcel_fkey",
                ("country_code", "local_id"),
                "gis",
                "parcels",
                ("country_code", "local_id"),
            ),
        ),
        geometries=(),
    )


def _source(**overrides: object) -> DataSource:
    now = datetime.now(UTC)
    source = DataSource(
        name="cadastre",
        host="203.0.113.10",
        port=5432,
        database_name="geo",
        username="reader",
        credential_reference="local:" + "ab" * 16,
        is_active=True,
    )
    source.id = 1
    source.created_at = now
    source.updated_at = now
    for key, value in overrides.items():
        setattr(source, key, value)
    return source


@pytest.fixture
def api() -> Iterator[tuple[TestClient, MemoryRepository, FakeIntrospector]]:
    settings = _settings(
        data_source_allowed_targets="203.0.113.10:5432,127.0.0.1:5432",
        auth_permission_roles={
            "data_sources:manage": ["ide-data-sources-manager"],
            "data_resources:discover": [DISCOVER_ROLE],
            "data_resources:manage": [MANAGE_ROLE],
        },
    )
    application = create_app(settings)
    repository = MemoryRepository()
    repository.sources[1] = _source()
    repository.enabled[1] = {"gis"}
    introspector = FakeIntrospector()
    records = FakeRecords()
    introspector.records = records  # type: ignore[attr-defined]
    grant_roles(application, settings.auth_permission_roles)
    application.state.jwks_client = JwksClient(
        "https://idp.example/realms/ide/protocol/openid-connect/certs",
        timeout_seconds=1,
        cache_seconds=300,
        transport=JwksEndpoint().transport(),
    )
    service = DataResourceService(
        repository,  # type: ignore[arg-type]
        DestinationPolicy.from_entries(settings.data_source_allowed_targets),
        FakeSecrets(),  # type: ignore[arg-type]
        introspector,  # type: ignore[arg-type]
        InternalCatalog.from_url(settings.database_url.get_secret_value()),
        records,
    )
    application.dependency_overrides[get_data_resource_service] = lambda: service
    with TestClient(application) as test_client:
        yield test_client, repository, introspector


def _auth(*roles: str) -> dict[str, str]:
    claims = _claims(realm_access={"roles": list(roles)})
    return {"Authorization": f"Bearer {_token(claims)}"}


def test_discovery_queries_do_not_write() -> None:
    source = (ROOT / "src" / "ide" / "modules" / "data_resources" / "introspection.py").read_text(
        encoding="utf-8"
    )
    records = (ROOT / "src" / "ide" / "modules" / "data_resources" / "records.py").read_text(
        encoding="utf-8"
    )
    privileges = (ROOT / "src" / "ide" / "modules" / "data_sources" / "privileges.py").read_text(
        encoding="utf-8"
    )
    assert _WRITE_SQL.search(source) is None
    assert _WRITE_SQL.search(records) is None
    assert _WRITE_SQL.search(privileges) is None
    assert "default_transaction_read_only=on" in source
    assert "default_transaction_read_only=on" in records
    assert "ide_catalog" in source
    assert "pg_read_all_data" in privileges


def test_discovery_requires_authentication(api) -> None:
    test_client, _repository, introspector = api
    response = test_client.get("/api/v1/data-sources/1/schemas")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"
    assert introspector.calls == []


def test_authenticated_user_without_resource_permission_is_forbidden(api) -> None:
    test_client, _repository, introspector = api
    headers = _auth("ide-data-sources-manager")
    discovered = test_client.get("/api/v1/data-sources/1/schemas", headers=headers)
    registered = test_client.post(
        "/api/v1/data-resources",
        json={"source_id": 1, "schema_name": "gis", "object_name": "parcels"},
        headers=headers,
    )
    assert discovered.status_code == 403
    assert registered.status_code == 403
    assert introspector.calls == []


def test_discover_permission_cannot_register(api) -> None:
    test_client, _repository, introspector = api
    response = test_client.post(
        "/api/v1/data-resources",
        json={"source_id": 1, "schema_name": "gis", "object_name": "parcels"},
        headers=_auth(DISCOVER_ROLE),
    )
    assert response.status_code == 403
    assert introspector.calls == []


def test_manage_permission_cannot_browse(api) -> None:
    test_client, _repository, introspector = api
    response = test_client.get("/api/v1/data-sources/1/resources", headers=_auth(MANAGE_ROLE))
    assert response.status_code == 403
    assert introspector.calls == []


def test_inactive_source_is_not_contacted(api) -> None:
    test_client, repository, introspector = api
    repository.sources[1] = _source(is_active=False)
    response = test_client.get("/api/v1/data-sources/1/schemas", headers=_auth(DISCOVER_ROLE))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "source_inactive"
    assert introspector.calls == []


def test_empty_allow_list_returns_no_schemas_without_connecting() -> None:
    settings = _settings(
        data_source_allowed_targets="203.0.113.10:5432",
        auth_permission_roles={"data_resources:discover": [DISCOVER_ROLE]},
    )
    application = create_app(settings)
    repository = MemoryRepository()
    repository.sources[1] = _source()
    introspector = FakeIntrospector()
    grant_roles(application, settings.auth_permission_roles)
    application.state.jwks_client = JwksClient(
        "https://idp.example/realms/ide/protocol/openid-connect/certs",
        timeout_seconds=1,
        cache_seconds=300,
        transport=JwksEndpoint().transport(),
    )
    service = DataResourceService(
        repository,  # type: ignore[arg-type]
        DestinationPolicy.from_entries(settings.data_source_allowed_targets),
        FakeSecrets(),  # type: ignore[arg-type]
        introspector,  # type: ignore[arg-type]
        InternalCatalog.from_url(settings.database_url.get_secret_value()),
        FakeRecords(),
    )
    application.dependency_overrides[get_data_resource_service] = lambda: service
    with TestClient(application) as test_client:
        response = test_client.get("/api/v1/data-sources/1/schemas", headers=_auth(DISCOVER_ROLE))
    assert response.status_code == 200
    assert response.json()["items"] == []
    assert introspector.calls == []


def test_reserved_and_unlisted_schemas_are_rejected(api) -> None:
    test_client, _repository, introspector = api
    headers = _auth(DISCOVER_ROLE)
    reserved = test_client.get(
        "/api/v1/data-sources/1/resources",
        params={"schema_name": "ide_catalog"},
        headers=headers,
    )
    unlisted = test_client.get(
        "/api/v1/data-sources/1/resources",
        params={"schema_name": "secret"},
        headers=headers,
    )
    assert reserved.status_code == 422
    assert reserved.json()["error"]["code"] == "schema_not_allowed"
    assert unlisted.status_code == 422
    assert unlisted.json()["error"]["code"] == "schema_not_allowed"
    assert introspector.calls == []


def test_each_source_discovers_only_its_enabled_schemas(api) -> None:
    test_client, repository, introspector = api
    second = _source()
    second.id = 2
    repository.sources[2] = second
    repository.enabled[2] = {"cultura"}
    response = test_client.get("/api/v1/data-sources/2/schemas", headers=_auth(DISCOVER_ROLE))
    assert response.status_code == 200
    assert response.json()["items"] == ["cultura"]
    assert introspector.kwargs["allowed_schemas"] == ("cultura",)
    first = test_client.get("/api/v1/data-sources/1/schemas", headers=_auth(DISCOVER_ROLE))
    assert first.json()["items"] == ["gis"]
    assert introspector.kwargs["allowed_schemas"] == ("gis",)


def test_discovery_returns_relations_keys_and_geometries(api) -> None:
    test_client, _repository, introspector = api
    headers = _auth(DISCOVER_ROLE)
    schemas = test_client.get("/api/v1/data-sources/1/schemas", headers=headers)
    relations = test_client.get("/api/v1/data-sources/1/resources", headers=headers)
    detail = test_client.get("/api/v1/data-sources/1/resources/gis/parcels", headers=headers)
    owners = test_client.get("/api/v1/data-sources/1/resources/gis/owners", headers=headers)
    assert schemas.status_code == 200
    assert schemas.json()["items"] == ["gis"]
    assert relations.status_code == 200
    assert {item["object_type"] for item in relations.json()["items"]} == {
        "TABLE",
        "VIEW",
        "MATERIALIZED_VIEW",
    }
    body = detail.json()
    assert body["primary_key"]["columns"] == ["country_code", "local_id"]
    assert body["columns"][2]["name"] == "name"
    assert body["geometries"][0]["geometry_type"] == "POINT"
    assert body["geometries"][0]["srid"] == 4326
    assert body["geometries"][1]["srid"] is None
    assert owners.json()["foreign_keys"][0]["columns"] == ["country_code", "local_id"]
    assert set(introspector.passwords) == {SECRET}
    assert introspector.calls == ["schemas", "relations", "describe", "describe"]


def test_registration_stays_inactive_and_rejects_duplicates(api) -> None:
    test_client, repository, introspector = api
    headers = _auth(MANAGE_ROLE)
    payload = {"source_id": 1, "schema_name": "gis", "object_name": "parcels"}
    created = test_client.post("/api/v1/data-resources", json=payload, headers=headers)
    assert created.status_code == 201
    body = created.json()
    assert body["is_active"] is False
    assert body["validation_status"] == "VALID"
    assert body["object_type"] == "TABLE"
    assert body["display_srid"] is None
    assert SECRET not in created.text
    duplicate = test_client.post("/api/v1/data-resources", json=payload, headers=headers)
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "resource_conflict"
    assert len(repository.rows) == 1
    assert introspector.calls == ["describe"]
    rejected = test_client.post(
        "/api/v1/data-resources",
        json={**payload, "object_type": "VIEW", "password": SECRET},
        headers=headers,
    )
    assert rejected.status_code == 422
    assert SECRET not in rejected.text


def test_missing_object_is_not_registered(api) -> None:
    test_client, repository, introspector = api
    introspector.missing.add("missing")
    response = test_client.post(
        "/api/v1/data-resources",
        json={"source_id": 1, "schema_name": "gis", "object_name": "missing"},
        headers=_auth(MANAGE_ROLE),
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "object_not_found"
    assert repository.rows == {}


def test_verify_marks_a_removed_relation_without_deleting_the_row(api) -> None:
    test_client, repository, introspector = api
    headers = _auth(MANAGE_ROLE)
    created = test_client.post(
        "/api/v1/data-resources",
        json={"source_id": 1, "schema_name": "gis", "object_name": "parcels"},
        headers=headers,
    )
    resource_id = created.json()["id"]
    introspector.missing.add("parcels")
    verified = test_client.post(f"/api/v1/data-resources/{resource_id}/verify", headers=headers)
    assert verified.status_code == 200
    assert verified.json()["outcome"] == "not_found"
    assert verified.json()["validation_status"] == "NOT_FOUND"
    assert resource_id in repository.rows


def test_verify_keeps_the_last_conclusive_result_when_the_source_is_down(api) -> None:
    test_client, repository, introspector = api
    headers = _auth(MANAGE_ROLE)
    created = test_client.post(
        "/api/v1/data-resources",
        json={"source_id": 1, "schema_name": "gis", "object_name": "parcels"},
        headers=headers,
    )
    resource_id = created.json()["id"]
    previous = datetime(2020, 1, 1, tzinfo=UTC)
    repository.rows[resource_id].last_checked_at = previous
    repository.rows[resource_id].last_verified_at = previous
    introspector.error = ConnectivityFailed()
    verified = test_client.post(f"/api/v1/data-resources/{resource_id}/verify", headers=headers)
    row = repository.rows[resource_id]
    assert verified.status_code == 200
    assert verified.json()["outcome"] == "unavailable"
    assert row.validation_status == "VALID"
    assert row.last_verified_at == previous
    assert row.last_checked_at > previous


def test_verify_reports_a_type_change_without_replacing_the_stored_type(api) -> None:
    test_client, repository, introspector = api
    headers = _auth(MANAGE_ROLE)
    created = test_client.post(
        "/api/v1/data-resources",
        json={"source_id": 1, "schema_name": "gis", "object_name": "parcels"},
        headers=headers,
    )
    resource_id = created.json()["id"]
    introspector.kind = "VIEW"
    verified = test_client.post(f"/api/v1/data-resources/{resource_id}/verify", headers=headers)
    assert verified.status_code == 200
    assert verified.json()["outcome"] == "incompatible"
    assert repository.rows[resource_id].validation_status == "ERROR"
    assert repository.rows[resource_id].object_type == "TABLE"


def test_discovery_failure_does_not_invent_a_resource(api) -> None:
    test_client, repository, introspector = api
    introspector.error = ConnectivityFailed()
    down = test_client.get("/api/v1/data-sources/1/schemas", headers=_auth(DISCOVER_ROLE))
    assert down.status_code == 422
    assert down.json()["error"]["code"] == "connectivity_failed"
    assert repository.sources[1].is_active is True
    introspector.error = PrivilegeRejected()
    forbidden = test_client.get("/api/v1/data-sources/1/schemas", headers=_auth(DISCOVER_ROLE))
    assert forbidden.status_code == 422
    assert forbidden.json()["error"]["code"] == "discovery_forbidden"
    assert repository.sources[1].is_active is False
    assert repository.rows == {}


def test_missing_credential_does_not_connect(api) -> None:
    test_client, repository, introspector = api
    repository.sources[1] = _source(credential_reference="env:MISSING")
    response = test_client.get("/api/v1/data-sources/1/schemas", headers=_auth(DISCOVER_ROLE))
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "credential_unavailable"
    assert introspector.calls == []


def test_verify_rejects_a_schema_removed_from_the_allow_list(api) -> None:
    test_client, repository, introspector = api
    headers = _auth(MANAGE_ROLE)
    created = test_client.post(
        "/api/v1/data-resources",
        json={"source_id": 1, "schema_name": "gis", "object_name": "parcels"},
        headers=headers,
    )
    resource_id = created.json()["id"]
    checked = repository.rows[resource_id].last_checked_at
    repository.rows[resource_id].schema_name = "secret"
    verified = test_client.post(f"/api/v1/data-resources/{resource_id}/verify", headers=headers)
    assert verified.status_code == 422
    assert verified.json()["error"]["code"] == "schema_not_allowed"
    assert repository.rows[resource_id].last_checked_at == checked
    assert repository.rows[resource_id].validation_status == "VALID"
    assert introspector.calls == ["describe"]


def test_internal_catalog_and_inactive_verification_do_not_connect(api) -> None:
    test_client, repository, introspector = api
    headers = _auth(MANAGE_ROLE)
    created = test_client.post(
        "/api/v1/data-resources",
        json={"source_id": 1, "schema_name": "gis", "object_name": "parcels"},
        headers=headers,
    )
    resource_id = created.json()["id"]
    checked = repository.rows[resource_id].last_checked_at
    repository.sources[1] = _source(is_active=False)
    inactive = test_client.post(f"/api/v1/data-resources/{resource_id}/verify", headers=headers)
    assert inactive.status_code == 409
    assert inactive.json()["error"]["code"] == "source_inactive"
    assert repository.rows[resource_id].last_checked_at == checked
    repository.sources[1] = _source(host="127.0.0.1", database_name="ide_test")
    discovered = test_client.get("/api/v1/data-sources/1/schemas", headers=_auth(DISCOVER_ROLE))
    assert discovered.status_code == 200
    assert discovered.json()["items"] == ["gis"]
    assert introspector.calls == ["describe", "schemas"]


def _register(test_client: TestClient, name: str = "parcels") -> int:
    response = test_client.post(
        "/api/v1/data-resources",
        json={"source_id": 1, "schema_name": "gis", "object_name": name},
        headers=_auth(MANAGE_ROLE),
    )
    assert response.status_code == 201
    return int(response.json()["id"])


def _config(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "display_names": {"es": "Nombre"},
        "display_order": 2,
        "is_visible": True,
        "is_editable": False,
        "is_required": None,
        "is_primary_geometry": False,
    }
    body.update(overrides)
    return body


def test_unconfigured_columns_use_defaults_and_live_structure(api) -> None:
    test_client, repository, introspector = api
    resource_id = _register(test_client)
    assert repository.rows[resource_id].is_active is False
    listed = test_client.get(
        f"/api/v1/data-resources/{resource_id}/columns",
        headers=_auth(DISCOVER_ROLE),
    )
    assert listed.status_code == 200
    body = listed.json()
    assert body["display_srid"] is None
    assert body["object_type"] == "TABLE"
    columns = {column["name"]: column for column in body["columns"]}
    assert columns["country_code"]["in_primary_key"] is True
    assert columns["local_id"]["in_primary_key"] is True
    assert columns["name"]["in_primary_key"] is False
    assert columns["name"]["nullable"] is True
    assert columns["name"]["configured"] is False
    assert columns["name"]["is_visible"] is True
    assert columns["name"]["is_editable"] is False
    assert columns["name"]["is_required"] is None
    assert columns["name"]["is_primary_geometry"] is False
    assert columns["name"]["structurally_editable"] is True
    assert columns["geom"]["geometry"]["srid"] == 4326
    assert columns["geom"]["geometry"]["storage"] == "geometry"
    assert columns["loose"]["geometry"]["srid"] is None
    assert columns["code"]["identity"] == "always"
    assert columns["code"]["structurally_editable"] is False
    assert columns["title"]["generated"] is True
    assert columns["title"]["structurally_editable"] is False
    assert repository.columns == {}
    owners_id = _register(test_client, "owners")
    owners = test_client.get(
        f"/api/v1/data-resources/{owners_id}/columns",
        headers=_auth(DISCOVER_ROLE),
    )
    owner_columns = {column["name"]: column for column in owners.json()["columns"]}
    assert owner_columns["owner_id"]["in_primary_key"] is True
    assert owner_columns["country_code"]["in_foreign_key"] is True
    assert owner_columns["local_id"]["in_foreign_key"] is True
    assert owner_columns["owner_id"]["in_foreign_key"] is False
    assert introspector.calls == ["describe", "describe", "describe", "describe"]


def test_column_preferences_do_not_change_postgresql_structure(api) -> None:
    test_client, repository, _introspector = api
    resource_id = _register(test_client)
    headers = _auth(MANAGE_ROLE)
    updated = test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/name/config",
        json=_config(
            display_names={"es": "Nombre", "en": "Name"},
            display_order=3,
            is_visible=False,
            is_editable=True,
            is_required=True,
        ),
        headers=headers,
    )
    assert updated.status_code == 200
    body = updated.json()
    assert body["display_names"] == {"es": "Nombre", "en": "Name"}
    assert body["display_order"] == 3
    assert body["is_visible"] is False
    assert body["is_editable"] is True
    assert body["is_required"] is True
    assert body["nullable"] is True
    assert body["configured"] is True
    assert body["name"] == "name"
    listed = test_client.get(
        f"/api/v1/data-resources/{resource_id}/columns",
        headers=_auth(DISCOVER_ROLE),
    )
    visible = {column["name"]: column for column in listed.json()["columns"]}
    assert "name" in visible
    assert visible["name"]["is_visible"] is False
    assert len(repository.columns) == 1
    stored = repository.get_column(resource_id, "name")
    assert stored is not None
    assert stored.column_name == "name"


def test_missing_and_unsafe_columns_are_rejected(api) -> None:
    test_client, repository, introspector = api
    resource_id = _register(test_client)
    headers = _auth(MANAGE_ROLE)
    missing = test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/absent/config",
        json=_config(),
        headers=headers,
    )
    generated = test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/title/config",
        json=_config(is_editable=True),
        headers=headers,
    )
    identity = test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/code/config",
        json=_config(is_editable=True),
        headers=headers,
    )
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "column_not_found"
    assert generated.json()["error"]["code"] == "column_not_editable"
    assert identity.json()["error"]["code"] == "column_not_editable"
    assert repository.columns == {}
    assert introspector.calls == ["describe", "describe", "describe", "describe"]


def test_one_spatial_column_can_be_the_primary_geometry(api) -> None:
    test_client, repository, _introspector = api
    resource_id = _register(test_client)
    headers = _auth(MANAGE_ROLE)
    attribute = test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/name/config",
        json=_config(is_primary_geometry=True),
        headers=headers,
    )
    first = test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/geom/config",
        json=_config(is_primary_geometry=True, is_editable=False),
        headers=headers,
    )
    second = test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/loose/config",
        json=_config(is_primary_geometry=True, is_editable=False),
        headers=headers,
    )
    assert attribute.status_code == 422
    assert attribute.json()["error"]["code"] == "geometry_not_spatial"
    assert first.status_code == 200
    assert first.json()["is_primary_geometry"] is True
    assert first.json()["geometry"]["srid"] == 4326
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "primary_geometry_conflict"
    assert repository.primary_geometry(resource_id).column_name == "geom"


def test_views_cannot_be_marked_editable(api) -> None:
    test_client, _repository, _introspector = api
    headers = _auth(MANAGE_ROLE)
    view_id = _register(test_client, "parcel_names")
    summary_id = _register(test_client, "parcel_summary")
    view = test_client.put(
        f"/api/v1/data-resources/{view_id}/columns/name/config",
        json=_config(is_editable=True),
        headers=headers,
    )
    summary = test_client.put(
        f"/api/v1/data-resources/{summary_id}/columns/country_code/config",
        json=_config(is_editable=True),
        headers=headers,
    )
    readable = test_client.put(
        f"/api/v1/data-resources/{view_id}/columns/name/config",
        json=_config(is_editable=False, is_visible=True),
        headers=headers,
    )
    assert view.json()["error"]["code"] == "column_not_editable"
    assert summary.json()["error"]["code"] == "column_not_editable"
    assert readable.status_code == 200
    assert readable.json()["structurally_editable"] is False
    assert readable.json()["is_editable"] is False


def test_display_srid_is_a_preference_checked_against_postgis(api) -> None:
    test_client, repository, introspector = api
    resource_id = _register(test_client)
    headers = _auth(MANAGE_ROLE)
    path = f"/api/v1/data-resources/{resource_id}/display-srid"
    accepted = test_client.patch(path, json={"display_srid": 4326}, headers=headers)
    unknown = test_client.patch(path, json={"display_srid": 999999}, headers=headers)
    introspector.spatial_catalog = False
    unavailable = test_client.patch(path, json={"display_srid": 3857}, headers=headers)
    introspector.spatial_catalog = True
    cleared = test_client.patch(path, json={"display_srid": None}, headers=headers)
    invalid = test_client.patch(path, json={"display_srid": 0}, headers=headers)
    assert accepted.status_code == 200
    assert accepted.json()["display_srid"] == 4326
    assert unknown.status_code == 422
    assert unknown.json()["error"]["code"] == "srid_not_found"
    assert unavailable.json()["error"]["code"] == "srid_unavailable"
    assert cleared.status_code == 200
    assert cleared.json()["display_srid"] is None
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "validation_error"
    assert repository.rows[resource_id].display_srid is None
    assert introspector.calls.count("srid") == 3
    listed = test_client.get(
        f"/api/v1/data-resources/{resource_id}/columns",
        headers=_auth(DISCOVER_ROLE),
    )
    assert listed.json()["display_srid"] is None
    assert listed.json()["columns"][3]["geometry"]["srid"] == 4326


def test_column_configuration_follows_source_and_resource_gates(api) -> None:
    test_client, repository, introspector = api
    missing = test_client.get("/api/v1/data-resources/9/columns", headers=_auth(DISCOVER_ROLE))
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    resource_id = _register(test_client)
    repository.sources[1] = _source(is_active=False)
    inactive = test_client.get(
        f"/api/v1/data-resources/{resource_id}/columns",
        headers=_auth(DISCOVER_ROLE),
    )
    assert inactive.status_code == 409
    assert inactive.json()["error"]["code"] == "source_inactive"
    repository.sources[1] = _source()
    repository.enabled[1] = set()
    blocked = test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/name/config",
        json=_config(),
        headers=_auth(MANAGE_ROLE),
    )
    assert blocked.status_code == 422
    assert blocked.json()["error"]["code"] == "schema_not_allowed"
    assert repository.columns == {}
    repository.enabled[1] = {"gis"}
    introspector.error = ConnectivityFailed()
    failed = test_client.get(
        f"/api/v1/data-resources/{resource_id}/columns",
        headers=_auth(DISCOVER_ROLE),
    )
    assert failed.status_code == 422
    assert failed.json()["error"]["code"] == "connectivity_failed"
    assert repository.columns == {}
    anonymous = test_client.get(f"/api/v1/data-resources/{resource_id}/columns")
    assert anonymous.status_code == 401
    discover_write = test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/name/config",
        json=_config(),
        headers=_auth(DISCOVER_ROLE),
    )
    manage_read = test_client.get(
        f"/api/v1/data-resources/{resource_id}/columns",
        headers=_auth(MANAGE_ROLE),
    )
    assert discover_write.status_code == 403
    assert manage_read.status_code == 403


def _patch(test_client: TestClient, resource_id: int, column: str, body: dict[str, object]):
    return test_client.patch(
        f"/api/v1/data-resources/{resource_id}/columns/{column}/config",
        json=body,
        headers=_auth(MANAGE_ROLE),
    )


def test_patch_changes_only_the_supplied_properties(api) -> None:
    test_client, _repository, _introspector = api
    resource_id = _register(test_client)
    path = f"/api/v1/data-resources/{resource_id}/columns/name/config"
    created = test_client.put(
        path,
        json=_config(
            display_names={"es": "Nombre", "en": "Name"},
            display_order=4,
            is_visible=True,
            is_editable=True,
            is_required=True,
        ),
        headers=_auth(MANAGE_ROLE),
    )
    assert created.status_code == 200
    hidden = _patch(test_client, resource_id, "name", {"is_visible": False})
    assert hidden.status_code == 200
    body = hidden.json()
    assert body["is_visible"] is False
    assert body["display_names"] == {"es": "Nombre", "en": "Name"}
    assert body["display_order"] == 4
    assert body["is_editable"] is True
    assert body["is_required"] is True
    assert body["is_primary_geometry"] is False
    ordered = _patch(test_client, resource_id, "name", {"display_order": 2, "is_editable": False})
    assert ordered.json()["display_order"] == 2
    assert ordered.json()["is_editable"] is False
    assert ordered.json()["is_visible"] is False
    assert ordered.json()["is_required"] is True
    optional = _patch(test_client, resource_id, "name", {"is_required": None})
    assert optional.json()["is_required"] is None
    assert optional.json()["display_order"] == 2
    renamed = _patch(
        test_client,
        resource_id,
        "name",
        {"display_names": {"es": "Nombre visible"}},
    )
    assert renamed.json()["display_names"] == {"es": "Nombre visible", "en": "Name"}
    removed = _patch(test_client, resource_id, "name", {"display_names": {"en": None}})
    assert removed.json()["display_names"] == {"es": "Nombre visible"}
    cleared = _patch(test_client, resource_id, "name", {"display_names": None})
    assert cleared.json()["display_names"] is None
    assert cleared.json()["display_order"] == 2
    assert cleared.json()["is_visible"] is False
    unordered = _patch(test_client, resource_id, "name", {"display_order": None})
    assert unordered.json()["display_order"] is None
    assert unordered.json()["is_visible"] is False


def test_patch_creates_defaults_and_put_still_replaces(api) -> None:
    test_client, repository, _introspector = api
    resource_id = _register(test_client)
    created = _patch(test_client, resource_id, "name", {"is_visible": False})
    assert created.status_code == 200
    assert created.json()["configured"] is True
    assert created.json()["is_visible"] is False
    assert created.json()["is_editable"] is False
    assert created.json()["is_required"] is None
    assert created.json()["display_names"] is None
    assert created.json()["display_order"] is None
    assert created.json()["is_primary_geometry"] is False
    assert len(repository.columns) == 1
    replaced = test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/name/config",
        json=_config(display_names={"es": "Solo"}, is_visible=True),
        headers=_auth(MANAGE_ROLE),
    )
    assert replaced.status_code == 200
    assert replaced.json()["display_names"] == {"es": "Solo"}
    assert replaced.json()["is_visible"] is True
    assert replaced.json()["display_order"] == 2
    languages = {code: code for code in ("es", "en", "pt", "fr", "de", "it", "nl", "sv")}
    stored = test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/name/config",
        json=_config(display_names=languages),
        headers=_auth(MANAGE_ROLE),
    )
    overflow = _patch(test_client, resource_id, "name", {"display_names": {"ca": "Geometria"}})
    assert stored.status_code == 200
    assert overflow.status_code == 422
    assert overflow.json()["error"]["code"] == "display_names_invalid"
    listed = test_client.get(
        f"/api/v1/data-resources/{resource_id}/columns",
        headers=_auth(DISCOVER_ROLE),
    )
    current = {column["name"]: column for column in listed.json()["columns"]}
    assert current["name"]["display_names"] == languages


def test_patch_rejects_empty_unknown_and_unsafe_changes(api) -> None:
    test_client, repository, _introspector = api
    resource_id = _register(test_client)
    headers = _auth(MANAGE_ROLE)
    path = f"/api/v1/data-resources/{resource_id}/columns/name/config"
    empty = test_client.patch(path, json={}, headers=headers)
    unknown = test_client.patch(path, json={"title": "Nombre"}, headers=headers)
    blank = test_client.patch(path, json={"display_names": {"es": " "}}, headers=headers)
    language = test_client.patch(
        path,
        json={"display_names": {"spanish": "Nombre"}},
        headers=headers,
    )
    null_flag = test_client.patch(path, json={"is_visible": None}, headers=headers)
    missing = _patch(test_client, resource_id, "absent", {"is_visible": False})
    attribute = _patch(test_client, resource_id, "name", {"is_primary_geometry": True})
    generated = _patch(test_client, resource_id, "title", {"is_editable": True})
    assert empty.status_code == 422
    assert empty.json()["error"]["code"] == "validation_error"
    assert unknown.json()["error"]["code"] == "validation_error"
    assert blank.json()["error"]["code"] == "validation_error"
    assert language.json()["error"]["code"] == "validation_error"
    assert null_flag.json()["error"]["code"] == "validation_error"
    assert missing.json()["error"]["code"] == "column_not_found"
    assert attribute.json()["error"]["code"] == "geometry_not_spatial"
    assert generated.json()["error"]["code"] == "column_not_editable"
    assert repository.columns == {}
    first = _patch(test_client, resource_id, "geom", {"is_primary_geometry": True})
    second = _patch(test_client, resource_id, "loose", {"is_primary_geometry": True})
    assert first.status_code == 200
    assert second.json()["error"]["code"] == "primary_geometry_conflict"
    assert repository.primary_geometry(resource_id).column_name == "geom"
    anonymous = test_client.patch(path, json={"is_visible": False})
    forbidden = test_client.patch(path, json={"is_visible": False}, headers=_auth(DISCOVER_ROLE))
    assert anonymous.status_code == 401
    assert forbidden.status_code == 403


def test_activation_requires_a_valid_relation_and_records_require_it(api) -> None:
    test_client, repository, introspector = api
    resource_id = _register(test_client)
    records = f"/api/v1/data-resources/{resource_id}/records"
    blocked = test_client.get(records, headers=_auth(DISCOVER_ROLE))
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "resource_inactive"
    assert introspector.records.reads == []
    enabled = test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": True},
        headers=_auth(MANAGE_ROLE),
    )
    assert enabled.status_code == 200
    assert enabled.json()["is_active"] is True
    repository.published_resources.add(resource_id)
    blocked = test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": False},
        headers=_auth(MANAGE_ROLE),
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "publication_exposed"
    assert repository.rows[resource_id].is_active is True
    repository.published_resources.clear()
    disabled = test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": False},
        headers=_auth(MANAGE_ROLE),
    )
    assert disabled.json()["is_active"] is False
    assert repository.rows[resource_id].validation_status == "VALID"
    missing = test_client.patch(
        "/api/v1/data-resources/9/status",
        json={"is_active": True},
        headers=_auth(MANAGE_ROLE),
    )
    assert missing.status_code == 404
    restored = test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": True},
        headers=_auth(MANAGE_ROLE),
    )
    assert restored.json()["is_active"] is True
    introspector.missing.add("parcels")
    failed = test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": True},
        headers=_auth(MANAGE_ROLE),
    )
    assert failed.json()["error"]["code"] == "object_not_found"
    assert repository.rows[resource_id].is_active is False
    introspector.missing.clear()
    introspector.kind = "VIEW"
    changed = test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": True},
        headers=_auth(MANAGE_ROLE),
    )
    assert changed.json()["error"]["code"] == "resource_not_valid"
    assert repository.rows[resource_id].is_active is False
    introspector.kind = "TABLE"
    repository.sources[1] = _source(is_active=False)
    quiet = test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": False},
        headers=_auth(MANAGE_ROLE),
    )
    assert quiet.status_code == 200
    forbidden = test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": True},
        headers=_auth(DISCOVER_ROLE),
    )
    assert forbidden.status_code == 403


def test_record_page_uses_the_key_visibility_and_display_srid(api) -> None:
    test_client, repository, introspector = api
    resource_id = _register(test_client)
    headers = _auth(MANAGE_ROLE)
    test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": True},
        headers=headers,
    )
    test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/name/config",
        json=_config(is_visible=False, is_editable=True, is_required=True),
        headers=headers,
    )
    test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/local_id/config",
        json=_config(display_order=1, is_editable=False),
        headers=headers,
    )
    test_client.put(
        f"/api/v1/data-resources/{resource_id}/columns/geom/config",
        json=_config(is_primary_geometry=True, is_editable=False),
        headers=headers,
    )
    repository.rows[resource_id].display_srid = 97433
    introspector.known_srids.add(97433)
    introspector.records.rows = [(1, '{"type":"Point","coordinates":[1,2]}', "AR", None, 7, "AR1")]
    introspector.records.total = 1
    listed = test_client.get(
        f"/api/v1/data-resources/{resource_id}/records",
        params={"limit": 1, "offset": 0, "sort_by": "local_id", "sort_order": "desc"},
        headers=_auth(DISCOVER_ROLE),
    )
    assert listed.status_code == 200
    body = listed.json()
    assert body["limit"] == 1
    assert body["offset"] == 0
    assert body["total"] == 1
    assert body["pagination_stable"] is True
    names = [column["name"] for column in body["columns"]]
    assert names[0] == "local_id"
    assert "name" not in names
    geom = next(column for column in body["columns"] if column["name"] == "geom")
    assert geom["is_primary_geometry"] is True
    assert geom["geometry_srid"] == 4326
    assert [cell["column"] for cell in body["items"][0]["values"]] == names
    cells = {cell["column"]: cell["value"] for cell in body["items"][0]["values"]}
    assert cells["geom"]["srid"] == 97433
    assert cells["geom"]["geojson"]["type"] == "Point"
    assert cells["loose"] is None
    query = introspector.records.reads[-1]
    assert query.order[0] == ("local_id", "desc")
    assert ("country_code", "asc") in query.order
    planned = {column.name: column for column in query.columns}
    assert "name" not in planned
    assert planned["geom"].transform is True
    assert planned["geom"].output_srid == 97433
    assert planned["loose"].transform is False
    assert planned["loose"].output_srid is None
    reads = len(introspector.records.reads)
    repository.enabled[1] = set()
    disabled_schema = test_client.get(
        f"/api/v1/data-resources/{resource_id}/records",
        headers=_auth(DISCOVER_ROLE),
    )
    assert disabled_schema.json()["error"]["code"] == "schema_not_allowed"
    assert len(introspector.records.reads) == reads
    repository.enabled[1] = {"gis"}
    repository.sources[1] = _source(is_active=False)
    inactive_source = test_client.get(
        f"/api/v1/data-resources/{resource_id}/records",
        headers=_auth(DISCOVER_ROLE),
    )
    assert inactive_source.json()["error"]["code"] == "source_inactive"


def test_missing_source_srid_returns_rows_without_transform(api) -> None:
    test_client, repository, introspector = api
    introspector.extra["local_markers"] = RelationDetail(
        schema_name="gis",
        object_name="local_markers",
        object_type="TABLE",
        columns=(
            ColumnFact("id_arbol", "integer", False, 1),
            ColumnFact("geom", "geometry(Point,97433)", True, 2),
        ),
        primary_key=None,
        foreign_keys=(),
        geometries=(GeometryFact("geom", "geometry", "POINT", 97433, 2),),
    )
    resource_id = _register(test_client, "local_markers")
    test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": True},
        headers=_auth(MANAGE_ROLE),
    )
    repository.rows[resource_id].display_srid = 4326
    introspector.records.rows = [(7, '{"type":"Point","coordinates":[1,2]}')]
    introspector.records.total = 2
    listed = test_client.get(
        f"/api/v1/data-resources/{resource_id}/records",
        params={"limit": 1, "offset": 0, "sort_by": "id_arbol", "sort_order": "asc"},
        headers=_auth(DISCOVER_ROLE),
    )
    assert listed.status_code == 200
    body = listed.json()
    assert body["total"] == 2
    assert body["pagination_stable"] is False
    cells = {cell["column"]: cell["value"] for cell in body["items"][0]["values"]}
    assert cells["id_arbol"] == 7
    assert cells["geom"]["srid"] == 97433
    assert cells["geom"]["geojson"]["coordinates"] == [1, 2]
    planned = {column.name: column for column in introspector.records.reads[-1].columns}
    assert planned["geom"].transform is False
    assert planned["geom"].output_srid == 97433


def test_geometry_internal_error_is_not_connectivity() -> None:
    from ide.modules.data_resources.records import _geometry_message

    class Diag:
        message_primary = "Cannot find SRID (97433) in spatial_ref_sys"

    class Missing(Exception):
        diag = Diag()
        sqlstate = "XX000"

    class Other:
        class Nested:
            message_primary = "could not find pathkey item to sort"

        diag = Nested()

    assert _geometry_message(Missing()) is True
    assert _geometry_message(Other()) is False


def test_record_query_rejects_unstable_sorts_filters_and_injection(api) -> None:
    test_client, repository, introspector = api
    resource_id = _register(test_client)
    view_id = _register(test_client, "parcel_names")
    headers = _auth(MANAGE_ROLE)
    discover = _auth(DISCOVER_ROLE)
    test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": True},
        headers=headers,
    )
    test_client.patch(
        f"/api/v1/data-resources/{view_id}/status",
        json={"is_active": True},
        headers=headers,
    )
    records = f"/api/v1/data-resources/{resource_id}/records"
    view_records = f"/api/v1/data-resources/{view_id}/records"
    unstable = test_client.get(view_records, headers=discover)
    geometry = test_client.get(f"{records}?sort_by=geom", headers=discover)
    unordered = test_client.get(f"{records}?sort_by=title", headers=discover)
    missing = test_client.get(f"{records}?sort_by=absent", headers=discover)
    incompatible = test_client.get(
        records + '?filters=[{"column":"local_id","operator":"contains","value":"1"}]',
        headers=discover,
    )
    payload = '[{"column":"name","operator":"eq","value":"\'; DROP TABLE gis.parcels; --"}]'
    injected = test_client.get(records, params={"filters": payload}, headers=discover)
    assert unstable.json()["error"]["code"] == "unstable_order"
    assert geometry.json()["error"]["code"] == "sort_not_allowed"
    assert unordered.json()["error"]["code"] == "sort_not_allowed"
    assert missing.status_code == 404
    assert incompatible.json()["error"]["code"] == "filter_not_allowed"
    assert injected.status_code == 200
    assert introspector.records.reads[-1].filters[0].value == "'; DROP TABLE gis.parcels; --"
    assert "DROP TABLE" not in introspector.records.reads[-1].schema_name
    owners_id = _register(test_client, "owners")
    test_client.patch(
        f"/api/v1/data-resources/{owners_id}/status",
        json={"is_active": True},
        headers=headers,
    )
    owners = test_client.get(
        f"/api/v1/data-resources/{owners_id}/records",
        headers=discover,
    )
    assert owners.status_code == 200
    assert owners.json()["pagination_stable"] is True
    assert "items" in owners.json() and "columns" in owners.json()
    assert introspector.records.reads[-1].order == (("owner_id", "asc"),)
    ordered_view = test_client.get(view_records, params={"sort_by": "name"}, headers=discover)
    assert ordered_view.status_code == 200
    assert ordered_view.json()["pagination_stable"] is False
    assert introspector.records.reads[-1].order == (("name", "asc"),)
    combined = (
        '[{"column":"name","operator":"contains","value":"Parque"},'
        '{"column":"code","operator":"is_null","value":false}]'
    )
    accepted = test_client.get(records, params={"filters": combined}, headers=discover)
    assert accepted.status_code == 200
    assert [item.operator for item in introspector.records.reads[-1].filters] == [
        "contains",
        "is_null",
    ]
    unknown = test_client.get(
        records,
        params={"filters": '[{"column":"name","operator":"like","value":"a"}]'},
        headers=discover,
    )
    malformed = test_client.get(records, params={"filters": "{}"}, headers=discover)
    assert unknown.json()["error"]["code"] == "validation_error"
    assert malformed.json()["error"]["code"] == "validation_error"
    oversized = test_client.get(f"{records}?limit=101", headers=discover)
    assert oversized.status_code == 422
    introspector.missing.add("parcels")
    gone = test_client.get(records, headers=discover)
    assert gone.json()["error"]["code"] == "object_not_found"
    introspector.missing.clear()
    repository.rows[resource_id].schema_name = "secret"
    hidden = test_client.get(records, headers=discover)
    assert hidden.json()["error"]["code"] == "schema_not_allowed"
    repository.rows[resource_id].schema_name = "gis"
    introspector.records.error = ConnectivityFailed()
    failed = test_client.get(records, headers=discover)
    assert failed.json()["error"]["code"] == "connectivity_failed"
    assert test_client.get(records).status_code == 401
    assert test_client.get(records, headers=headers).status_code == 403


def test_records_without_a_primary_key_use_a_verified_unique_key(api) -> None:
    test_client, _repository, introspector = api
    introspector.extra["codes"] = RelationDetail(
        schema_name="gis",
        object_name="codes",
        object_type="TABLE",
        columns=(
            ColumnFact("code", "text", False, 1),
            ColumnFact("label", "text", True, 2),
        ),
        primary_key=None,
        foreign_keys=(),
        geometries=(),
        unique_keys=(KeyFact("codes_code_key", ("code",)),),
    )
    introspector.extra["pairs"] = RelationDetail(
        schema_name="gis",
        object_name="pairs",
        object_type="TABLE",
        columns=(
            ColumnFact("country_code", "text", False, 1),
            ColumnFact("local_id", "integer", False, 2),
        ),
        primary_key=None,
        foreign_keys=(),
        geometries=(),
        unique_keys=(KeyFact("pairs_key", ("country_code", "local_id")),),
    )
    introspector.extra["optional_codes"] = RelationDetail(
        schema_name="gis",
        object_name="optional_codes",
        object_type="TABLE",
        columns=(
            ColumnFact("code", "text", True, 1),
            ColumnFact("label", "text", True, 2),
        ),
        primary_key=None,
        foreign_keys=(),
        geometries=(),
        unique_keys=(KeyFact("optional_codes_code_key", ("code",)),),
    )
    introspector.extra["distinct_codes"] = RelationDetail(
        schema_name="gis",
        object_name="distinct_codes",
        object_type="TABLE",
        columns=(
            ColumnFact("code", "text", True, 1),
            ColumnFact("marker", "integer", False, 2),
        ),
        primary_key=None,
        foreign_keys=(),
        geometries=(),
        unique_keys=(KeyFact("distinct_codes_code_key", ("code",), True),),
    )
    introspector.extra["places"] = RelationDetail(
        schema_name="gis",
        object_name="places",
        object_type="TABLE",
        columns=(
            ColumnFact("name", "text", True, 1),
            ColumnFact("geom", "geometry", True, 2),
        ),
        primary_key=None,
        foreign_keys=(),
        geometries=(GeometryFact("geom", "geometry", None, None, None),),
        unique_keys=(KeyFact("places_geom_key", ("geom",)),),
    )
    introspector.extra["labels"] = RelationDetail(
        schema_name="gis",
        object_name="labels",
        object_type="TABLE",
        columns=(
            ColumnFact("label", "text", True, 1),
            ColumnFact("marker", "integer", False, 2),
        ),
        primary_key=None,
        foreign_keys=(),
        geometries=(),
    )
    headers = _auth(MANAGE_ROLE)
    discover = _auth(DISCOVER_ROLE)

    def activate(name: str) -> str:
        resource_id = _register(test_client, name)
        enabled = test_client.patch(
            f"/api/v1/data-resources/{resource_id}/status",
            json={"is_active": True},
            headers=headers,
        )
        assert enabled.status_code == 200
        return f"/api/v1/data-resources/{resource_id}/records"

    codes = activate("codes")
    listed = test_client.get(codes, headers=discover)
    assert listed.status_code == 200
    assert listed.json()["pagination_stable"] is True
    assert set(listed.json()) >= {"items", "columns", "limit", "offset", "total"}
    assert introspector.records.reads[-1].order == (("code", "asc"),)
    resorted = test_client.get(
        codes,
        params={"sort_by": "label", "sort_order": "desc"},
        headers=discover,
    )
    assert resorted.json()["pagination_stable"] is True
    assert introspector.records.reads[-1].order == (("label", "desc"), ("code", "asc"))
    filtered = test_client.get(
        codes,
        params={"filters": '[{"column":"label","operator":"contains","value":"Parque"}]'},
        headers=discover,
    )
    assert filtered.status_code == 200
    assert introspector.records.reads[-1].filters[0].column == "label"

    pairs = activate("pairs")
    paired = test_client.get(pairs, headers=discover)
    assert paired.json()["pagination_stable"] is True
    assert introspector.records.reads[-1].order == (
        ("country_code", "asc"),
        ("local_id", "asc"),
    )

    optional = activate("optional_codes")
    missing_sort = test_client.get(optional, headers=discover)
    assert missing_sort.status_code == 422
    assert missing_sort.json()["error"]["code"] == "unstable_order"
    optional_page = test_client.get(optional, params={"sort_by": "label"}, headers=discover)
    assert optional_page.status_code == 200
    assert optional_page.json()["pagination_stable"] is False
    assert introspector.records.reads[-1].order == (("label", "asc"),)

    distinct = activate("distinct_codes")
    distinct_page = test_client.get(distinct, headers=discover)
    assert distinct_page.json()["pagination_stable"] is True
    assert introspector.records.reads[-1].order == (("code", "asc"),)

    places = activate("places")
    assert test_client.get(places, headers=discover).json()["error"]["code"] == "unstable_order"
    geometry = test_client.get(places, params={"sort_by": "geom"}, headers=discover)
    assert geometry.json()["error"]["code"] == "sort_not_allowed"
    placed = test_client.get(places, params={"sort_by": "name"}, headers=discover)
    assert placed.json()["pagination_stable"] is False

    labels = activate("labels")
    assert (
        test_client.get(labels, params={"sort_by": "absent"}, headers=discover).status_code == 404
    )
    introspector.records.rows = [("same", 1), ("same", 2)]
    introspector.records.total = 2
    duplicated = test_client.get(labels, params={"sort_by": "label"}, headers=discover)
    body = duplicated.json()
    assert body["pagination_stable"] is False
    assert body["total"] == 2
    markers = {
        cell["value"]
        for row in body["items"]
        for cell in row["values"]
        if cell["column"] == "marker"
    }
    assert markers == {1, 2}


def test_compiled_record_sql_binds_filter_values() -> None:
    from ide.modules.data_resources.records import (
        RecordColumnPlan,
        RecordFilterPlan,
        RecordRead,
        compile_record_query,
    )

    statement, parameters = compile_record_query(
        RecordRead(
            schema_name="gis",
            object_name="parcels",
            columns=(
                RecordColumnPlan("name", "value", None, None, False),
                RecordColumnPlan("geom", "geojson", 4326, 97433, True),
            ),
            filters=(
                RecordFilterPlan("name", "contains", "'; DROP TABLE gis.parcels; --", None),
                RecordFilterPlan("local_id", "eq", 2, "integer"),
            ),
            order=(("country_code", "asc"), ("local_id", "asc")),
            limit=20,
            offset=5,
        )
    )
    rendered = statement.as_string(None)
    assert "DROP TABLE" not in rendered
    assert "ST_AsGeoJSON" in rendered
    assert ", 6, 0)" in rendered
    assert "ST_Transform" in rendered
    assert "ctid" not in rendered
    assert parameters == [
        "%'; DROP TABLE gis.parcels; --%",
        "2",
        97433,
        "%'; DROP TABLE gis.parcels; --%",
        "2",
        20,
        5,
    ]


def test_queryable_resources_are_readable_without_administration(api) -> None:
    test_client, repository, _introspector = api
    resource_id = _register(test_client)
    inactive_id = _register(test_client, "parcel_names")
    headers = _auth(MANAGE_ROLE)
    discover = _auth(DISCOVER_ROLE)
    test_client.patch(
        f"/api/v1/data-resources/{resource_id}/status",
        json={"is_active": True},
        headers=headers,
    )
    listed = test_client.get("/api/v1/data-resources/queryable", headers=discover)
    assert listed.status_code == 200
    body = listed.json()
    assert body["total"] == 2
    active = next(item for item in body["items"] if item["id"] == resource_id)
    inactive = next(item for item in body["items"] if item["id"] == inactive_id)
    assert active["schema_name"] == "gis"
    assert active["object_name"] == "parcels"
    assert active["source_name"] == "cadastre"
    assert active["available"] is True
    assert inactive["available"] is False
    assert inactive["is_active"] is False
    rendered = listed.text
    assert "credential" not in rendered
    assert "password" not in rendered
    assert "203.0.113.10" not in rendered
    assert "reader" not in rendered
    detail = test_client.get(f"/api/v1/data-resources/queryable/{resource_id}", headers=discover)
    assert detail.status_code == 200
    assert detail.json()["id"] == resource_id
    records = test_client.get(f"/api/v1/data-resources/{resource_id}/records", headers=discover)
    assert records.status_code == 200
    names = test_client.get(f"/api/v1/data-resources/{inactive_id}/records", headers=discover)
    assert names.status_code == 409
    assert names.json()["error"]["code"] == "resource_inactive"
    assert test_client.get("/api/v1/data-resources", headers=discover).status_code == 403
    assert (
        test_client.get(f"/api/v1/data-resources/{resource_id}", headers=discover).status_code
        == 403
    )
    assert test_client.get("/api/v1/data-resources/queryable").status_code == 401
    assert test_client.get(f"/api/v1/data-resources/{resource_id}/records").status_code == 401
    forbidden = test_client.get(
        "/api/v1/data-resources/queryable",
        headers=_auth("ide-data-sources-manager"),
    )
    assert forbidden.status_code == 403
    assert (
        test_client.get(
            f"/api/v1/data-resources/{resource_id}/records",
            headers=_auth("ide-data-sources-manager"),
        ).status_code
        == 403
    )
    repository.enabled[1] = set()
    hidden = test_client.get(f"/api/v1/data-resources/queryable/{resource_id}", headers=discover)
    assert hidden.json()["available"] is False
    repository.enabled[1] = {"gis"}
    repository.sources[1].is_active = False
    unavailable = test_client.get(
        f"/api/v1/data-resources/queryable/{resource_id}",
        headers=discover,
    )
    assert unavailable.json()["available"] is False
    records = test_client.get(f"/api/v1/data-resources/{resource_id}/records", headers=discover)
    assert records.status_code == 409
    assert records.json()["error"]["code"] == "source_inactive"
