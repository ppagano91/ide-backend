"""Browser session tests. Provider tokens exist only inside this module."""

import base64
import logging
import os
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Annotated
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from access_support import grant_roles
from ide.core.database import CATALOG_SCHEMA
from ide.main import create_app
from ide.modules.auth.bff import AuthFlow
from ide.modules.auth.dependencies import require_permission
from ide.modules.auth.identity import AuthenticatedUser, Permission
from ide.modules.auth.jwks import JwksClient
from ide.modules.auth.oidc import OidcClient, code_challenge
from ide.modules.auth.repository import MemoryAuthRepository, PostgresAuthRepository
from test_auth import (
    ISSUER,
    JWK_A,
    KEY_B,
    SUBJECT,
    JwksEndpoint,
    _claims,
    _settings,
    _token,
)
from test_catalog_move import _alembic
from test_catalog_postgres import _local_database_url

CLIENT_ID = "ide-bff"
CLIENT_SECRET = "bff-client-secret"
REDIRECT_URI = "http://127.0.0.1:8000/api/v1/auth/callback"
FRONTEND_URL = "http://127.0.0.1:5173/app"
SESSION_KEY = base64.urlsafe_b64encode(b"b" * 32).decode().rstrip("=")
COOKIE = "ide_session"
AUTH_CODE = "auth-code-one"
REFRESH_ONE = "refresh-token-one"
REFRESH_TWO = "refresh-token-two"
TEST_DATABASE = "ide_auth_bff_test"


class Provider:
    """Token endpoint stand-in. It never logs the form body."""

    def __init__(self) -> None:
        self.nonce = ""
        self.access = ""
        self.id_token = ""
        self.forced_access: str | None = None
        self.forced_id: str | None = None
        self.refresh_subject = SUBJECT
        self.status = 200
        self.revoke_status = 200
        self.exchanges = 0
        self.refreshes = 0
        self.revokes = 0
        self.last_form: dict[str, str] = {}
        self._count = threading.Lock()

    def transport(self) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/revoke"):
                with self._count:
                    self.revokes += 1
                return httpx.Response(self.revoke_status)
            if not request.url.path.endswith("/token"):
                return httpx.Response(404)
            form = dict(parse_qsl(request.content.decode()))
            self.last_form = form
            if form.get("grant_type") == "refresh_token":
                with self._count:
                    self.refreshes += 1
                access = _token(_claims(sub=self.refresh_subject))
                self.access = access
                return httpx.Response(
                    200,
                    json={
                        "access_token": access,
                        "refresh_token": REFRESH_TWO,
                        "expires_in": 300,
                    },
                )
            with self._count:
                self.exchanges += 1
            if self.status != 200:
                return httpx.Response(self.status)
            access = self.forced_access or _token()
            identity = self.forced_id or _identity(self.nonce)
            self.access = access
            self.id_token = identity
            return httpx.Response(
                200,
                json={
                    "access_token": access,
                    "refresh_token": REFRESH_ONE,
                    "id_token": identity,
                    "expires_in": 300,
                },
            )

        return httpx.MockTransport(handler)


def _identity(nonce: str, **overrides: object) -> str:
    now = int(datetime.now(UTC).timestamp())
    claims: dict[str, object] = {
        "iss": ISSUER,
        "sub": SUBJECT,
        "aud": CLIENT_ID,
        "exp": now + 300,
        "iat": now,
        "nonce": nonce,
    }
    claims.update(overrides)
    return _token(claims)


def _bff_settings(**overrides: object):
    values: dict[str, object] = {
        "oidc_client_id": CLIENT_ID,
        "oidc_client_secret": CLIENT_SECRET,
        "oidc_redirect_uri": REDIRECT_URI,
        "auth_frontend_url": FRONTEND_URL,
        "auth_session_key": SESSION_KEY,
        "auth_cookie_secure": False,
        "auth_permission_roles": {"data_sources:manage": ["ide-data-sources-manager"]},
    }
    values.update(overrides)
    return _settings(**values)


def _application(settings, repository, provider: Provider, endpoint: JwksEndpoint):
    application = create_app(settings)
    jwks = JwksClient(
        f"{ISSUER}/protocol/openid-connect/certs",
        timeout_seconds=1,
        cache_seconds=300,
        transport=endpoint.transport(),
    )
    application.state.jwks_client = jwks
    application.state.auth_repository = repository
    application.state.oidc_client = OidcClient(settings, transport=provider.transport())
    grant_roles(application, settings.auth_permission_roles)
    manage = require_permission(Permission.DATA_SOURCES_MANAGE)

    @application.post("/api/v1/permission-checks/data-sources")
    def change_sources(
        user: Annotated[AuthenticatedUser, Depends(manage)],
    ) -> dict[str, str]:
        return {"subject": user.subject}

    return application, jwks


@pytest.fixture
def browser() -> Iterator[tuple[TestClient, Provider, MemoryAuthRepository]]:
    settings = _bff_settings()
    provider = Provider()
    repository = MemoryAuthRepository()
    endpoint = JwksEndpoint([JWK_A])
    application, jwks = _application(settings, repository, provider, endpoint)
    with TestClient(application) as test_client:
        yield test_client, provider, repository
    jwks.close()


def _login(test_client: TestClient) -> tuple[str, dict[str, str]]:
    response = test_client.get(
        "/api/v1/auth/login",
        params={"next": "https://evil.example/steal"},
        follow_redirects=False,
    )
    assert response.status_code == 302
    assert response.headers["cache-control"] == "no-store"
    location = response.headers["location"]
    assert urlsplit(location).netloc == "idp.example"
    assert "evil.example" not in location
    query = dict(parse_qsl(urlsplit(location).query))
    assert query["redirect_uri"] == REDIRECT_URI
    assert query["code_challenge_method"] == "S256"
    assert query["client_id"] == CLIENT_ID
    return location, query


def _callback(test_client: TestClient, query: dict[str, str], **params: str) -> httpx.Response:
    payload = {"code": AUTH_CODE, "state": query["state"], "redirect_uri": "https://evil.example"}
    payload.update(params)
    return test_client.get("/api/v1/auth/callback", params=payload, follow_redirects=False)


def _cookie(response: httpx.Response) -> str:
    header = response.headers["set-cookie"]
    assert header.lower().startswith(f"{COOKIE}=")
    return header.split(";", 1)[0].split("=", 1)[1]


def _assert_secrets_absent(
    response: httpx.Response, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    verifier = provider.last_form.get("code_verifier", "")
    leaked = (
        provider.access,
        provider.id_token,
        REFRESH_ONE,
        REFRESH_TWO,
        AUTH_CODE,
        verifier,
        CLIENT_SECRET,
    )
    text = f"{response.text}\n{response.headers}"
    application_logs = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith("ide.")
    )
    for secret in leaked:
        if secret:
            assert secret not in text
            assert secret not in application_logs


def test_login_starts_authorization_code_with_pkce(browser) -> None:
    test_client, _provider, repository = browser
    _location, query = _login(test_client)
    assert len(repository.transactions) == 1
    stored = next(iter(repository.transactions.values()))
    assert query["state"] not in stored.state_hash
    assert query["nonce"] not in stored.nonce_hash
    assert query["code_challenge"]


def test_callback_creates_a_session_and_redirects_to_the_configured_frontend(
    browser, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    test_client, provider, repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    response = _callback(test_client, query)
    assert response.status_code == 303
    assert response.headers["location"] == FRONTEND_URL
    assert response.headers["cache-control"] == "no-store"
    cookie = _cookie(response)
    header = response.headers["set-cookie"].lower()
    attributes = [part.strip() for part in header.split(";")]
    assert "httponly" in attributes
    assert "samesite=lax" in attributes
    assert "path=/api/v1" in attributes
    assert "secure" not in attributes
    assert code_challenge(provider.last_form["code_verifier"]) == query["code_challenge"]
    assert provider.last_form["redirect_uri"] == REDIRECT_URI
    assert provider.last_form["client_secret"] == CLIENT_SECRET
    session = next(iter(repository.sessions.values()))
    assert provider.access.encode() not in session.access_ciphertext
    assert REFRESH_ONE.encode() not in session.refresh_ciphertext
    assert provider.id_token.encode() not in session.id_token_ciphertext
    identity = test_client.get("/api/v1/auth/me", cookies={COOKIE: cookie})
    assert identity.status_code == 200
    assert identity.json()["subject"] == SUBJECT
    assert identity.json()["permissions"] == ["data_sources:manage"]
    viewed = test_client.get("/api/v1/auth/session", cookies={COOKIE: cookie})
    assert viewed.status_code == 200
    assert viewed.headers["cache-control"] == "no-store"
    assert viewed.json()["authenticated"] is True
    assert viewed.json()["csrf_token"]
    _assert_secrets_absent(response, provider, caplog)
    _assert_secrets_absent(viewed, provider, caplog)


def test_unknown_state_is_rejected_without_consuming_another_login(browser) -> None:
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    rejected = _callback(test_client, query, state="not-the-issued-state")
    assert rejected.status_code == 400
    assert rejected.json()["error"]["code"] == "login_state_invalid"
    assert AUTH_CODE not in rejected.text
    completed = _callback(test_client, query)
    assert completed.status_code == 303
    assert completed.headers["location"] == FRONTEND_URL


def test_replayed_state_is_rejected(browser) -> None:
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    assert _callback(test_client, query).status_code == 303
    replay = _callback(test_client, query)
    assert replay.status_code == 400
    assert replay.json()["error"]["code"] == "login_state_invalid"


def test_wrong_nonce_does_not_create_a_session(browser) -> None:
    test_client, provider, repository = browser
    _location, query = _login(test_client)
    provider.nonce = "different-nonce"
    response = _callback(test_client, query)
    assert response.status_code == 303
    assert urlsplit(response.headers["location"]).path == "/app"
    assert "error=login_failed" in response.headers["location"]
    assert "set-cookie" not in response.headers
    assert repository.sessions == {}
    assert AUTH_CODE not in response.headers["location"]


def test_invalid_code_redirects_without_echoing_it(browser) -> None:
    test_client, provider, repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    provider.status = 400
    response = _callback(test_client, query)
    assert response.status_code == 303
    assert "error=login_failed" in response.headers["location"]
    assert AUTH_CODE not in response.headers["location"]
    assert repository.sessions == {}


def test_expired_access_token_is_rejected_at_login(browser) -> None:
    test_client, provider, repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    provider.forced_access = _token(_claims(exp=int(datetime.now(UTC).timestamp()) - 30))
    response = _callback(test_client, query)
    assert response.status_code == 303
    assert "error=login_failed" in response.headers["location"]
    assert repository.sessions == {}
    assert provider.forced_access not in response.headers["location"]


def test_expired_id_token_is_rejected(browser) -> None:
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.forced_id = _identity(query["nonce"], exp=int(datetime.now(UTC).timestamp()) - 30)
    response = _callback(test_client, query)
    assert response.status_code == 303
    assert "error=login_failed" in response.headers["location"]


def test_id_token_signed_by_an_unknown_key_is_rejected(browser) -> None:
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.forced_id = _token(_identity_claims(query["nonce"]), private_key=KEY_B, kid="key-b")
    response = _callback(test_client, query)
    assert "error=login_failed" in response.headers["location"]


def test_subject_mismatch_is_rejected(browser) -> None:
    test_client, provider, repository = browser
    _location, query = _login(test_client)
    provider.forced_id = _identity(query["nonce"], sub="22222222-2222-2222-2222-222222222222")
    response = _callback(test_client, query)
    assert "error=login_failed" in response.headers["location"]
    assert repository.sessions == {}


def test_missing_code_after_a_valid_state_fails_login(browser) -> None:
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    response = _callback(test_client, query, code="")
    assert response.status_code == 303
    assert "error=login_failed" in response.headers["location"]


def test_secure_cookie_is_marked_when_configured() -> None:
    settings = _bff_settings(auth_cookie_secure=True)
    provider = Provider()
    repository = MemoryAuthRepository()
    endpoint = JwksEndpoint([JWK_A])
    application, jwks = _application(settings, repository, provider, endpoint)
    with TestClient(application) as test_client:
        _location, query = _login(test_client)
        provider.nonce = query["nonce"]
        response = _callback(test_client, query)
    jwks.close()
    header = response.headers["set-cookie"].lower()
    assert "httponly" in header
    assert "secure" in header
    assert "samesite=lax" in header
    assert "path=/api/v1" in header


def test_session_survives_a_new_application_using_the_same_store(browser) -> None:
    test_client, provider, repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    cookie = _cookie(_callback(test_client, query))
    settings = _bff_settings()
    endpoint = JwksEndpoint([JWK_A])
    restarted, jwks = _application(settings, repository, provider, endpoint)
    with TestClient(restarted) as second:
        identity = second.get("/api/v1/auth/me", cookies={COOKIE: cookie})
    jwks.close()
    assert identity.status_code == 200
    assert identity.json()["subject"] == SUBJECT


def test_expired_session_is_anonymous(browser) -> None:
    test_client, provider, repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    cookie = _cookie(_callback(test_client, query))
    next(iter(repository.sessions.values())).expires_at = datetime.now(UTC) - timedelta(seconds=1)
    viewed = test_client.get("/api/v1/auth/session", cookies={COOKIE: cookie})
    assert viewed.status_code == 200
    assert viewed.json() == {"authenticated": False}
    identity = test_client.get("/api/v1/auth/me", cookies={COOKIE: cookie})
    assert identity.status_code == 401
    assert identity.json()["error"]["code"] == "unauthenticated"


def test_refresh_replaces_the_access_token_once(browser) -> None:
    test_client, provider, repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    cookie = _cookie(_callback(test_client, query))
    stored = next(iter(repository.sessions.values()))
    stored.access_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    identity = test_client.get("/api/v1/auth/me", cookies={COOKIE: cookie})
    assert identity.status_code == 200
    assert provider.refreshes == 1
    assert REFRESH_ONE.encode() not in stored.refresh_ciphertext
    assert provider.access.encode() not in stored.access_ciphertext
    assert REFRESH_TWO not in identity.text


def test_concurrent_refresh_rotates_the_token_once(browser) -> None:
    test_client, provider, repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    cookie = _cookie(_callback(test_client, query))
    stored = next(iter(repository.sessions.values()))
    stored.access_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    settings = test_client.app.state.settings
    flow = AuthFlow(
        settings,
        repository,
        test_client.app.state.oidc_client,
        test_client.app.state.jwks_client,
    )
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def restore() -> None:
        barrier.wait()
        try:
            flow.restore(cookie, mutating=False, csrf_token=None)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=restore) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert provider.refreshes == 1


def test_logout_revokes_the_session_and_returns_the_fixed_end_session_url(
    browser, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    cookie = _cookie(_callback(test_client, query))
    viewed = test_client.get("/api/v1/auth/session", cookies={COOKIE: cookie})
    csrf = viewed.json()["csrf_token"]
    response = test_client.post(
        "/api/v1/auth/logout",
        cookies={COOKIE: cookie},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200
    location = response.json()["end_session_url"]
    assert "client_id=ide-bff" in location
    assert "post_logout_redirect_uri=" in location
    assert FRONTEND_URL in location or "127.0.0.1" in location
    assert provider.access not in location
    assert provider.id_token not in location
    assert "id_token" not in location
    assert provider.revokes == 1
    assert "max-age=0" in response.headers["set-cookie"].lower()
    assert test_client.get("/api/v1/auth/me", cookies={COOKIE: cookie}).status_code == 401
    _assert_secrets_absent(response, provider, caplog)


def test_logout_without_csrf_keeps_the_session(browser) -> None:
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    cookie = _cookie(_callback(test_client, query))
    rejected = test_client.post("/api/v1/auth/logout", cookies={COOKIE: cookie})
    assert rejected.status_code == 403
    assert rejected.json()["error"]["code"] == "csrf_required"
    assert provider.revokes == 0
    assert test_client.get("/api/v1/auth/me", cookies={COOKIE: cookie}).status_code == 200


def test_logout_without_a_cookie_is_idempotent(browser) -> None:
    test_client, _provider, _repository = browser
    response = test_client.post("/api/v1/auth/logout")
    assert response.status_code == 200
    assert response.json()["end_session_url"].startswith(f"{ISSUER}/protocol/openid-connect/logout")


def test_failed_revocation_still_drops_the_local_session(browser) -> None:
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    cookie = _cookie(_callback(test_client, query))
    provider.revoke_status = 500
    csrf = test_client.get("/api/v1/auth/session", cookies={COOKIE: cookie}).json()["csrf_token"]
    response = test_client.post(
        "/api/v1/auth/logout",
        cookies={COOKIE: cookie},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200
    assert test_client.get("/api/v1/auth/me", cookies={COOKIE: cookie}).status_code == 401


def test_cookie_mutation_requires_csrf_and_bearer_does_not(browser) -> None:
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    cookie = _cookie(_callback(test_client, query))
    missing = test_client.post("/api/v1/permission-checks/data-sources", cookies={COOKIE: cookie})
    assert missing.status_code == 403
    assert missing.json()["error"]["code"] == "csrf_required"
    csrf = test_client.get("/api/v1/auth/session", cookies={COOKIE: cookie}).json()["csrf_token"]
    accepted = test_client.post(
        "/api/v1/permission-checks/data-sources",
        cookies={COOKIE: cookie},
        headers={"X-CSRF-Token": csrf},
    )
    assert accepted.status_code == 200
    bearer = test_client.post(
        "/api/v1/permission-checks/data-sources",
        headers={"Authorization": f"Bearer {_token()}"},
    )
    assert bearer.status_code == 200


def test_malformed_bearer_does_not_fall_through_to_the_cookie(browser) -> None:
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    cookie = _cookie(_callback(test_client, query))
    response = test_client.get(
        "/api/v1/auth/me",
        cookies={COOKIE: cookie},
        headers={"Authorization": "Bearer not-a-token"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"


def test_existing_bearer_access_still_works_without_a_session() -> None:
    application = create_app(_settings())
    endpoint = JwksEndpoint([JWK_A])
    jwks = JwksClient(
        f"{ISSUER}/protocol/openid-connect/certs",
        timeout_seconds=1,
        cache_seconds=300,
        transport=endpoint.transport(),
    )
    application.state.jwks_client = jwks
    grant_roles(application, _settings().auth_permission_roles)
    with TestClient(application) as test_client:
        login = test_client.get("/api/v1/auth/login")
        identity = test_client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {_token()}"},
        )
    jwks.close()
    assert login.status_code == 503
    assert login.json()["error"]["code"] == "bff_not_configured"
    assert identity.status_code == 200
    assert identity.json()["permissions"] == ["data_sources:manage"]


def test_session_without_the_mapped_role_is_forbidden(browser) -> None:
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    provider.forced_access = _token(_claims(realm_access={"roles": []}))
    cookie = _cookie(_callback(test_client, query))
    identity = test_client.get("/api/v1/auth/me", cookies={COOKIE: cookie})
    assert identity.status_code == 200
    assert identity.json()["permissions"] == []
    csrf = test_client.get("/api/v1/auth/session", cookies={COOKIE: cookie}).json()["csrf_token"]
    rejected = test_client.post(
        "/api/v1/permission-checks/data-sources",
        cookies={COOKIE: cookie},
        headers={"X-CSRF-Token": csrf},
    )
    assert rejected.status_code == 403
    assert rejected.json()["error"]["code"] == "forbidden"


def test_id_token_is_not_accepted_as_a_bearer_credential(browser) -> None:
    test_client, provider, _repository = browser
    _location, query = _login(test_client)
    provider.nonce = query["nonce"]
    _callback(test_client, query)
    response = test_client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {provider.id_token}"},
    )
    assert response.status_code == 401


def test_anonymous_session_view_has_no_cookie() -> None:
    application = create_app(_settings())
    with TestClient(application) as test_client:
        response = test_client.get("/api/v1/auth/session")
    assert response.status_code == 200
    assert response.json() == {"authenticated": False}


def test_same_site_none_requires_secure() -> None:
    with pytest.raises(ValidationError, match="SameSite=None"):
        _bff_settings(auth_cookie_samesite="none", auth_cookie_secure=False)


def test_frontend_error_keeps_the_configured_query() -> None:
    settings = _bff_settings(auth_frontend_url="http://127.0.0.1:5173/app?lang=es")
    provider = Provider()
    repository = MemoryAuthRepository()
    endpoint = JwksEndpoint([JWK_A])
    application, jwks = _application(settings, repository, provider, endpoint)
    with TestClient(application) as test_client:
        _location, query = _login(test_client)
        provider.nonce = query["nonce"]
        provider.status = 400
        response = _callback(test_client, query)
    jwks.close()
    parsed = dict(parse_qsl(urlsplit(response.headers["location"]).query))
    assert parsed["lang"] == "es"
    assert parsed["error"] == "login_failed"
    assert "evil.example" not in response.headers["location"]


def _identity_claims(nonce: str) -> dict[str, object]:
    now = int(datetime.now(UTC).timestamp())
    return {
        "iss": ISSUER,
        "sub": SUBJECT,
        "aud": CLIENT_ID,
        "exp": now + 300,
        "iat": now,
        "nonce": nonce,
    }


@pytest.mark.skipif(
    os.environ.get("IDE_AUTH_SESSION_TEST") != "1",
    reason="Set IDE_AUTH_SESSION_TEST=1 to run the disposable session store.",
)
def test_postgres_session_survives_a_new_engine_and_refreshes_once() -> None:
    source = make_url(_local_database_url())
    if source.host not in {"localhost", "127.0.0.1"}:
        pytest.skip("The configured database server is not local.")
    if source.database == TEST_DATABASE:
        pytest.fail("The disposable database must not be the application database.")
    admin = source.set(database="postgres")
    target = source.set(database=TEST_DATABASE)
    admin_engine = create_engine(admin, isolation_level="AUTOCOMMIT", pool_pre_ping=True)
    first = second = None
    try:
        with admin_engine.connect() as connection:
            _drop_auth_database(connection)
            connection.execute(text(f"CREATE DATABASE {TEST_DATABASE}"))
        _alembic(target, "upgrade", "head")
        provider = Provider()
        endpoint = JwksEndpoint([JWK_A])
        settings = _bff_settings()
        jwks = JwksClient(
            f"{ISSUER}/protocol/openid-connect/certs",
            timeout_seconds=1,
            cache_seconds=300,
            transport=endpoint.transport(),
        )
        oidc = OidcClient(settings, transport=provider.transport())
        first = _engine(target)
        flow = AuthFlow(settings, PostgresAuthRepository(_factory(first)), oidc, jwks)
        query = dict(parse_qsl(urlsplit(flow.begin_login()).query))
        provider.nonce = query["nonce"]
        cookie = flow.complete_login(AUTH_CODE, query["state"])
        first.dispose()
        first = None
        second = _engine(target)
        with second.connect() as connection:
            ciphertext = connection.execute(
                text(f"SELECT access_ciphertext FROM {CATALOG_SCHEMA}.auth_session")
            ).scalar_one()
        assert provider.access.encode() not in bytes(ciphertext)
        restored = AuthFlow(settings, PostgresAuthRepository(_factory(second)), oidc, jwks)
        user = restored.restore(cookie, mutating=False, csrf_token=None)
        assert user.subject == SUBJECT
        with second.begin() as connection:
            connection.execute(
                text(f"UPDATE {CATALOG_SCHEMA}.auth_session SET access_expires_at = :expires"),
                {"expires": datetime.now(UTC) - timedelta(minutes=1)},
            )
        barrier = threading.Barrier(2)
        errors: list[BaseException] = []

        def restore() -> None:
            barrier.wait()
            try:
                restored.restore(cookie, mutating=False, csrf_token=None)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=restore) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert errors == []
        assert provider.refreshes == 1
        jwks.close()
        oidc.close()
    finally:
        for engine in (first, second):
            if engine is not None:
                engine.dispose()
        with admin_engine.connect() as connection:
            _drop_auth_database(connection)
        admin_engine.dispose()


def _engine(url: object):
    return create_engine(
        url,
        pool_pre_ping=True,
        connect_args={"options": f"-csearch_path={CATALOG_SCHEMA}"},
    )


def _factory(engine):
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def _drop_auth_database(connection) -> None:
    connection.execute(
        text(
            """
            SELECT pg_terminate_backend(pid)
            FROM pg_stat_activity
            WHERE datname = :database
              AND pid <> pg_backend_pid()
            """
        ),
        {"database": TEST_DATABASE},
    )
    connection.execute(text(f"DROP DATABASE IF EXISTS {TEST_DATABASE}"))
