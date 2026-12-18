"""Browser login. Tokens stay in the catalog; the browser receives a session key."""

import base64
import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from cryptography.exceptions import InvalidTag

from ide.core.config import Settings
from ide.modules.auth.cipher import SessionCipher
from ide.modules.auth.errors import AuthenticationUnavailable, InvalidAccessToken
from ide.modules.auth.identity import AuthenticatedUser
from ide.modules.auth.jwks import JwksClient
from ide.modules.auth.oidc import (
    OidcClient,
    OidcExchangeFailed,
    TokenSet,
    code_challenge,
    new_secret,
)
from ide.modules.auth.repository import AuthRepository, StoredSession, StoredTransaction
from ide.modules.auth.tokens import authenticate, validate_id_token

logger = logging.getLogger(__name__)

_LOGIN_TTL = timedelta(minutes=10)
_REFRESH_SKEW = timedelta(seconds=30)


class AuthFlowError(Exception):
    """A browser login or session step was refused."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class SessionView:
    """Identity the browser may see. It does not include provider tokens."""

    subject: str
    issuer: str
    permissions: tuple[str, ...]
    csrf_token: str
    expires_at: datetime
    display_name: str | None = None
    roles: frozenset[str] = frozenset()


class AuthFlow:
    """Authorization Code + PKCE, session restore, refresh, and logout."""

    def __init__(
        self,
        settings: Settings,
        repository: AuthRepository,
        oidc: OidcClient,
        jwks: JwksClient,
    ) -> None:
        self._settings = settings
        self._repository = repository
        self._oidc = oidc
        self._jwks = jwks
        key = settings.auth_session_key
        self._cipher = None if key is None else SessionCipher(base64_key(key.get_secret_value()))

    def begin_login(self) -> str:
        """Persist a one-time transaction and return the Keycloak URL."""
        self._require_bff()
        assert self._cipher is not None
        state = new_secret()
        nonce = new_secret()
        verifier = new_secret()
        state_hash = _digest(state)
        self._repository.save_transaction(
            StoredTransaction(
                state_hash=state_hash,
                nonce_hash=_digest(nonce),
                code_verifier_ciphertext=self._cipher.encrypt(verifier, state_hash),
                expires_at=datetime.now(UTC) + _LOGIN_TTL,
            )
        )
        return self._oidc.authorization_url(state, nonce, code_challenge(verifier))

    def complete_login(self, code: str | None, state: str | None) -> str:
        """Exchange one code and return the new session cookie value."""
        self._require_bff()
        assert self._cipher is not None
        if not state:
            raise AuthFlowError("login_state_invalid")
        state_hash = _digest(state)
        transaction = self._repository.take_transaction(state_hash)
        if transaction is None:
            raise AuthFlowError("login_state_invalid")
        if not code:
            raise AuthFlowError("login_failed")
        try:
            verifier = self._cipher.decrypt(transaction.code_verifier_ciphertext, state_hash)
            tokens = self._oidc.exchange_code(code, verifier)
            subject = validate_id_token(
                tokens.id_token or "",
                self._settings,
                self._jwks,
                audience=self._client_id(),
                nonce_hash=transaction.nonce_hash,
            )
            user = authenticate(tokens.access_token, self._settings, self._jwks)
        except (InvalidTag, OidcExchangeFailed, InvalidAccessToken, AuthenticationUnavailable):
            logger.info("Browser login failed.")
            raise AuthFlowError("login_failed") from None
        if user.subject != subject:
            raise AuthFlowError("login_failed")
        cookie = new_secret()
        key_hash = _digest(cookie)
        now = datetime.now(UTC)
        self._repository.save_session(
            StoredSession(
                key_hash=key_hash,
                subject=user.subject,
                issuer=user.issuer,
                csrf_token=new_secret(),
                access_ciphertext=self._cipher.encrypt(tokens.access_token, key_hash),
                refresh_ciphertext=self._cipher.encrypt(tokens.refresh_token, key_hash),
                id_token_ciphertext=self._cipher.encrypt(tokens.id_token or "", key_hash),
                access_expires_at=now + timedelta(seconds=tokens.expires_in),
                expires_at=now + timedelta(seconds=self._settings.auth_session_ttl_seconds),
                revoked=False,
            )
        )
        return cookie

    def restore(
        self,
        cookie: str | None,
        *,
        mutating: bool,
        csrf_token: str | None,
    ) -> AuthenticatedUser:
        """Return the caller for a session cookie, refreshing the access token when needed."""
        user, _stored = self._enter(cookie, mutating=mutating, csrf_token=csrf_token)
        return user

    def view(self, cookie: str | None) -> SessionView | None:
        """Return the public session, or none when the cookie is absent or expired."""
        if not self._settings.bff_configured or not cookie:
            return None
        try:
            user, stored = self._enter(cookie, mutating=False, csrf_token=None)
        except AuthFlowError as exc:
            if exc.code == "authentication_unavailable":
                raise
            return None
        return SessionView(
            subject=user.subject,
            issuer=user.issuer,
            permissions=tuple(sorted(permission.value for permission in user.permissions)),
            csrf_token=stored.csrf_token,
            expires_at=stored.expires_at,
            display_name=user.display_name,
            roles=user.roles,
        )

    def logout(self, cookie: str | None, csrf_token: str | None) -> str:
        """Revoke the session and return the fixed Keycloak logout URL."""
        self._require_bff()
        end_session = self._oidc.end_session_url()
        if not cookie:
            return end_session
        key_hash = _digest(cookie)
        refresh = None
        with self._repository.lock_session(key_hash) as stored:
            if stored is None or stored.revoked or stored.expires_at <= datetime.now(UTC):
                return end_session
            if not _same(csrf_token, stored.csrf_token):
                raise AuthFlowError("csrf_required")
            assert self._cipher is not None
            try:
                refresh = self._cipher.decrypt(stored.refresh_ciphertext, key_hash)
            except InvalidTag:
                refresh = None
            stored.revoked = True
        if refresh:
            self._oidc.revoke(refresh)
        return end_session

    def failure_redirect(self) -> str:
        """Return the configured frontend URL with a fixed error marker."""
        parts = urlsplit(self._settings.auth_frontend_url or "")
        query = dict(parse_qsl(parts.query, keep_blank_values=True))
        query["error"] = "login_failed"
        return urlunsplit(parts._replace(query=urlencode(query)))

    def _enter(
        self,
        cookie: str | None,
        *,
        mutating: bool,
        csrf_token: str | None,
    ) -> tuple[AuthenticatedUser, StoredSession]:
        """Load one session under its lock. Refresh and revocation commit with that lock."""
        self._require_bff()
        if not cookie:
            raise AuthFlowError("unauthenticated")
        failure: AuthFlowError | None = None
        user: AuthenticatedUser | None = None
        with self._repository.lock_session(_digest(cookie)) as stored:
            if stored is None or stored.revoked or stored.expires_at <= datetime.now(UTC):
                failure = AuthFlowError("unauthenticated")
            elif mutating and not _same(csrf_token, stored.csrf_token):
                failure = AuthFlowError("csrf_required")
            else:
                try:
                    user = self._caller(stored)
                except AuthFlowError as exc:
                    failure = exc
            current = stored
        if failure is not None or user is None or current is None:
            raise failure or AuthFlowError("unauthenticated")
        return user, current

    def _caller(self, stored: StoredSession) -> AuthenticatedUser:
        assert self._cipher is not None
        try:
            if stored.access_expires_at <= datetime.now(UTC) + _REFRESH_SKEW:
                raise InvalidAccessToken("expired")
            access = self._cipher.decrypt(stored.access_ciphertext, stored.key_hash)
            return authenticate(access, self._settings, self._jwks)
        except InvalidAccessToken as exc:
            if exc.reason != "expired":
                stored.revoked = True
                raise AuthFlowError("unauthenticated") from None
            return self._rotate(stored)
        except AuthenticationUnavailable:
            raise AuthFlowError("authentication_unavailable") from None
        except InvalidTag:
            stored.revoked = True
            raise AuthFlowError("unauthenticated") from None

    def _rotate(self, stored: StoredSession) -> AuthenticatedUser:
        assert self._cipher is not None
        try:
            refresh = self._cipher.decrypt(stored.refresh_ciphertext, stored.key_hash)
            tokens = self._oidc.refresh(refresh)
            user = authenticate(tokens.access_token, self._settings, self._jwks)
        except (InvalidTag, OidcExchangeFailed, InvalidAccessToken, AuthenticationUnavailable):
            stored.revoked = True
            logger.info("Session refresh failed.")
            raise AuthFlowError("unauthenticated") from None
        if user.subject != stored.subject or user.issuer != stored.issuer:
            stored.revoked = True
            raise AuthFlowError("unauthenticated")
        self._store_tokens(stored, tokens)
        return user

    def _store_tokens(self, stored: StoredSession, tokens: TokenSet) -> None:
        assert self._cipher is not None
        stored.access_ciphertext = self._cipher.encrypt(tokens.access_token, stored.key_hash)
        stored.refresh_ciphertext = self._cipher.encrypt(tokens.refresh_token, stored.key_hash)
        if tokens.id_token:
            stored.id_token_ciphertext = self._cipher.encrypt(tokens.id_token, stored.key_hash)
        stored.access_expires_at = datetime.now(UTC) + timedelta(seconds=tokens.expires_in)

    def _require_bff(self) -> None:
        if not self._settings.bff_configured or self._cipher is None:
            raise AuthFlowError("bff_not_configured")

    def _client_id(self) -> str:
        client_id = self._settings.oidc_client_id
        if client_id is None:
            raise AuthFlowError("bff_not_configured")
        return client_id


def base64_key(value: str) -> bytes:
    """Decode the configured session key. Settings already checked its length."""
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _same(presented: str | None, expected: str) -> bool:
    if presented is None or len(presented) != len(expected):
        return False
    return secrets.compare_digest(presented, expected)
