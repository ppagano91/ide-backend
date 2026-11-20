"""Local secret store tests. They do not open PostgreSQL or write a real key."""

import base64
from pathlib import Path

import pytest

from ide.modules.data_sources.secrets import (
    CredentialUnavailable,
    EnvSecretResolver,
    LocalEncryptedStore,
    MasterKeyInvalid,
    MasterKeyUnavailable,
    build_secret_store,
)

SECRET = "unit-test-secret"
OTHER = "replacement-secret"


def _key(seed: int = 7) -> bytes:
    return bytes((seed + index) % 256 for index in range(32))


def test_a_new_store_instance_reads_the_same_ciphertext(tmp_path: Path) -> None:
    store = LocalEncryptedStore(tmp_path, _key())
    reference = store.put(SECRET)
    assert reference.startswith("local:")
    assert SECRET.encode() not in next(tmp_path.glob("*.bin")).read_bytes()
    restarted = LocalEncryptedStore(tmp_path, _key())
    assert restarted.resolve(reference) == SECRET
    replaced = restarted.replace(reference, OTHER)
    assert replaced == reference
    assert LocalEncryptedStore(tmp_path, _key()).resolve(reference) == OTHER


def test_a_wrong_or_missing_master_key_does_not_invent_a_new_one(tmp_path: Path) -> None:
    reference = LocalEncryptedStore(tmp_path, _key()).put(SECRET)
    with pytest.raises(MasterKeyInvalid):
        LocalEncryptedStore(tmp_path, _key(9)).resolve(reference)
    closed = build_secret_store(None, str(tmp_path))
    with pytest.raises(MasterKeyUnavailable):
        closed.put(SECRET)
    assert list(tmp_path.glob("*.bin"))
    encoded = base64.urlsafe_b64encode(_key()).decode()
    opened = build_secret_store(encoded, str(tmp_path))
    assert opened.resolve(reference) == SECRET


def test_environment_references_keep_working_without_a_master_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POSTGIS_PASSWORD", SECRET)
    store = build_secret_store(None, None)
    assert store.resolve("env:POSTGIS_PASSWORD") == SECRET
    with pytest.raises(MasterKeyUnavailable):
        store.ensure_writable()
    EnvSecretResolver().delete("env:POSTGIS_PASSWORD")
    assert store.resolve("env:POSTGIS_PASSWORD") == SECRET
    store.delete("env:POSTGIS_PASSWORD")
    assert store.resolve("env:POSTGIS_PASSWORD") == SECRET
    with pytest.raises(CredentialUnavailable):
        store.resolve("env:MISSING_SECRET")
