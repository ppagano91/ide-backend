"""Resolve a credential reference without storing the secret.

The only built-in scheme is ``env:VARIABLE_NAME``. The variable is defined by
the deployment, not by the API caller. Other schemes can be stored as
references and are rejected at verification time until a provider exists.
"""

import os
import re

_REFERENCE = re.compile(r"^[a-z][a-z0-9_-]{0,31}:[A-Za-z0-9_./:-]{1,200}$")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")


class CredentialUnavailable(Exception):
    """The reference is missing or the configured provider cannot read it."""


def reference_is_well_formed(reference: str | None) -> bool:
    """Return whether a stored reference is a pointer rather than a secret."""
    if reference is None:
        return True
    return _REFERENCE.fullmatch(reference) is not None


class EnvSecretResolver:
    """Read ``env:NAME`` from the process environment."""

    def resolve(self, reference: str | None) -> str:
        """Return the secret for a reference. The result must not be logged."""
        if reference is None or not reference_is_well_formed(reference):
            raise CredentialUnavailable
        scheme, _, name = reference.partition(":")
        if scheme != "env" or _ENV_NAME.fullmatch(name) is None:
            raise CredentialUnavailable
        value = os.environ.get(name)
        if value is None or value == "":
            raise CredentialUnavailable
        return value
