"""Security primitives.

Redaction lives here. Access-token verification lives in ``ide.modules.auth``
and does not grant administrative permissions by itself.
"""

import re

ALLOWED_JWT_ALGORITHMS = frozenset(
    {
        "RS256",
        "RS384",
        "RS512",
        "PS256",
        "PS384",
        "PS512",
        "ES256",
        "ES384",
        "ES512",
    }
)

_URL_USERINFO_PASSWORD = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^/\s:@]+:)([^@\s/]+)(@)")
_BEARER = re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._~+/=-]+)")
_ASSIGNMENT = re.compile(
    r"(?i)(password|passwd|secret|token|authorization|credential|api_key|access_key|database_url)"
    r"(\s*[\"']?\s*[:=]\s*[\"']?)([^\"'\s,;&]+)"
)


def redact_sensitive_text(value: str) -> str:
    """Mask passwords, tokens, and database URL userinfo in free text."""
    redacted = _BEARER.sub(r"\1***", value)
    redacted = _URL_USERINFO_PASSWORD.sub(r"\1***\3", redacted)
    return _ASSIGNMENT.sub(r"\1\2***", redacted)
