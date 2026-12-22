"""Dataset administration tests. They do not open an external database."""

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from access_support import grant_roles
from ide.main import create_app
from ide.modules.auth.jwks import JwksClient
from ide.modules.data_resources.models import DataResource
from ide.modules.data_sources.models import DataSource
from ide.modules.datasets.models import Dataset
from ide.modules.datasets.router import get_dataset_service
from ide.modules.datasets.service import DatasetService
from test_auth import JWK_A, JwksEndpoint, _claims, _settings, _token

DATASET_ROLE = "ide-datasets-manager"
OTHER_ROLE = "ide-data-sources-manager"


class MemoryRepository:
    def __init__(self) -> None:
        self.datasets: dict[int, Dataset] = {}
        self.resources: dict[int, DataResource] = {}
        self.links: set[int] = set()
        self.publications: set[int] = set()
        self._next = 1

    def list_datasets(
        self,
        *,
        status: str | None,
        query: str | None,
        limit: int,
        offset: int,
    ) -> tuple[list[Dataset], int]:
        rows = [self.datasets[key] for key in sorted(self.datasets)]
        if status is not None:
            rows = [row for row in rows if row.status == status]
        if query:
            needle = query.casefold()
            rows = [
                row
                for row in rows
                if needle in row.code.casefold() or needle in row.name.casefold()
            ]
        return rows[offset : offset + limit], len(rows)

    def get(self, dataset_id: int) -> Dataset | None:
        return self.datasets.get(dataset_id)

    def find_code(self, code: str) -> Dataset | None:
        return next((row for row in self.datasets.values() if row.code == code), None)

    def find_resource_dataset(self, resource_id: int) -> Dataset | None:
        return next(
            (row for row in self.datasets.values() if row.resource_id == resource_id),
            None,
        )

    def get_resource(self, resource_id: int) -> DataResource | None:
        return self.resources.get(resource_id)

    def list_resources(self, *, limit: int, offset: int) -> tuple[list[DataResource], int]:
        rows = [self.resources[key] for key in sorted(self.resources)]
        return rows[offset : offset + limit], len(rows)

    def has_publication(self, dataset_id: int) -> bool:
        return dataset_id in self.publications

    def has_external_links(self, dataset_id: int) -> bool:
        return dataset_id in self.links

    def add(self, dataset: Dataset) -> Dataset:
        now = datetime.now(UTC)
        dataset.id = self._next
        self._next += 1
        dataset.created_at = now
        dataset.updated_at = now
        dataset.resource = self.resources[dataset.resource_id]
        dataset.resource.dataset = dataset
        self.datasets[dataset.id] = dataset
        return dataset

    def save(self, dataset: Dataset) -> Dataset:
        dataset.updated_at = datetime.now(UTC)
        dataset.resource = self.resources[dataset.resource_id]
        for resource in self.resources.values():
            if resource.dataset is dataset and resource.id != dataset.resource_id:
                resource.dataset = None
        dataset.resource.dataset = dataset
        self.datasets[dataset.id] = dataset
        return dataset


def _source(*, active: bool = True) -> DataSource:
    now = datetime.now(UTC)
    source = DataSource(
        name="cadastre",
        host="203.0.113.10",
        port=5432,
        database_name="geo",
        username="reader",
        credential_reference="local:" + "ab" * 16,
        is_active=active,
    )
    source.id = 1
    source.created_at = now
    source.updated_at = now
    return source


def _resource(resource_id: int, name: str, *, active: bool = False) -> DataResource:
    now = datetime.now(UTC)
    resource = DataResource(
        source_id=1,
        schema_name="gis",
        object_name=name,
        object_type="TABLE",
        is_active=active,
        validation_status="VALID",
    )
    resource.id = resource_id
    resource.created_at = now
    resource.updated_at = now
    resource.source = _source(active=False)
    resource.dataset = None
    return resource


@pytest.fixture
def api() -> Iterator[tuple[TestClient, MemoryRepository]]:
    settings = _settings(
        auth_permission_roles={
            "datasets:manage": [DATASET_ROLE],
            "data_sources:manage": [OTHER_ROLE],
        }
    )
    application = create_app(settings)
    repository = MemoryRepository()
    repository.resources[4] = _resource(4, "parcels")
    repository.resources[5] = _resource(5, "roads", active=True)
    grant_roles(application, settings.auth_permission_roles)
    application.state.jwks_client = JwksClient(
        "https://idp.example/realms/ide/protocol/openid-connect/certs",
        timeout_seconds=1,
        cache_seconds=300,
        transport=JwksEndpoint([JWK_A]).transport(),
    )
    application.dependency_overrides[get_dataset_service] = lambda: DatasetService(
        repository  # type: ignore[arg-type]
    )
    with TestClient(application) as client:
        yield client, repository


def _auth(*roles: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(_claims(realm_access={'roles': list(roles)}))}"}


def _create(client: TestClient, **overrides: object) -> object:
    body = {
        "resource_id": 4,
        "code": "parcels",
        "name": "Parcelas",
        "description": "Predios",
    }
    body.update(overrides)
    return client.post("/api/v1/datasets", json=body, headers=_auth(DATASET_ROLE))


def test_create_list_detail_and_linked_resource(api: tuple[TestClient, MemoryRepository]) -> None:
    client, repository = api
    created = _create(client)
    assert created.status_code == 201
    body = created.json()
    assert body["status"] == "INACTIVE"
    assert body["visibility"] == "PRIVATE"
    assert body["resource"]["object_name"] == "parcels"
    assert body["resource"]["is_active"] is False
    assert body["resource"]["source_is_active"] is False
    assert "host" not in body["resource"]
    assert repository.resources[4].object_name == "parcels"

    listed = client.get("/api/v1/datasets", headers=_auth(DATASET_ROLE))
    assert listed.status_code == 200
    assert listed.json()["total"] == 1

    detail = client.get("/api/v1/datasets/1", headers=_auth(DATASET_ROLE))
    assert detail.status_code == 200
    assert detail.json()["code"] == "parcels"

    linked = client.get("/api/v1/datasets/1/resources", headers=_auth(DATASET_ROLE))
    assert linked.status_code == 200
    assert linked.json()["items"][0]["id"] == 4


def test_update_associate_and_change_status(api: tuple[TestClient, MemoryRepository]) -> None:
    client, _repository = api
    assert _create(client).status_code == 201
    updated = client.patch(
        "/api/v1/datasets/1",
        json={"name": "Parcelas urbanas", "resource_id": 5, "description": None},
        headers=_auth(DATASET_ROLE),
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "Parcelas urbanas"
    assert updated.json()["resource_id"] == 5
    assert updated.json()["description"] is None
    assert updated.json()["status"] == "INACTIVE"

    activated = client.patch(
        "/api/v1/datasets/1/status",
        json={"status": "ACTIVE"},
        headers=_auth(DATASET_ROLE),
    )
    assert activated.status_code == 200
    assert activated.json()["status"] == "ACTIVE"
    assert activated.json()["visibility"] == "PRIVATE"


def test_status_change_is_blocked_while_a_publication_exists(
    api: tuple[TestClient, MemoryRepository],
) -> None:
    client, repository = api
    assert _create(client).status_code == 201
    client.patch(
        "/api/v1/datasets/1/status",
        json={"status": "ACTIVE"},
        headers=_auth(DATASET_ROLE),
    )
    client.patch(
        "/api/v1/datasets/1/status",
        json={"visibility": "PUBLIC"},
        headers=_auth(DATASET_ROLE),
    )
    repository.publications.add(1)
    hidden = client.patch(
        "/api/v1/datasets/1/status",
        json={"visibility": "PRIVATE"},
        headers=_auth(DATASET_ROLE),
    )
    assert hidden.status_code == 409
    assert hidden.json()["error"]["code"] == "publication_exposed"
    inactive = client.patch(
        "/api/v1/datasets/1/status",
        json={"status": "INACTIVE"},
        headers=_auth(DATASET_ROLE),
    )
    assert inactive.status_code == 409
    assert repository.datasets[1].visibility == "PUBLIC"
    assert repository.datasets[1].status == "ACTIVE"


def test_missing_resource_duplicate_and_validation(
    api: tuple[TestClient, MemoryRepository],
) -> None:
    client, _repository = api
    missing = _create(client, resource_id=99)
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "resource_not_found"

    assert _create(client).status_code == 201
    duplicate_code = _create(client, resource_id=5)
    assert duplicate_code.status_code == 409
    assert duplicate_code.json()["error"]["code"] == "dataset_code_conflict"

    duplicate_resource = _create(client, code="roads")
    assert duplicate_resource.status_code == 409
    assert duplicate_resource.json()["error"]["code"] == "dataset_resource_conflict"

    invalid = _create(client, code="Parcelas", resource_id=5)
    assert invalid.status_code == 422

    absent = client.get("/api/v1/datasets/8", headers=_auth(DATASET_ROLE))
    assert absent.status_code == 404
    assert absent.json()["error"]["code"] == "not_found"


def test_resource_change_is_locked_when_a_link_exists(
    api: tuple[TestClient, MemoryRepository],
) -> None:
    client, repository = api
    assert _create(client).status_code == 201
    repository.links.add(1)
    locked = client.patch(
        "/api/v1/datasets/1",
        json={"resource_id": 5},
        headers=_auth(DATASET_ROLE),
    )
    assert locked.status_code == 409
    assert locked.json()["error"]["code"] == "dataset_link_locked"


def test_permissions_and_resource_choices(api: tuple[TestClient, MemoryRepository]) -> None:
    client, _repository = api
    assert client.get("/api/v1/datasets").status_code == 401
    forbidden = client.get("/api/v1/datasets", headers=_auth(OTHER_ROLE))
    assert forbidden.status_code == 403

    choices = client.get("/api/v1/datasets/resources", headers=_auth(DATASET_ROLE))
    assert choices.status_code == 200
    assert choices.json()["total"] == 2
    assert choices.json()["items"][0]["dataset_id"] is None

    filtered = client.get(
        "/api/v1/datasets",
        params={"status": "ACTIVE", "q": "nope"},
        headers=_auth(DATASET_ROLE),
    )
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 0
