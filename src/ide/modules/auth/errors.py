"""Failures raised while checking an access token.

These exceptions stay inside the process. HTTP handlers translate them into
the public error envelope and do not copy their text into the response.
"""


class InvalidAccessToken(Exception):
    """The presented credential is missing or is not a valid access token."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class AuthenticationUnavailable(Exception):
    """The provider's signing keys cannot be obtained or reused."""


class UnknownSigningKey(Exception):
    """The provider published keys, and none is usable for this token."""
