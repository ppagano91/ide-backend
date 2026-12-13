"""Encrypt session credentials. The key stays outside the catalog.

This is not the data-source secret store. Those files hold database passwords.
Session tokens are a different secret and use their own key.
"""

import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class SessionCipher:
    """AES-GCM for one session field. ``aad`` binds the ciphertext to its row."""

    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError("The session key must be 32 bytes.")
        self._aes = AESGCM(key)

    def encrypt(self, plaintext: str, aad: str) -> bytes:
        """Return nonce plus ciphertext. The plaintext is not retained."""
        nonce = secrets.token_bytes(12)
        sealed = self._aes.encrypt(nonce, plaintext.encode(), aad.encode())
        return nonce + sealed

    def decrypt(self, payload: bytes, aad: str) -> str:
        """Open one field. A wrong key or row binding raises ``InvalidTag``."""
        if len(payload) <= 12:
            raise InvalidTag
        return self._aes.decrypt(payload[:12], payload[12:], aad.encode()).decode()
