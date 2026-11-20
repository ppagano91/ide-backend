"""Resolve a credential reference without returning it to an API client.

``env:NAME`` reads a deployment variable. ``local:`` reads a file encrypted
with AES-GCM. The master key is supplied by the process and is never stored
beside the ciphertext.
"""

import base64
import os
import re
import secrets
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_REFERENCE = re.compile(r"^[a-z][a-z0-9_-]{0,31}:[A-Za-z0-9_./:-]{1,200}$")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_LOCAL_TOKEN = re.compile(r"^[0-9a-f]{32}$")
_HEADER = b"IDE1"


class CredentialUnavailable(Exception):
    """The reference is missing or the configured provider cannot read it."""


class MasterKeyUnavailable(CredentialUnavailable):
    """The local store has no master key or no directory."""


class MasterKeyInvalid(CredentialUnavailable):
    """The ciphertext cannot be opened with the configured master key."""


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

    def put(self, secret: str) -> str:
        """Environment references are not created by the API."""
        del secret
        raise CredentialUnavailable

    def replace(self, reference: str, secret: str) -> str:
        """Environment references are not rewritten by the API."""
        del reference, secret
        raise CredentialUnavailable

    def delete(self, reference: str | None) -> None:
        """Leave deployment variables untouched."""
        del reference

    def ensure_writable(self) -> None:
        """The environment provider does not accept API passwords."""
        raise MasterKeyUnavailable


class LocalEncryptedStore:
    """Persist ``local:`` secrets as AES-GCM files. The key is not written here."""

    def __init__(self, directory: Path, master_key: bytes) -> None:
        if len(master_key) != 32:
            raise MasterKeyUnavailable
        self._directory = directory
        self._aes = AESGCM(master_key)

    def put(self, secret: str) -> str:
        """Store a new secret and return its reference."""
        reference = f"local:{secrets.token_hex(16)}"
        self._write(reference, secret)
        return reference

    def replace(self, reference: str, secret: str) -> str:
        """Overwrite one local secret. The reference stays the same."""
        self._token(reference)
        self._write(reference, secret)
        return reference

    def resolve(self, reference: str | None) -> str:
        """Decrypt one local secret. The plaintext must not be logged."""
        path = self._path(reference)
        if not path.is_file():
            raise CredentialUnavailable
        payload = path.read_bytes()
        if len(payload) < len(_HEADER) + 12 + 16 or not payload.startswith(_HEADER):
            raise CredentialUnavailable
        nonce = payload[len(_HEADER) : len(_HEADER) + 12]
        ciphertext = payload[len(_HEADER) + 12 :]
        try:
            plain = self._aes.decrypt(nonce, ciphertext, reference.encode("utf-8"))
        except InvalidTag as exc:
            raise MasterKeyInvalid from exc
        return plain.decode("utf-8")

    def delete(self, reference: str | None) -> None:
        """Remove a local ciphertext. A missing file is already gone."""
        if reference is None or not reference.startswith("local:"):
            return
        path = self._path(reference)
        path.unlink(missing_ok=True)

    def _write(self, reference: str, secret: str) -> None:
        self._directory.mkdir(parents=True, exist_ok=True)
        nonce = secrets.token_bytes(12)
        ciphertext = self._aes.encrypt(nonce, secret.encode("utf-8"), reference.encode("utf-8"))
        path = self._path(reference)
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(_HEADER + nonce + ciphertext)
        os.replace(temporary, path)

    def _path(self, reference: str | None) -> Path:
        return self._directory / f"{self._token(reference)}.bin"

    def _token(self, reference: str | None) -> str:
        if reference is None or not reference.startswith("local:"):
            raise CredentialUnavailable
        token = reference.removeprefix("local:")
        if _LOCAL_TOKEN.fullmatch(token) is None:
            raise CredentialUnavailable
        return token


class CompositeSecretStore:
    """Dispatch ``env:`` and ``local:`` references. API passwords use ``local:``."""

    def __init__(self, local: LocalEncryptedStore | None) -> None:
        self._env = EnvSecretResolver()
        self._local = local

    def ensure_writable(self) -> None:
        """Reject a password before any ciphertext or catalog row is created."""
        if self._local is None:
            raise MasterKeyUnavailable

    def put(self, secret: str) -> str:
        self.ensure_writable()
        assert self._local is not None
        return self._local.put(secret)

    def replace(self, reference: str, secret: str) -> str:
        self.ensure_writable()
        assert self._local is not None
        if not reference.startswith("local:"):
            raise CredentialUnavailable
        return self._local.replace(reference, secret)

    def resolve(self, reference: str | None) -> str:
        scheme, _, _name = (reference or "").partition(":")
        if scheme == "env":
            return self._env.resolve(reference)
        if scheme == "local":
            if self._local is None:
                raise MasterKeyUnavailable
            return self._local.resolve(reference)
        raise CredentialUnavailable

    def delete(self, reference: str | None) -> None:
        if reference is None or not reference.startswith("local:"):
            return
        if self._local is None:
            return
        self._local.delete(reference)


def build_secret_store(master_key: str | None, directory: str | None) -> CompositeSecretStore:
    """Open the local store when both the key and the directory are configured."""
    if not master_key or not directory:
        return CompositeSecretStore(None)
    padded = master_key + "=" * (-len(master_key) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded)
    except Exception as exc:
        raise MasterKeyUnavailable from exc
    return CompositeSecretStore(LocalEncryptedStore(Path(directory), raw))
