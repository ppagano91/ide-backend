"""Confidential-client calls to Keycloak.

The browser never sees the client secret, the code verifier, or the token
response. This module does not validate JWTs; ``tokens.py`` does that.
"""

import base64
import hashlib
import logging
import secrets
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from ide.core.config import Settings

logger = logging.getLogger(__name__)

_CODE_CHALLENGE_METHOD = "S256"


class OidcExchangeFailed(Exception):
    """The provider refused or could not complete a token request."""


@dataclass(frozen=True, slots=True)
class TokenSet:
    """Provider tokens. Callers encrypt them before persistence."""

    access_token: str
    refresh_token: str
    id_token: str | None
    expires_in: int


class OidcClient:
    """Authorization Code + PKCE against the configured realm."""

    def __init__(self, settings: Settings, transport: httpx.BaseTransport | None = None) -> None:
        self._settings = settings
        self._http = httpx.Client(
            timeout=settings.oidc_http_timeout_seconds,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        """Close the HTTP client."""
        self._http.close()

    def authorization_url(self, state: str, nonce: str, code_challenge: str) -> str:
        """Build the Keycloak redirect. The redirect URI comes from configuration."""
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self._settings.oidc_client_id,
                "redirect_uri": self._settings.oidc_redirect_uri,
                "scope": "openid",
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge,
                "code_challenge_method": _CODE_CHALLENGE_METHOD,
            }
        )
        return f"{self._settings.oidc_issuer}/protocol/openid-connect/auth?{query}"

    def end_session_url(self) -> str:
        """Return the fixed RP logout URL. It contains no token."""
        query = urlencode(
            {
                "client_id": self._settings.oidc_client_id,
                "post_logout_redirect_uri": self._settings.resolved_post_logout_url,
            }
        )
        return f"{self._settings.oidc_issuer}/protocol/openid-connect/logout?{query}"

    def exchange_code(self, code: str, code_verifier: str) -> TokenSet:
        """Trade an authorization code for tokens. The verifier never leaves the server."""
        return self._token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._settings.oidc_redirect_uri,
                "client_id": self._settings.oidc_client_id,
                "client_secret": self._secret(),
                "code_verifier": code_verifier,
            }
        )

    def refresh(self, refresh_token: str) -> TokenSet:
        """Rotate the refresh token and return a new access token."""
        return self._token(
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self._settings.oidc_client_id,
                "client_secret": self._secret(),
            }
        )

    def revoke(self, refresh_token: str) -> None:
        """Ask Keycloak to revoke the refresh token. Failure is logged by type only."""
        try:
            response = self._http.post(
                f"{self._settings.oidc_issuer}/protocol/openid-connect/revoke",
                data={
                    "token": refresh_token,
                    "token_type_hint": "refresh_token",
                    "client_id": self._settings.oidc_client_id,
                    "client_secret": self._secret(),
                },
            )
        except httpx.HTTPError as exc:
            logger.warning("OIDC revocation failed error=%s", type(exc).__name__)
            return
        if response.status_code >= 400:
            logger.warning("OIDC revocation failed status=%s", response.status_code)

    def _token(self, form: dict[str, str]) -> TokenSet:
        try:
            response = self._http.post(
                f"{self._settings.oidc_issuer}/protocol/openid-connect/token",
                data=form,
            )
        except httpx.HTTPError as exc:
            logger.warning("OIDC token request failed error=%s", type(exc).__name__)
            raise OidcExchangeFailed from exc
        if response.status_code != 200:
            logger.warning("OIDC token request failed status=%s", response.status_code)
            raise OidcExchangeFailed
        try:
            payload = response.json()
        except ValueError as exc:
            raise OidcExchangeFailed from exc
        if not isinstance(payload, dict):
            raise OidcExchangeFailed
        access = payload.get("access_token")
        refresh = payload.get("refresh_token")
        expires_in = payload.get("expires_in")
        identity = payload.get("id_token")
        if (
            not isinstance(access, str)
            or not isinstance(refresh, str)
            or not isinstance(expires_in, int)
            or expires_in <= 0
        ):
            raise OidcExchangeFailed
        if identity is not None and not isinstance(identity, str):
            raise OidcExchangeFailed
        return TokenSet(
            access_token=access,
            refresh_token=refresh,
            id_token=identity,
            expires_in=expires_in,
        )

    def _secret(self) -> str:
        secret = self._settings.oidc_client_secret
        if secret is None:
            raise OidcExchangeFailed
        return secret.get_secret_value()


def new_secret() -> str:
    """Return a URL-safe secret for state, nonce, or the PKCE verifier."""
    return secrets.token_urlsafe(32)


def code_challenge(verifier: str) -> str:
    """Return the S256 PKCE challenge for ``verifier``."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
