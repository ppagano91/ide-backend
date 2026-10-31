"""Verify an access token and build the authenticated caller.

Signature checks happen before any claim is trusted. ID tokens are rejected:
a header ``typ`` of ``JWT`` must also carry the Keycloak access-token claim
``typ=Bearer``. A header ``typ`` of ``at+jwt`` is an access token by itself.
"""

from collections.abc import Mapping

import jwt
from jwt import (
    DecodeError,
    ExpiredSignatureError,
    ImmatureSignatureError,
    InvalidAlgorithmError,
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
from ide.modules.auth.permissions import granted_permissions

_ACCESS_HEADER_TYPES = frozenset({"jwt", "at+jwt"})
_MAX_SUBJECT_LENGTH = 256


def authenticate(token: str, settings: Settings, jwks: JwksClient) -> AuthenticatedUser:
    """Return the caller represented by a verified access token."""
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
    try:
        decoded = jwt.decode(
            token,
            signing_key,
            algorithms=[algorithm],
            issuer=settings.oidc_issuer,
            leeway=settings.oidc_clock_skew_seconds,
            options={
                "require": ["exp", "iss", "sub", "aud"],
                "verify_aud": False,
                "verify_signature": True,
            },
        )
    except ExpiredSignatureError as exc:
        raise InvalidAccessToken("expired") from exc
    except ImmatureSignatureError as exc:
        raise InvalidAccessToken("not_yet_valid") from exc
    except InvalidIssuerError as exc:
        raise InvalidAccessToken("issuer") from exc
    except InvalidSignatureError as exc:
        raise InvalidAccessToken("signature") from exc
    except InvalidAlgorithmError as exc:
        raise InvalidAccessToken("algorithm") from exc
    except (DecodeError, InvalidTokenError) as exc:
        raise InvalidAccessToken("malformed") from exc
    if not isinstance(decoded, dict):
        raise InvalidAccessToken("malformed")
    _require_access_token(header_type, decoded)
    _require_audience(decoded, settings.oidc_audiences)
    subject = decoded.get("sub")
    if not isinstance(subject, str) or not subject.strip() or len(subject) > _MAX_SUBJECT_LENGTH:
        raise InvalidAccessToken("subject")
    return AuthenticatedUser(
        subject=subject,
        issuer=settings.oidc_issuer,
        permissions=granted_permissions(decoded, settings),
    )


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
