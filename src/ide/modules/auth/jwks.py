"""Cached public keys from the identity provider.

A cached key remains usable when a later refresh fails. An unknown key forces
one refresh so a rotation can succeed. Redirects are not followed.
"""

import logging
import threading
import time

import httpx
from jwt import PyJWK, PyJWKError

from ide.modules.auth.errors import AuthenticationUnavailable, UnknownSigningKey

logger = logging.getLogger(__name__)

_MAX_KEYS = 32


class JwksClient:
    """Fetch and cache the provider JWKS."""

    def __init__(
        self,
        url: str,
        *,
        timeout_seconds: float,
        cache_seconds: int,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._url = url
        self._cache_seconds = cache_seconds
        self._client = httpx.Client(
            timeout=timeout_seconds,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )
        self._documents: dict[str, dict[str, object]] = {}
        self._fetched_at = 0.0
        self._lock = threading.Lock()

    def close(self) -> None:
        """Close the HTTP client."""
        self._client.close()

    def signing_key(self, kid: str, algorithm: str) -> object:
        """Return the public key for ``kid``, refreshing when required."""
        with self._lock:
            fresh = self._fresh_key(kid, algorithm)
            if fresh is not None:
                return fresh
            try:
                self._refresh()
            except AuthenticationUnavailable:
                cached = self._key(kid, algorithm)
                if cached is not None:
                    logger.warning("JWKS refresh failed; using a cached signing key.")
                    return cached
                raise
            selected = self._key(kid, algorithm)
            if selected is None:
                raise UnknownSigningKey(kid)
            return selected

    def _fresh_key(self, kid: str, algorithm: str) -> object | None:
        if self._fetched_at <= 0:
            return None
        if time.monotonic() - self._fetched_at > self._cache_seconds:
            return None
        return self._key(kid, algorithm)

    def _refresh(self) -> None:
        try:
            response = self._client.get(self._url, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            logger.warning("JWKS refresh failed error=%s", type(exc).__name__)
            raise AuthenticationUnavailable from exc
        if response.status_code != 200:
            logger.warning("JWKS refresh failed status=%s", response.status_code)
            raise AuthenticationUnavailable
        try:
            payload = response.json()
        except ValueError as exc:
            logger.warning("JWKS refresh failed error=ValueError")
            raise AuthenticationUnavailable from exc
        keys = payload.get("keys") if isinstance(payload, dict) else None
        if not isinstance(keys, list):
            logger.warning("JWKS refresh failed error=invalid_document")
            raise AuthenticationUnavailable
        documents: dict[str, dict[str, object]] = {}
        for item in keys[:_MAX_KEYS]:
            if not isinstance(item, dict):
                continue
            kid = item.get("kid")
            if isinstance(kid, str) and kid:
                documents[kid] = item
        self._documents = documents
        self._fetched_at = time.monotonic()

    def _key(self, kid: str, algorithm: str) -> object | None:
        document = self._documents.get(kid)
        if document is None or not _is_signing_jwk(document, algorithm):
            return None
        try:
            return PyJWK.from_dict(document).key
        except (PyJWKError, ValueError):
            return None


def _is_signing_jwk(document: dict[str, object], algorithm: str) -> bool:
    if document.get("use") not in {None, "sig"}:
        return False
    declared = document.get("alg")
    if declared is not None and declared != algorithm:
        return False
    key_type = document.get("kty")
    if algorithm.startswith(("RS", "PS")):
        return key_type == "RSA"
    if algorithm.startswith("ES"):
        return key_type == "EC"
    return False
