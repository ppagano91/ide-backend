"""Data source administration tests. They do not open an external database."""

from collections.abc import Iterator
from datetime import UTC, datetime

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.exc import IntegrityError

from access_support import grant_roles
from ide.main import create_app
from ide.modules.auth.jwks import JwksClient
from ide.modules.data_sources.connectivity import (
    ConnectivityFailed,
    ConnectivityReport,
    PostgresConnectivity,
)
from ide.modules.data_sources.destinations import DestinationNotAllowed, DestinationPolicy
from ide.modules.data_sources.models import DataSource, DataSourceSchema
from ide.modules.data_sources.privileges import PrivilegeRejected, search_path_includes_catalog
from ide.modules.data_sources.router import get_data_source_service
from ide.modules.data_sources.schemas import DataSourceCreate
from ide.modules.data_sources.secrets import (
    CredentialUnavailable,
    LocalEncryptedStore,
    build_secret_store,
)
from ide.modules.data_sources.service import DataSourceRejected, DataSourceService, InternalCatalog
from test_auth import JWK_A, _claims, _settings, _token

ALLOWED = "203.0.113.10:5432,203.0.113.11:5432,127.0.0.1:5432"
SECRET = "super-secret-value"


class MemoryRepository:
    def __init__(self) -> None:
        self.rows: dict[int, DataSource] = {}
        self.schemas: dict[tuple[int, str], DataSourceSchema] = {}
        self.resource_counts: dict[int, int] = {}
        self._next = 1
        self._schema_next = 1
        self.published_sources: set[int] = set()

    def has_publication_for_source(self, source_id: int) -> bool:
        return source_id in self.published_sources

    def list_sources(self, *, limit: int, offset: int) -> tuple[list[DataSource], int]:
        ordered = [self.rows[key] for key in sorted(self.rows)]
        return ordered[offset : offset + limit], len(ordered)

    def get(self, source_id: int) -> DataSource | None:
        return self.rows.get(source_id)

    def add(self, source: DataSource) -> DataSource:
        if any(row.name == source.name for row in self.rows.values()):
            raise IntegrityError("insert", {}, Exception("duplicate"))
        now = datetime.now(UTC)
        source.id = self._next
        source.created_at = now
        source.updated_at = now
        self.rows[source.id] = source
        self._next += 1
        return source

    def save(self, source: DataSource) -> DataSource:
        if any(row.id != source.id and row.name == source.name for row in self.rows.values()):
            raise IntegrityError("update", {}, Exception("duplicate"))
        source.updated_at = datetime.now(UTC)
        self.rows[source.id] = source
        return source

    def delete(self, source: DataSource) -> None:
        self.rows.pop(source.id, None)

    def count_resources(self, source_id: int) -> int:
        return self.resource_counts.get(source_id, 0)

    def list_schemas(self, source_id: int) -> list[DataSourceSchema]:
        return [
            row
            for (owner, _name), row in sorted(self.schemas.items(), key=lambda item: item[0][1])
            if owner == source_id
        ]

    def upsert_schema(
        self,
        source_id: int,
        schema_name: str,
        *,
        is_enabled: bool,
    ) -> DataSourceSchema:
        key = (source_id, schema_name)
        row = self.schemas.get(key)
        now = datetime.now(UTC)
        if row is None:
            row = DataSourceSchema(
                source_id=source_id,
                schema_name=schema_name,
                is_enabled=is_enabled,
            )
            row.id = self._schema_next
            row.created_at = now
            self._schema_next += 1
            self.schemas[key] = row
        else:
            row.is_enabled = is_enabled
        row.updated_at = now
        return row

    def delete_schema(self, source_id: int, schema_name: str) -> bool:
        return self.schemas.pop((source_id, schema_name), None) is not None


class FakeProbe:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self.fail = False
        self.privilege_rejected = False
        self.fail_hosts: set[str] = set()

    def check(self, **kwargs: object) -> ConnectivityReport:
        self.calls.append(kwargs)
        if self.privilege_rejected:
            raise PrivilegeRejected
        if self.fail or kwargs.get("host") in self.fail_hosts:
            raise ConnectivityFailed
        return ConnectivityReport(server_version="16.4", postgis_available=True)


class JwksEndpoint:
    def transport(self) -> httpx.MockTransport:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"keys": [JWK_A]})

        return httpx.MockTransport(handler)


def _body(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": "cadastre",
        "host": "203.0.113.10",
        "port": 5432,
        "database_name": "geo",
        "username": "reader",
        "password": SECRET,
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def api(tmp_path) -> Iterator[tuple[TestClient, MemoryRepository, FakeProbe]]:
    settings = _settings(data_source_allowed_targets=ALLOWED)
    application = create_app(settings)
    repository = MemoryRepository()
    probe = FakeProbe()
    store = LocalEncryptedStore(tmp_path, bytes(range(32)))
    repository.secrets = store  # type: ignore[attr-defined]
    repository.secret_dir = tmp_path  # type: ignore[attr-defined]
    grant_roles(application, settings.auth_permission_roles)
    application.state.jwks_client = JwksClient(
        "https://idp.example/realms/ide/protocol/openid-connect/certs",
        timeout_seconds=1,
        cache_seconds=300,
        transport=JwksEndpoint().transport(),
    )
    service = DataSourceService(
        repository,  # type: ignore[arg-type]
        DestinationPolicy.from_entries(settings.data_source_allowed_targets),
        store,  # type: ignore[arg-type]
        probe,  # type: ignore[arg-type]
        InternalCatalog.from_url(settings.database_url.get_secret_value()),
    )
    application.dependency_overrides[get_data_source_service] = lambda: service
    with TestClient(application) as test_client:
        yield test_client, repository, probe


def _auth(roles: list[str] | None = None) -> dict[str, str]:
    claims = _claims() if roles is None else _claims(realm_access={"roles": roles})
    return {"Authorization": f"Bearer {_token(claims)}"}


def test_registration_requires_authentication(api) -> None:
    test_client, _repository, probe = api
    response = test_client.post("/api/v1/data-sources", json=_body())
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"
    assert probe.calls == []


def test_authenticated_user_without_permission_is_forbidden(api) -> None:
    test_client, _repository, _probe = api
    response = test_client.post(
        "/api/v1/data-sources",
        json=_body(),
        headers=_auth([]),
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "forbidden"


def test_register_lists_gets_updates_and_deletes(api) -> None:
    test_client, _repository, probe = api
    headers = _auth()
    created = test_client.post("/api/v1/data-sources", json=_body(), headers=headers)
    assert created.status_code == 201
    body = created.json()
    assert body["is_active"] is False
    assert body["host"] == "203.0.113.10"
    assert body["credential_reference"].startswith("local:")
    assert "password" not in body
    assert SECRET not in created.text
    assert probe.calls == []
    source_id = body["id"]

    second = test_client.post(
        "/api/v1/data-sources",
        json=_body(name="blocks", host="203.0.113.11"),
        headers=headers,
    )
    assert second.status_code == 201
    page = test_client.get("/api/v1/data-sources?limit=1&offset=1", headers=headers)
    assert page.status_code == 200
    assert page.json()["total"] == 2
    assert [item["name"] for item in page.json()["items"]] == ["blocks"]

    detail = test_client.get(f"/api/v1/data-sources/{source_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["name"] == "cadastre"

    renamed = test_client.patch(
        f"/api/v1/data-sources/{source_id}",
        json={"name": "cadastre-core"},
        headers=headers,
    )
    assert renamed.status_code == 200
    assert renamed.json()["name"] == "cadastre-core"
    assert renamed.json()["is_active"] is False

    missing = test_client.get("/api/v1/data-sources/99", headers=headers)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"

    deleted = test_client.delete(f"/api/v1/data-sources/{source_id}", headers=headers)
    assert deleted.status_code == 204
    assert deleted.content == b""
    assert test_client.get(f"/api/v1/data-sources/{source_id}", headers=headers).status_code == 404


def test_duplicate_name_is_rejected(api) -> None:
    test_client, _repository, _probe = api
    headers = _auth()
    assert (
        test_client.post("/api/v1/data-sources", json=_body(), headers=headers).status_code == 201
    )
    duplicate = test_client.post(
        "/api/v1/data-sources",
        json=_body(host="203.0.113.11"),
        headers=headers,
    )
    assert duplicate.status_code == 409
    assert duplicate.json()["error"]["code"] == "name_conflict"


def test_rejects_unauthorized_and_internal_destinations(api) -> None:
    test_client, _repository, probe = api
    headers = _auth()
    hostname = test_client.post(
        "/api/v1/data-sources",
        json=_body(host="db.internal.example"),
        headers=headers,
    )
    metadata = test_client.post(
        "/api/v1/data-sources",
        json=_body(host="169.254.169.254"),
        headers=headers,
    )
    internal = test_client.post(
        "/api/v1/data-sources",
        json=_body(name="same-database", host="127.0.0.1", database_name="ide_test"),
        headers=headers,
    )
    other_database = test_client.post(
        "/api/v1/data-sources",
        json=_body(name="local-other", host="127.0.0.1", database_name="geo"),
        headers=headers,
    )
    probe.privilege_rejected = True
    blocked = test_client.post(
        "/api/v1/data-sources",
        json=_body(name="same-database-blocked", host="127.0.0.1", database_name="ide_test"),
        headers=headers,
    )
    assert hostname.status_code == 422
    assert hostname.json()["error"]["code"] == "destination_not_allowed"
    assert metadata.json()["error"]["code"] == "destination_not_allowed"
    assert internal.status_code == 201
    assert internal.json()["is_active"] is False
    assert internal.json()["database_name"] == "ide_test"
    assert other_database.status_code == 201
    assert blocked.status_code == 422
    assert blocked.json()["error"]["code"] == "catalog_role_forbidden"
    assert [call["database_name"] for call in probe.calls] == ["ide_test", "ide_test"]


def test_password_is_stored_and_absent_from_the_response(api, caplog) -> None:
    test_client, repository, probe = api
    with caplog.at_level("DEBUG"):
        response = test_client.post(
            "/api/v1/data-sources",
            json=_body(),
            headers=_auth(),
        )
    assert response.status_code == 201
    body = response.json()
    assert body["is_active"] is False
    assert body["credential_reference"].startswith("local:")
    assert "password" not in body
    assert SECRET not in response.text
    assert SECRET not in caplog.text
    assert repository.secrets.resolve(body["credential_reference"]) == SECRET
    assert probe.calls == []
    restarted = LocalEncryptedStore(repository.secret_dir, bytes(range(32)))
    assert restarted.resolve(body["credential_reference"]) == SECRET


def test_verify_and_activation_are_explicit(api) -> None:
    test_client, _repository, probe = api
    headers = _auth()
    source_id = test_client.post("/api/v1/data-sources", json=_body(), headers=headers).json()["id"]
    verified = test_client.post(f"/api/v1/data-sources/{source_id}/verify", headers=headers)
    assert verified.status_code == 200
    assert verified.json()["reachable"] is True
    assert verified.json()["postgis_available"] is True
    assert SECRET not in verified.text
    assert (
        test_client.get(f"/api/v1/data-sources/{source_id}", headers=headers).json()["is_active"]
        is False
    )

    enabled = test_client.patch(
        f"/api/v1/data-sources/{source_id}/status",
        json={"is_active": True},
        headers=headers,
    )
    assert enabled.status_code == 200
    assert enabled.json()["is_active"] is True
    assert len(probe.calls) == 2
    assert probe.calls[0]["host"] == "203.0.113.10"
    assert probe.calls[0]["password"] == SECRET

    probe.fail = True
    failed = test_client.post(f"/api/v1/data-sources/{source_id}/verify", headers=headers)
    assert failed.status_code == 422
    assert failed.json()["error"]["code"] == "connectivity_failed"
    assert (
        test_client.get(f"/api/v1/data-sources/{source_id}", headers=headers).json()["is_active"]
        is True
    )

    probe.fail = False
    probe.privilege_rejected = True
    revoked = test_client.post(f"/api/v1/data-sources/{source_id}/verify", headers=headers)
    assert revoked.status_code == 422
    assert revoked.json()["error"]["code"] == "catalog_role_forbidden"
    assert (
        test_client.get(f"/api/v1/data-sources/{source_id}", headers=headers).json()["is_active"]
        is False
    )
    probe.privilege_rejected = False

    moved = test_client.patch(
        f"/api/v1/data-sources/{source_id}",
        json={"host": "203.0.113.11"},
        headers=headers,
    )
    assert moved.status_code == 200
    assert moved.json()["is_active"] is False
    assert moved.json()["host"] == "203.0.113.11"

    calls_before_disable = len(probe.calls)
    disabled = test_client.patch(
        f"/api/v1/data-sources/{source_id}/status",
        json={"is_active": False},
        headers=headers,
    )
    assert disabled.status_code == 200
    assert disabled.json()["is_active"] is False
    assert len(probe.calls) == calls_before_disable


def test_deactivation_is_blocked_while_a_publication_exists(api) -> None:
    test_client, repository, _probe = api
    headers = _auth()
    source_id = test_client.post("/api/v1/data-sources", json=_body(), headers=headers).json()["id"]
    enabled = test_client.patch(
        f"/api/v1/data-sources/{source_id}/status",
        json={"is_active": True},
        headers=headers,
    )
    assert enabled.status_code == 200
    repository.published_sources.add(source_id)
    blocked = test_client.patch(
        f"/api/v1/data-sources/{source_id}/status",
        json={"is_active": False},
        headers=headers,
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "publication_exposed"
    assert repository.rows[source_id].is_active is True


def test_enable_without_a_resolvable_credential_is_rejected(api) -> None:
    test_client, repository, probe = api
    headers = _auth()
    created = test_client.post("/api/v1/data-sources", json=_body(), headers=headers)
    assert created.status_code == 201
    source_id = created.json()["id"]
    repository.rows[source_id].credential_reference = "env:POSTGIS_PASSWORD"
    response = test_client.patch(
        f"/api/v1/data-sources/{source_id}/status",
        json={"is_active": True},
        headers=headers,
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "credential_unavailable"
    assert probe.calls == []


def test_source_with_resources_cannot_be_deleted(api) -> None:
    test_client, repository, _probe = api
    headers = _auth()
    source_id = test_client.post("/api/v1/data-sources", json=_body(), headers=headers).json()["id"]
    repository.resource_counts[source_id] = 1
    response = test_client.delete(f"/api/v1/data-sources/{source_id}", headers=headers)
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "source_in_use"
    assert test_client.get(f"/api/v1/data-sources/{source_id}", headers=headers).status_code == 200


def test_environment_reference_is_rejected(api) -> None:
    test_client, repository, probe = api
    response = test_client.post(
        "/api/v1/data-sources",
        json=_body(credential_reference="env:POSTGIS_PASSWORD"),
        headers=_auth(),
    )
    assert response.status_code == 422
    assert SECRET not in response.text
    assert "env:POSTGIS_PASSWORD" not in response.text
    assert repository.rows == {}
    assert probe.calls == []


def test_one_failed_check_leaves_the_other_source_unchanged(api) -> None:
    test_client, _repository, probe = api
    headers = _auth()
    first = test_client.post("/api/v1/data-sources", json=_body(), headers=headers).json()["id"]
    second = test_client.post(
        "/api/v1/data-sources",
        json=_body(name="blocks", host="203.0.113.11"),
        headers=headers,
    ).json()["id"]
    probe.fail_hosts.add("203.0.113.10")
    failed = test_client.post(f"/api/v1/data-sources/{first}/verify", headers=headers)
    reached = test_client.post(f"/api/v1/data-sources/{second}/verify", headers=headers)
    assert failed.status_code == 422
    assert failed.json()["error"]["code"] == "connectivity_failed"
    assert reached.status_code == 200
    page = test_client.get("/api/v1/data-sources", headers=headers)
    assert page.json()["total"] == 2
    assert {item["is_active"] for item in page.json()["items"]} == {False}


def test_failed_enable_does_not_activate_the_source(api) -> None:
    test_client, _repository, probe = api
    headers = _auth()
    probe.fail = True
    source_id = test_client.post("/api/v1/data-sources", json=_body(), headers=headers).json()["id"]
    response = test_client.patch(
        f"/api/v1/data-sources/{source_id}/status",
        json={"is_active": True},
        headers=headers,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "connectivity_failed"
    assert (
        test_client.get(f"/api/v1/data-sources/{source_id}", headers=headers).json()["is_active"]
        is False
    )


def test_catalog_identity_keeps_the_role_and_not_the_password() -> None:
    catalog = InternalCatalog.from_url(
        "postgresql+psycopg://catalog_owner:super-secret-value@127.0.0.1:5432/ide"
    )
    assert catalog.role_name == "catalog_owner"
    assert catalog.database_name == "ide"
    assert "super-secret-value" not in repr(catalog)


def test_search_path_detection_recognizes_the_catalog_schema() -> None:
    assert search_path_includes_catalog('"$user", ide_catalog')
    assert search_path_includes_catalog('"ide_catalog", public')
    assert not search_path_includes_catalog('"$user", public')


def test_policy_accepts_only_canonical_listed_addresses() -> None:
    policy = DestinationPolicy.from_entries(("203.0.113.10:5432", "[2001:db8::10]:5432"))
    assert policy.authorize("203.0.113.10", 5432) == "203.0.113.10"
    assert policy.authorize("2001:0db8:0000::10", 5432) == "2001:db8::10"
    with pytest.raises(DestinationNotAllowed):
        policy.authorize("db.example", 5432)
    with pytest.raises(DestinationNotAllowed):
        policy.authorize("203.0.113.10", 5433)
    with pytest.raises(DestinationNotAllowed):
        policy.authorize("::ffff:203.0.113.99", 5432)
    with pytest.raises(DestinationNotAllowed):
        DestinationPolicy.from_entries(()).authorize("203.0.113.10", 5432)


def test_connectivity_probe_is_read_only_and_does_not_log_the_password(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Connection:
        def __init__(self) -> None:
            self.queries: list[str] = []
            self.closed = False

        def execute(self, query: str, _parameters: object = None) -> "Connection":
            self.queries.append(query)
            self._current = query
            return self

        def fetchone(self) -> tuple[object, ...]:
            if "server_version" in self._current:
                return ("16.4",)
            if "rolsuper" in self._current or "ide_catalog" in self._current:
                return (False,)
            return (True,)

        def close(self) -> None:
            self.closed = True

    connection = Connection()
    seen: dict[str, object] = {}

    def connect(**kwargs: object) -> Connection:
        seen.update(kwargs)
        return connection

    monkeypatch.setattr("ide.modules.data_sources.connectivity.psycopg.connect", connect)
    report = PostgresConnectivity(timeout_seconds=2, sslmode="require").check(
        host="203.0.113.10",
        port=5432,
        database_name="geo",
        username="reader",
        password=SECRET,
    )
    assert report.server_version == "16.4"
    assert report.postgis_available is True
    assert connection.closed is True
    assert seen["hostaddr"] == "203.0.113.10"
    assert seen["sslmode"] == "require"
    assert "default_transaction_read_only=on" in str(seen["options"])
    assert all(query.lstrip().startswith("SELECT") for query in connection.queries)
    assert SECRET not in caplog.text

    def fail(**_kwargs: object) -> None:
        raise psycopg.OperationalError("SENTINEL-DB-FAILURE")

    monkeypatch.setattr("ide.modules.data_sources.connectivity.psycopg.connect", fail)
    with caplog.at_level("WARNING"), pytest.raises(ConnectivityFailed):
        PostgresConnectivity(timeout_seconds=2, sslmode="require").check(
            host="203.0.113.10",
            port=5432,
            database_name="geo",
            username="reader",
            password=SECRET,
        )
    assert "SENTINEL-DB-FAILURE" not in caplog.text
    assert SECRET not in caplog.text
    assert "OperationalError" in caplog.text


def test_replacing_a_credential_disables_the_source_and_removes_the_old_secret(api) -> None:
    test_client, repository, _probe = api
    headers = _auth()
    created = test_client.post(
        "/api/v1/data-sources",
        json=_body(),
        headers=headers,
    ).json()
    source_id = created["id"]
    repository.rows[source_id].is_active = True
    previous = created["credential_reference"]
    replacement = "replacement-secret"
    response = test_client.post(
        f"/api/v1/data-sources/{source_id}/credential",
        json={"password": replacement},
        headers=headers,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["is_active"] is False
    assert body["credential_reference"] != previous
    assert replacement not in response.text
    assert repository.secrets.resolve(body["credential_reference"]) == replacement
    with pytest.raises(CredentialUnavailable):
        repository.secrets.resolve(previous)


def test_a_failed_registration_does_not_keep_the_secret(api) -> None:
    test_client, repository, _probe = api
    headers = _auth()
    payload = _body()
    created = test_client.post("/api/v1/data-sources", json=payload, headers=headers)
    assert created.status_code == 201
    rejected = test_client.post("/api/v1/data-sources", json=payload, headers=headers)
    assert rejected.status_code == 409
    assert SECRET not in rejected.text
    assert len(list(repository.secret_dir.glob("*.bin"))) == 1


def test_reserved_schemas_are_rejected_and_sources_stay_isolated(api) -> None:
    test_client, repository, _probe = api
    headers = _auth()
    first = test_client.post("/api/v1/data-sources", json=_body(name="one"), headers=headers).json()
    second = test_client.post(
        "/api/v1/data-sources",
        json=_body(name="two"),
        headers=headers,
    ).json()
    reserved = test_client.put(
        f"/api/v1/data-sources/{first['id']}/authorized-schemas/ide_catalog",
        json={"is_enabled": True},
        headers=headers,
    )
    assert reserved.status_code == 422
    assert reserved.json()["error"]["code"] == "schema_not_allowed"
    enabled = test_client.put(
        f"/api/v1/data-sources/{first['id']}/authorized-schemas/gis",
        json={"is_enabled": True},
        headers=headers,
    )
    assert enabled.status_code == 200
    assert enabled.json() == {"schema_name": "gis", "is_enabled": True}
    other = test_client.put(
        f"/api/v1/data-sources/{second['id']}/authorized-schemas/cultura",
        json={"is_enabled": False},
        headers=headers,
    )
    assert other.status_code == 200
    listed = test_client.get(
        f"/api/v1/data-sources/{first['id']}/authorized-schemas",
        headers=headers,
    )
    assert listed.json()["items"] == [{"schema_name": "gis", "is_enabled": True}]
    removed = test_client.delete(
        f"/api/v1/data-sources/{first['id']}/authorized-schemas/gis",
        headers=headers,
    )
    assert removed.status_code == 204
    assert repository.list_schemas(first["id"]) == []
    assert [row.schema_name for row in repository.list_schemas(second["id"])] == ["cultura"]


def test_registration_with_a_password_requires_a_configured_store() -> None:
    service = DataSourceService(
        MemoryRepository(),  # type: ignore[arg-type]
        DestinationPolicy.from_entries(("203.0.113.10:5432",)),
        build_secret_store(None, None),
        FakeProbe(),  # type: ignore[arg-type]
        InternalCatalog("127.0.0.1", 5432, "ide", "postgres"),
    )
    with pytest.raises(DataSourceRejected) as rejected:
        service.create(
            DataSourceCreate(
                name="cadastre",
                host="203.0.113.10",
                port=5432,
                database_name="geo",
                username="reader",
                password=SecretStr(SECRET),
            )
        )
    assert rejected.value.code == "master_key_unavailable"


def test_verify_reports_when_the_master_key_cannot_open_the_secret(tmp_path) -> None:
    repository = MemoryRepository()
    service = DataSourceService(
        repository,  # type: ignore[arg-type]
        DestinationPolicy.from_entries(("203.0.113.10:5432",)),
        LocalEncryptedStore(tmp_path, bytes(range(32))),
        FakeProbe(),  # type: ignore[arg-type]
        InternalCatalog("127.0.0.1", 5432, "ide", "postgres"),
    )
    created = service.create(
        DataSourceCreate(
            name="cadastre",
            host="203.0.113.10",
            port=5432,
            database_name="geo",
            username="reader",
            password=SecretStr(SECRET),
        )
    )
    probe = FakeProbe()
    wrong = DataSourceService(
        repository,  # type: ignore[arg-type]
        DestinationPolicy.from_entries(("203.0.113.10:5432",)),
        LocalEncryptedStore(tmp_path, bytes(range(1, 33))),
        probe,  # type: ignore[arg-type]
        InternalCatalog("127.0.0.1", 5432, "ide", "postgres"),
    )
    with pytest.raises(DataSourceRejected) as rejected:
        wrong.verify(created.id)
    assert rejected.value.code == "master_key_invalid"
    assert probe.calls == []


def test_json_allow_list_accepts_only_the_configured_endpoint(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("IDE_DATA_SOURCE_ALLOWED_TARGETS", '["127.0.0.1:5432"]')
    settings = _settings(
        secret_master_key="AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=",
        secret_store_dir=str(tmp_path),
    )
    assert settings.data_source_allowed_targets == ("127.0.0.1:5432",)
    application = create_app(settings)
    repository = MemoryRepository()
    probe = FakeProbe()
    store = LocalEncryptedStore(tmp_path, bytes(range(32)))
    repository.secret_dir = tmp_path  # type: ignore[attr-defined]
    grant_roles(application, settings.auth_permission_roles)
    application.state.jwks_client = JwksClient(
        "https://idp.example/realms/ide/protocol/openid-connect/certs",
        timeout_seconds=1,
        cache_seconds=300,
        transport=JwksEndpoint().transport(),
    )
    service = DataSourceService(
        repository,  # type: ignore[arg-type]
        DestinationPolicy.from_entries(settings.data_source_allowed_targets),
        store,
        probe,  # type: ignore[arg-type]
        InternalCatalog.from_url(settings.database_url.get_secret_value()),
    )
    application.dependency_overrides[get_data_source_service] = lambda: service
    headers = _auth()
    with TestClient(application) as test_client:
        wrong_port = test_client.post(
            "/api/v1/data-sources",
            json=_body(name="wrong-port", host="127.0.0.1", port=5433),
            headers=headers,
        )
        other_address = test_client.post(
            "/api/v1/data-sources",
            json=_body(name="other-address", host="203.0.113.50"),
            headers=headers,
        )
        hostname = test_client.post(
            "/api/v1/data-sources",
            json=_body(name="hostname", host="localhost"),
            headers=headers,
        )
        assert wrong_port.status_code == 422
        assert wrong_port.json()["error"]["code"] == "destination_not_allowed"
        assert other_address.json()["error"]["code"] == "destination_not_allowed"
        assert hostname.json()["error"]["code"] == "destination_not_allowed"
        assert list(tmp_path.glob("*.bin")) == []
        assert repository.rows == {}

        created = test_client.post(
            "/api/v1/data-sources",
            json=_body(name="loopback", host="127.0.0.1", database_name="geo"),
            headers=headers,
        )
        assert created.status_code == 201
        assert created.json()["host"] == "127.0.0.1"
        assert SECRET not in created.text
        assert len(list(tmp_path.glob("*.bin"))) == 1

        probe.privilege_rejected = True
        blocked = test_client.post(
            "/api/v1/data-sources",
            json=_body(name="catalog-database", host="127.0.0.1", database_name="ide_test"),
            headers=headers,
        )
        assert blocked.status_code == 422
        assert blocked.json()["error"]["code"] == "catalog_role_forbidden"
        assert len(list(tmp_path.glob("*.bin"))) == 1

    monkeypatch.setenv("IDE_DATA_SOURCE_ALLOWED_TARGETS", "[]")
    empty = _settings()
    assert empty.data_source_allowed_targets == ()
    closed = DestinationPolicy.from_entries(empty.data_source_allowed_targets)
    with pytest.raises(DestinationNotAllowed):
        closed.authorize("127.0.0.1", 5432)
