"""Access-token tests. Tokens and keys exist only inside this module."""

import base64
import json
import time
from collections.abc import Iterator
from typing import Annotated

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from access_support import grant_roles
from ide.core.config import Settings
from ide.main import create_app
from ide.modules.auth.dependencies import require_permission
from ide.modules.auth.identity import AuthenticatedUser, Permission
from ide.modules.auth.jwks import JwksClient

ISSUER = "https://idp.example/realms/ide"
AUDIENCE = "ide-api"
SUBJECT = "11111111-1111-1111-1111-111111111111"
MANAGER_ROLE = "ide-data-sources-manager"


def _material(kid: str) -> tuple[object, dict[str, object]]:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    document = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    document.update({"kid": kid, "use": "sig", "alg": "RS256"})
    return private_key, document


KEY_A, JWK_A = _material("key-a")
KEY_B, JWK_B = _material("key-b")


class JwksEndpoint:
    def __init__(self, documents: list[dict[str, object]]) -> None:
        self.documents = documents
        self.calls = 0
        self.status_code = 200

    def transport(self) -> httpx.MockTransport:
        def handler(_request: httpx.Request) -> httpx.Response:
            self.calls += 1
            if self.status_code != 200:
                return httpx.Response(self.status_code)
            return httpx.Response(200, json={"keys": self.documents})

        return httpx.MockTransport(handler)


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "environment": "test",
        "database_url": "postgresql+psycopg://127.0.0.1:5432/ide_test",
        "oidc_base_url": "https://idp.example",
        "oidc_realm": "ide",
        "oidc_audiences": AUDIENCE,
        "oidc_clock_skew_seconds": 0,
        "auth_permission_roles": {"data_sources:manage": [MANAGER_ROLE]},
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def _claims(**overrides: object) -> dict[str, object]:
    now = int(time.time())
    claims: dict[str, object] = {
        "iss": ISSUER,
        "sub": SUBJECT,
        "aud": AUDIENCE,
        "exp": now + 300,
        "iat": now,
        "typ": "Bearer",
        "email": "person@example.com",
        "preferred_username": "person",
        "realm_access": {"roles": [MANAGER_ROLE]},
    }
    claims.update(overrides)
    return claims


def _token(
    claims: dict[str, object] | None = None,
    *,
    private_key: object = KEY_A,
    kid: str = "key-a",
    algorithm: str = "RS256",
    header_type: str = "JWT",
) -> str:
    encoded = jwt.encode(
        claims if claims is not None else _claims(),
        private_key,  # type: ignore[arg-type]
        algorithm=algorithm,
        headers={"kid": kid, "typ": header_type},
    )
    assert isinstance(encoded, str)
    return encoded


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode()


@pytest.fixture
def endpoint() -> JwksEndpoint:
    return JwksEndpoint([JWK_A])


@pytest.fixture
def client(endpoint: JwksEndpoint) -> Iterator[tuple[TestClient, JwksClient, JwksEndpoint]]:
    application = create_app(_settings())
    jwks = JwksClient(
        "https://idp.example/realms/ide/protocol/openid-connect/certs",
        timeout_seconds=1,
        cache_seconds=300,
        transport=endpoint.transport(),
    )
    application.state.jwks_client = jwks
    grant_roles(application, _settings().auth_permission_roles)
    manage_data_sources = require_permission(Permission.DATA_SOURCES_MANAGE)

    @application.get("/api/v1/permission-checks/data-sources")
    def manage_check(
        user: Annotated[AuthenticatedUser, Depends(manage_data_sources)],
    ) -> dict[str, str]:
        return {"subject": user.subject}

    with TestClient(application) as test_client:
        yield test_client, jwks, endpoint
    jwks.close()


def test_health_does_not_contact_the_identity_provider(client) -> None:
    test_client, _jwks, endpoint = client
    response = test_client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert endpoint.calls == 0


def test_missing_token_is_unauthorized(client) -> None:
    test_client, _jwks, endpoint = client
    response = test_client.get("/api/v1/auth/me")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"
    assert endpoint.calls == 0


def test_unconfigured_authentication_rejects_protected_routes() -> None:
    settings = Settings(
        _env_file=None,
        environment="test",
        database_url="postgresql+psycopg://127.0.0.1:5432/ide_test",
    )
    with TestClient(create_app(settings)) as test_client:
        health = test_client.get("/health")
        identity = test_client.get("/api/v1/auth/me", headers={"Authorization": "Bearer anything"})
    assert health.status_code == 200
    assert identity.status_code == 401
    assert identity.json()["error"]["code"] == "unauthenticated"


def test_rejects_disallowed_algorithms_without_fetching_keys(client) -> None:
    test_client, _jwks, endpoint = client
    headers = [
        {"Authorization": f"Bearer {_unsigned_token('none')}"},
        {"Authorization": f"Bearer {_unsigned_token('HS256')}"},
    ]
    for header in headers:
        response = test_client.get("/api/v1/auth/me", headers=header)
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthenticated"
    assert endpoint.calls == 0


def _unsigned_token(algorithm: str) -> str:
    header = _b64(json.dumps({"alg": algorithm, "typ": "JWT", "kid": "key-a"}).encode())
    payload = _b64(json.dumps(_claims()).encode())
    return f"{header}.{payload}.not-a-signature"


def test_rejects_expired_signature_issuer_audience_and_early_token(client) -> None:
    test_client, _jwks, _endpoint = client
    now = int(time.time())
    tokens = [
        _token(_claims(exp=now - 10)),
        _token(_claims(), private_key=KEY_B),
        _token(_claims(iss="https://other.example/realms/ide")),
        _token(_claims(aud="account")),
        _token(_claims(nbf=now + 120)),
    ]
    for token in tokens:
        response = test_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "unauthenticated"
        assert token not in response.text


def test_rejects_an_id_token(client) -> None:
    test_client, _jwks, _endpoint = client
    claims = _claims()
    del claims["typ"]
    response = test_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {_token(claims)}"},
    )
    assert response.status_code == 401


def test_accepts_rfc9068_access_token_header(client) -> None:
    test_client, _jwks, _endpoint = client
    claims = _claims()
    del claims["typ"]
    token = _token(claims, header_type="at+jwt")
    response = test_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json()["subject"] == SUBJECT


def test_identity_uses_subject_and_hides_email(client) -> None:
    test_client, _jwks, _endpoint = client
    token = _token()
    response = test_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "subject": SUBJECT,
        "issuer": ISSUER,
        "permissions": ["data_sources:manage"],
        "display_name": "person",
        "is_active": True,
    }
    assert "email" not in body
    assert "person@example.com" not in response.text
    assert token not in response.text
    assert body["display_name"] != SUBJECT


def test_display_name_prefers_name_then_username_then_email(client) -> None:
    test_client, _jwks, _endpoint = client
    named = test_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {_token(_claims(name='Ana Pérez'))}"},
    )
    email_only = test_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {_token(_claims(preferred_username=None, name=None))}"},
    )
    unnamed = test_client.get(
        "/api/v1/auth/me",
        headers={
            "Authorization": (
                "Bearer " + _token(_claims(preferred_username=None, name=None, email=None))
            )
        },
    )
    assert named.json()["display_name"] == "Ana Pérez"
    assert email_only.json()["display_name"] == "person@example.com"
    assert unnamed.json()["display_name"] is None


def test_authenticated_user_without_a_mapped_role_is_forbidden(client) -> None:
    test_client, _jwks, _endpoint = client
    token = _token(_claims(realm_access={"roles": ["admin", "realm-admin"]}))
    identity = test_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    denied = test_client.get(
        "/api/v1/permission-checks/data-sources",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert identity.status_code == 200
    assert identity.json()["permissions"] == []
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "forbidden"


def test_roles_outside_the_configured_claim_do_not_grant_access(client) -> None:
    test_client, _jwks, _endpoint = client
    token = _token(
        _claims(
            realm_access={"roles": []},
            resource_access={"ide-api": {"roles": [MANAGER_ROLE]}},
        )
    )
    response = test_client.get(
        "/api/v1/permission-checks/data-sources",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403


def test_explicit_role_authorizes_the_permission(client) -> None:
    test_client, _jwks, _endpoint = client
    response = test_client.get(
        "/api/v1/permission-checks/data-sources",
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert response.status_code == 200
    assert response.json() == {"subject": SUBJECT}


def test_missing_role_claim_grants_no_permission(client) -> None:
    test_client, _jwks, _endpoint = client
    claims = _claims()
    del claims["realm_access"]
    response = test_client.get(
        "/api/v1/permission-checks/data-sources",
        headers={"Authorization": f"Bearer {_token(claims)}"},
    )
    assert response.status_code == 403


def test_audience_can_be_one_of_several_token_audiences(client) -> None:
    test_client, _jwks, _endpoint = client
    response = test_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {_token(_claims(aud=['account', AUDIENCE]))}"},
    )
    assert response.status_code == 200


def test_jwks_cache_and_key_rotation(client) -> None:
    test_client, _jwks, endpoint = client
    first = test_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {_token()}"})
    second = test_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {_token()}"})
    assert first.status_code == 200
    assert second.status_code == 200
    assert endpoint.calls == 1

    endpoint.documents = [JWK_B]
    rotated = test_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {_token(private_key=KEY_B, kid='key-b')}"},
    )
    assert rotated.status_code == 200
    assert endpoint.calls == 2


def test_cached_key_survives_a_later_outage(client) -> None:
    test_client, jwks, endpoint = client
    token = _token()
    assert (
        test_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code
        == 200
    )
    endpoint.status_code = 503
    jwks._fetched_at = 0
    response = test_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert token not in response.text


def test_provider_outage_without_a_cache_is_unavailable(client) -> None:
    test_client, _jwks, endpoint = client
    endpoint.status_code = 503
    token = _token()
    response = test_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 503
    body = response.json()
    assert body["error"]["code"] == "authentication_unavailable"
    assert token not in response.text
    assert "idp.example" not in response.text
    assert "Traceback" not in response.text


def test_redirect_is_not_followed(client) -> None:
    test_client, _jwks, endpoint = client
    endpoint.status_code = 302
    response = test_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {_token()}"})
    assert response.status_code == 503


def test_rejected_token_is_not_logged(client, caplog: pytest.LogCaptureFixture) -> None:
    test_client, _jwks, _endpoint = client
    token = _token(_claims(exp=int(time.time()) - 10))
    with caplog.at_level("INFO"):
        response = test_client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 401
    assert token not in caplog.text
    assert token not in response.text
