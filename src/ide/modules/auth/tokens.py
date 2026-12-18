"""Verify an access token and build the authenticated caller.

Signature checks happen before any claim is trusted. ID tokens are rejected by
``authenticate``: a header ``typ`` of ``JWT`` must also carry the Keycloak
access-token claim ``typ=Bearer``. A header ``typ`` of ``at+jwt`` is an access
token by itself. ``validate_id_token`` is the only path that accepts an ID token.
"""

import hashlib
import secrets
from collections.abc import Mapping

import jwt
from jwt import (
    DecodeError,
    ExpiredSignatureError,
    ImmatureSignatureError,
    InvalidAlgorithmError,
    InvalidAudienceError,
    InvalidIssuerError,
    InvalidSignatureError,
    InvalidTokenError,
)

from ide.core.config import Settings
from ide.core.security import ALLOWED_JWT_ALGORITHMS
from ide.modules.auth.errors import (
    AuthenticationUnavailable,
    InvalidAccessToken,
    UnknownSigningKey,
)
from ide.modules.auth.identity import AuthenticatedUser
from ide.modules.auth.jwks import JwksClient
from ide.modules.auth.permissions import token_roles

_ACCESS_HEADER_TYPES = frozenset({"jwt", "at+jwt"})
_MAX_SUBJECT_LENGTH = 256


def authenticate(token: str, settings: Settings, jwks: JwksClient) -> AuthenticatedUser:
    """Return the caller represented by a verified access token."""
    header_type, decoded = _verified_claims(token, settings, jwks, audience=None)
    _require_access_token(header_type, decoded)
    _require_audience(decoded, settings.oidc_audiences)
    return AuthenticatedUser(
        subject=_subject(decoded),
        issuer=settings.oidc_issuer,
        permissions=frozenset(),
        display_name=_display_name(decoded),
        email=_email(decoded),
        roles=token_roles(decoded, settings),
    )


def validate_id_token(
    token: str,
    settings: Settings,
    jwks: JwksClient,
    *,
    audience: str,
    nonce_hash: str,
) -> str:
    """Return the subject of an ID token bound to this login's nonce."""
    _header_type, decoded = _verified_claims(token, settings, jwks, audience=audience)
    presented = decoded.get("nonce")
    if not isinstance(presented, str) or len(presented) > 512:
        raise InvalidAccessToken("nonce")
    if not secrets.compare_digest(_sha256(presented), nonce_hash):
        raise InvalidAccessToken("nonce")
    party = decoded.get("azp")
    if party is not None and party != audience:
        raise InvalidAccessToken("authorized_party")
    return _subject(decoded)


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _verified_claims(
    token: str,
    settings: Settings,
    jwks: JwksClient,
    *,
    audience: str | None,
) -> tuple[str, dict[str, object]]:
    if not settings.authentication_configured:
        raise InvalidAccessToken("not_configured")
    header = _header(token)
    algorithm = header.get("alg")
    if (
        not isinstance(algorithm, str)
        or algorithm not in ALLOWED_JWT_ALGORITHMS
        or algorithm not in settings.oidc_allowed_algorithms
    ):
        raise InvalidAccessToken("algorithm")
    header_type = header.get("typ")
    if not isinstance(header_type, str) or header_type.lower() not in _ACCESS_HEADER_TYPES:
        raise InvalidAccessToken("token_type")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid or any(character.isspace() for character in kid):
        raise InvalidAccessToken("key_id")
    try:
        signing_key = jwks.signing_key(kid, algorithm)
    except UnknownSigningKey as exc:
        raise InvalidAccessToken("unknown_key") from exc
    except AuthenticationUnavailable:
        raise
    options = {
        "require": ["exp", "iss", "sub", "aud"],
        "verify_aud": audience is not None,
        "verify_signature": True,
    }
    decode_args: dict[str, object] = {
        "algorithms": [algorithm],
        "issuer": settings.oidc_issuer,
        "leeway": settings.oidc_clock_skew_seconds,
        "options": options,
    }
    if audience is not None:
        decode_args["audience"] = audience
    try:
        decoded = jwt.decode(token, signing_key, **decode_args)  # type: ignore[arg-type]
    except ExpiredSignatureError as exc:
        raise InvalidAccessToken("expired") from exc
    except ImmatureSignatureError as exc:
        raise InvalidAccessToken("not_yet_valid") from exc
    except InvalidIssuerError as exc:
        raise InvalidAccessToken("issuer") from exc
    except InvalidAudienceError as exc:
        raise InvalidAccessToken("audience") from exc
    except InvalidSignatureError as exc:
        raise InvalidAccessToken("signature") from exc
    except InvalidAlgorithmError as exc:
        raise InvalidAccessToken("algorithm") from exc
    except (DecodeError, InvalidTokenError) as exc:
        raise InvalidAccessToken("malformed") from exc
    if not isinstance(decoded, dict):
        raise InvalidAccessToken("malformed")
    return header_type, decoded


def _display_name(claims: Mapping[str, object]) -> str | None:
    """Prefer name, then preferred_username, then email. Never the subject."""
    for key in ("name", "preferred_username", "email"):
        value = claims.get(key)
        if not isinstance(value, str):
            continue
        label = " ".join(value.split())
        if not label or len(label) > _MAX_SUBJECT_LENGTH:
            continue
        if any(ord(character) < 32 for character in label):
            continue
        return label
    return None


def _email(claims: Mapping[str, object]) -> str | None:
    """Return a presentable email claim, or none. It is not an identifier."""
    value = claims.get("email")
    if not isinstance(value, str):
        return None
    label = value.strip()
    if not label or len(label) > 256 or "@" not in label:
        return None
    if any(ord(character) < 32 or character.isspace() for character in label):
        return None
    return label


def _subject(claims: Mapping[str, object]) -> str:
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > _MAX_SUBJECT_LENGTH:
        raise InvalidAccessToken("subject")
    return subject


def _header(token: str) -> dict[str, object]:
    if token.count(".") != 2:
        raise InvalidAccessToken("malformed")
    try:
        header = jwt.get_unverified_header(token)
    except (DecodeError, InvalidTokenError) as exc:
        raise InvalidAccessToken("malformed") from exc
    if not isinstance(header, dict):
        raise InvalidAccessToken("malformed")
    return header


def _require_access_token(header_type: str, claims: Mapping[str, object]) -> None:
    if header_type.lower() == "at+jwt":
        return
    if claims.get("typ") != "Bearer":
        raise InvalidAccessToken("token_type")


def _require_audience(claims: Mapping[str, object], accepted: tuple[str, ...]) -> None:
    raw = claims.get("aud")
    if isinstance(raw, str):
        presented = {raw}
    elif isinstance(raw, list):
        presented = {item for item in raw if isinstance(item, str)}
    else:
        raise InvalidAccessToken("audience")
    if not presented.intersection(accepted):
        raise InvalidAccessToken("audience")
