"""Store data-source credentials as AES-GCM files.

The master key is supplied by the process. It is never written beside the
ciphertext, and this module does not create a replacement key.
"""

import base64
import os
import re
import secrets
from pathlib import Path
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_LOCAL_TOKEN = re.compile(r"^[0-9a-f]{32}$")
_HEADER = b"IDE1"


class CredentialUnavailable(Exception):
    """The reference is missing or is not a local ciphertext."""


class MasterKeyUnavailable(CredentialUnavailable):
    """The encrypted store has no master key or no directory."""


class MasterKeyInvalid(CredentialUnavailable):
    """The ciphertext cannot be opened with the configured master key."""


class SecretStore(Protocol):
    """Create, read, replace, and delete a credential without returning it to clients."""

    def ensure_writable(self) -> None:
        """Reject a write before a ciphertext or a catalog row is created."""

    def put(self, secret: str) -> str:
        """Store a new secret and return its ``local:`` reference."""

    def replace(self, reference: str, secret: str) -> str:
        """Overwrite one stored secret. The reference stays the same."""

    def resolve(self, reference: str | None) -> str:
        """Return a secret for internal use. The plaintext must not be logged."""

    def delete(self, reference: str | None) -> None:
        """Remove a stored secret. A missing file is already gone."""


class LocalEncryptedStore:
    """Persist ``local:`` secrets as AES-GCM files. The key is not written here."""

    def __init__(self, directory: Path, master_key: bytes) -> None:
        if len(master_key) != 32:
            raise MasterKeyUnavailable
        self._directory = directory
        self._aes = AESGCM(master_key)

    def ensure_writable(self) -> None:
        """The store was opened with a key and a directory."""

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


class UnavailableSecretStore:
    """Fail closed when the master key or the directory is not configured."""

    def ensure_writable(self) -> None:
        raise MasterKeyUnavailable

    def put(self, secret: str) -> str:
        del secret
        raise MasterKeyUnavailable

    def replace(self, reference: str, secret: str) -> str:
        del reference, secret
        raise MasterKeyUnavailable

    def resolve(self, reference: str | None) -> str:
        del reference
        raise MasterKeyUnavailable

    def delete(self, reference: str | None) -> None:
        del reference


def build_secret_store(master_key: str | None, directory: str | None) -> SecretStore:
    """Open the encrypted store when both the key and the directory are configured."""
    if not master_key or not directory:
        return UnavailableSecretStore()
    padded = master_key + "=" * (-len(master_key) % 4)
    try:
        raw = base64.urlsafe_b64decode(padded)
    except Exception as exc:
        raise MasterKeyUnavailable from exc
    return LocalEncryptedStore(Path(directory), raw)
