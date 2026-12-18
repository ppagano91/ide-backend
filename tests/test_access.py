"""User, profile, and permission tests. They do not open the development catalog."""

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from access_support import grant
from ide.main import create_app
from ide.modules.access.bootstrap import BootstrapRefused, bootstrap_administrator
from ide.modules.access.models import AccessProfile, AppUser, PermissionRow
from ide.modules.access.router import get_access_service
from ide.modules.access.service import AccessService
from ide.modules.auth.identity import Permission
from ide.modules.auth.jwks import JwksClient
from test_auth import ISSUER, JWK_A, SUBJECT, JwksEndpoint, _claims, _settings, _token


class MemoryAccessRepository:
    def __init__(self) -> None:
        now = datetime.now(UTC)
        self.users: dict[int, AppUser] = {}
        self.profiles: dict[int, AccessProfile] = {}
        self.permissions = {
            permission.value: PermissionRow(id=index, code=permission.value, name=permission.value)
            for index, permission in enumerate(Permission, start=1)
        }
        self.user_profiles: set[tuple[int, int]] = set()
        self.profile_permissions: set[tuple[int, int]] = set()
        self._next_user = 1
        self._next_profile = 1
        self.now = now

    def provision(
        self,
        *,
        issuer: str,
        subject: str,
        display_name: str | None,
        email: str | None,
    ) -> AppUser:
        found = self.find_identity(issuer, subject)
        if found is None:
            found = AppUser(
                issuer=issuer,
                subject=subject,
                display_name=display_name,
                email=email,
                is_active=True,
            )
            found.id = self._next_user
            found.created_at = self.now
            found.updated_at = self.now
            found.profiles = []
            self.users[found.id] = found
            self._next_user += 1
        return found

    def find_identity(self, issuer: str, subject: str) -> AppUser | None:
        for user in self.users.values():
            if user.issuer == issuer and user.subject == subject:
                return user
        return None

    def effective_permissions(self, user_id: int) -> frozenset[Permission]:
        granted: set[Permission] = set()
        for assigned_user, profile_id in self.user_profiles:
            profile = self.profiles[profile_id]
            if assigned_user != user_id or not profile.is_active:
                continue
            for assigned_profile, permission_id in self.profile_permissions:
                if assigned_profile != profile_id:
                    continue
                code = next(
                    row.code for row in self.permissions.values() if row.id == permission_id
                )
                granted.add(Permission(code))
        return frozenset(granted)

    def list_users(self, *, query, active, limit, offset):
        rows = [self.users[key] for key in sorted(self.users)]
        if active is not None:
            rows = [row for row in rows if row.is_active is active]
        if query:
            needle = query.casefold()
            rows = [
                row
                for row in rows
                if needle in (row.display_name or "").casefold()
                or needle in (row.email or "").casefold()
                or needle in row.subject.casefold()
            ]
        return rows[offset : offset + limit], len(rows)

    def get_user(self, user_id: int) -> AppUser | None:
        user = self.users.get(user_id)
        if user is not None:
            user.profiles = [
                self.profiles[profile_id]
                for assigned_user, profile_id in self.user_profiles
                if assigned_user == user_id
            ]
        return user

    def list_profiles(self) -> list[AccessProfile]:
        return [self.get_profile(key) for key in sorted(self.profiles) if self.get_profile(key)]

    def get_profile(self, profile_id: int) -> AccessProfile | None:
        profile = self.profiles.get(profile_id)
        if profile is not None:
            profile.permissions = [
                next(row for row in self.permissions.values() if row.id == permission_id)
                for assigned_profile, permission_id in self.profile_permissions
                if assigned_profile == profile_id
            ]
        return profile

    def find_profile_code(self, code: str) -> AccessProfile | None:
        for profile in self.profiles.values():
            if profile.code == code:
                return self.get_profile(profile.id)
        return None

    def list_permissions(self) -> list[PermissionRow]:
        return [self.permissions[code] for code in sorted(self.permissions)]

    def get_permission(self, code: str) -> PermissionRow | None:
        return self.permissions.get(code)

    def add_profile(self, profile: AccessProfile) -> None:
        profile.id = self._next_profile
        profile.created_at = self.now
        profile.updated_at = self.now
        profile.permissions = []
        profile.users = []
        self.profiles[profile.id] = profile
        self._next_profile += 1

    def assign_profile(self, user_id: int, profile_id: int) -> None:
        self.user_profiles.add((user_id, profile_id))

    def remove_profile(self, user_id: int, profile_id: int) -> bool:
        if (user_id, profile_id) not in self.user_profiles:
            return False
        self.user_profiles.remove((user_id, profile_id))
        return True

    def assign_permission(self, profile_id: int, permission_id: int) -> None:
        self.profile_permissions.add((profile_id, permission_id))

    def remove_permission(self, profile_id: int, permission_id: int) -> bool:
        if (profile_id, permission_id) not in self.profile_permissions:
            return False
        self.profile_permissions.remove((profile_id, permission_id))
        return True

    def active_admin_ids(self) -> set[int]:
        needed = {Permission.USERS_MANAGE, Permission.PROFILES_MANAGE}
        return {
            user.id
            for user in self.users.values()
            if user.is_active and needed <= self.effective_permissions(user.id)
        }

    def commit(self) -> None:
        return None

    def add(self, _row: object) -> None:
        return None

    def flush(self) -> None:
        return None

    @property
    def _session(self):
        return self


@pytest.fixture
def api() -> Iterator[tuple[TestClient, MemoryAccessRepository]]:
    settings = _settings()
    application = create_app(settings)
    repository = MemoryAccessRepository()
    grant(application, *Permission)
    application.state.jwks_client = JwksClient(
        "https://idp.example/realms/ide/protocol/openid-connect/certs",
        timeout_seconds=1,
        cache_seconds=300,
        transport=JwksEndpoint([JWK_A]).transport(),
    )
    application.dependency_overrides[get_access_service] = lambda: AccessService(repository)  # type: ignore[arg-type]
    with TestClient(application) as client:
        yield client, repository


def _auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {_token(_claims())}"}


def test_public_health_does_not_require_a_user(api) -> None:
    client, repository = api
    assert client.get("/health").status_code == 200
    assert repository.users == {}


def test_users_require_authentication_and_permission(api) -> None:
    client, _repository = api
    assert client.get("/api/v1/users").status_code == 401
    grant(client.app, Permission.DATASETS_MANAGE)
    denied = client.get("/api/v1/users", headers=_auth())
    assert denied.status_code == 403
    grant(client.app, Permission.USERS_MANAGE, Permission.PROFILES_MANAGE, active=False)
    disabled = client.get("/api/v1/users", headers=_auth())
    assert disabled.status_code == 403
    assert disabled.json()["error"]["code"] == "user_disabled"


def test_profile_assignment_changes_effective_permissions(api) -> None:
    client, repository = api
    user = repository.provision(
        issuer=ISSUER,
        subject="new-user",
        display_name="Nueva",
        email="nueva@example.com",
    )
    assert repository.effective_permissions(user.id) == frozenset()
    created = client.post(
        "/api/v1/profiles",
        json={"code": "lectores", "name": "Lectores"},
        headers=_auth(),
    )
    assert created.status_code == 201
    profile_id = created.json()["id"]
    assigned = client.put(
        f"/api/v1/profiles/{profile_id}/permissions/data_resources:discover",
        headers=_auth(),
    )
    assert assigned.status_code == 200
    linked = client.put(f"/api/v1/users/{user.id}/profiles/{profile_id}", headers=_auth())
    assert linked.status_code == 200
    assert linked.json()["permissions"] == ["data_resources:discover"]
    removed = client.delete(
        f"/api/v1/profiles/{profile_id}/permissions/data_resources:discover",
        headers=_auth(),
    )
    assert removed.status_code == 200
    detail = client.get(f"/api/v1/users/{user.id}", headers=_auth())
    assert detail.json()["permissions"] == []


def test_last_administrator_cannot_be_disabled(api) -> None:
    client, repository = api
    admin = repository.provision(issuer=ISSUER, subject=SUBJECT, display_name="Admin", email=None)
    profile = AccessProfile(
        code="administrator",
        name="Administrador",
        description=None,
        is_active=True,
    )
    repository.add_profile(profile)
    repository.assign_permission(profile.id, repository.permissions["users:manage"].id)
    repository.assign_permission(profile.id, repository.permissions["profiles:manage"].id)
    repository.assign_profile(admin.id, profile.id)
    refused = client.patch(
        f"/api/v1/users/{admin.id}/status",
        json={"is_active": False},
        headers=_auth(),
    )
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "last_admin"
    assert repository.users[admin.id].is_active is True


def test_bootstrap_is_idempotent_and_refuses_a_second_administrator() -> None:
    repository = MemoryAccessRepository()
    first = bootstrap_administrator(repository, issuer=ISSUER, subject=SUBJECT)  # type: ignore[arg-type]
    again = bootstrap_administrator(repository, issuer=ISSUER, subject=SUBJECT)  # type: ignore[arg-type]
    assert first == "created"
    assert again == "unchanged"
    user = repository.find_identity(ISSUER, SUBJECT)
    assert user is not None
    assert Permission.USERS_MANAGE in repository.effective_permissions(user.id)
    with pytest.raises(BootstrapRefused):
        bootstrap_administrator(repository, issuer=ISSUER, subject="other-subject")  # type: ignore[arg-type]


def test_revoked_permission_is_denied_on_the_next_request(api) -> None:
    client, _repository = api
    directory = grant(client.app, Permission.USERS_MANAGE)
    allowed = client.get("/api/v1/users", headers=_auth())
    assert allowed.status_code == 200
    directory.use(set())
    denied = client.get("/api/v1/users", headers=_auth())
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "forbidden"
    me = client.get("/api/v1/auth/me", headers=_auth())
    assert me.status_code == 200
    assert me.json()["permissions"] == []


def test_token_roles_do_not_grant_catalog_permissions(api) -> None:
    client, _repository = api
    grant(client.app)
    denied = client.get("/api/v1/users", headers=_auth())
    assert denied.status_code == 403
    me = client.get("/api/v1/auth/me", headers=_auth())
    assert me.json()["permissions"] == []
    assert me.json()["is_active"] is True


def test_new_identity_is_provisioned_without_permissions() -> None:
    repository = MemoryAccessRepository()
    user = repository.provision(
        issuer=ISSUER,
        subject="fresh",
        display_name="Fresh",
        email=None,
    )
    again = repository.provision(
        issuer=ISSUER,
        subject="fresh",
        display_name="Fresh",
        email=None,
    )
    assert again.id == user.id
    assert repository.effective_permissions(user.id) == frozenset()
    assert len(repository.users) == 1
