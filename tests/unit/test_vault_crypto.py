"""Envelope encryption properties.

These test the cryptographic behaviour without a database, because the properties
that matter are properties of the construction, not of the storage. A credential
store that round-trips correctly but accepts tampered ciphertext, or decrypts a
row copied from another tenant, is broken in ways a happy-path test never sees.
"""

from __future__ import annotations

import os
import secrets
from uuid import uuid4

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from anyagent.core.errors import ConfigurationError
from anyagent.persistence.vault import KEY_BYTES, NONCE_BYTES, _derive_kek, fingerprint

pytestmark = pytest.mark.unit

SECRET = "xoxb-a-real-looking-slack-token-0123456789"


def _root() -> str:
    return secrets.token_urlsafe(48)


def _seal(secret: str, org: object, kek: bytes) -> dict[str, bytes]:
    """Mirror of the vault's sealing, so the properties can be tested directly."""
    dek = os.urandom(KEY_BYTES)
    dek_nonce = os.urandom(NONCE_BYTES)
    nonce = os.urandom(NONCE_BYTES)
    aad = str(org).encode()
    return {
        "ciphertext": AESGCM(dek).encrypt(nonce, secret.encode(), aad),
        "nonce": nonce,
        "wrapped_dek": AESGCM(kek).encrypt(dek_nonce, dek, aad),
        "dek_nonce": dek_nonce,
    }


def _open(sealed: dict[str, bytes], org: object, kek: bytes) -> str:
    aad = str(org).encode()
    dek = AESGCM(kek).decrypt(sealed["dek_nonce"], sealed["wrapped_dek"], aad)
    return AESGCM(dek).decrypt(sealed["nonce"], sealed["ciphertext"], aad).decode()


# --------------------------------------------------------------------------- #
# Correctness
# --------------------------------------------------------------------------- #


def test_secret_round_trips() -> None:
    kek = _derive_kek(_root())
    org = uuid4()
    assert _open(_seal(SECRET, org, kek), org, kek) == SECRET


def test_ciphertext_does_not_contain_the_plaintext() -> None:
    """Obvious, and worth asserting: an encoding bug that stored the secret
    verbatim would still round-trip."""
    kek = _derive_kek(_root())
    org = uuid4()
    sealed = _seal(SECRET, org, kek)
    assert SECRET.encode() not in sealed["ciphertext"]
    assert SECRET.encode() not in sealed["wrapped_dek"]


def test_each_credential_gets_a_distinct_data_key() -> None:
    """Per-credential keys are what bound the blast radius of a leaked key."""
    kek = _derive_kek(_root())
    org = uuid4()
    wrapped = {_seal(SECRET, org, kek)["wrapped_dek"] for _ in range(50)}
    assert len(wrapped) == 50


def test_nonces_never_repeat() -> None:
    """A repeated GCM nonce under the same key is catastrophic — it leaks the
    XOR of two plaintexts and lets forgeries be constructed."""
    kek = _derive_kek(_root())
    org = uuid4()
    nonces = {_seal(SECRET, org, kek)["nonce"] for _ in range(1000)}
    assert len(nonces) == 1000


# --------------------------------------------------------------------------- #
# Attacks that must fail
# --------------------------------------------------------------------------- #


def test_a_row_copied_to_another_tenant_does_not_decrypt() -> None:
    """The org id is authenticated, so a database-level mix-up cannot hand one
    tenant another's token."""
    kek = _derive_kek(_root())
    owner, attacker = uuid4(), uuid4()
    sealed = _seal(SECRET, owner, kek)
    with pytest.raises(InvalidTag):
        _open(sealed, attacker, kek)


def test_tampered_ciphertext_is_rejected() -> None:
    """GCM is authenticated: a flipped bit fails rather than yielding
    attacker-influenced plaintext."""
    kek = _derive_kek(_root())
    org = uuid4()
    sealed = _seal(SECRET, org, kek)
    corrupted = bytearray(sealed["ciphertext"])
    corrupted[0] ^= 0x01
    sealed["ciphertext"] = bytes(corrupted)
    with pytest.raises(InvalidTag):
        _open(sealed, org, kek)


def test_tampered_wrapped_key_is_rejected() -> None:
    kek = _derive_kek(_root())
    org = uuid4()
    sealed = _seal(SECRET, org, kek)
    corrupted = bytearray(sealed["wrapped_dek"])
    corrupted[-1] ^= 0x01
    sealed["wrapped_dek"] = bytes(corrupted)
    with pytest.raises(InvalidTag):
        _open(sealed, org, kek)


def test_a_different_root_key_cannot_open_anything() -> None:
    org = uuid4()
    sealed = _seal(SECRET, org, _derive_kek(_root()))
    with pytest.raises(InvalidTag):
        _open(sealed, org, _derive_kek(_root()))


# --------------------------------------------------------------------------- #
# Rotation
# --------------------------------------------------------------------------- #


def test_rotation_rewraps_without_touching_the_secret() -> None:
    """Rotation re-wraps 32-byte data keys, never re-encrypts secrets. That is
    what makes it cheap enough to actually run."""
    old_root, new_root = _root(), _root()
    old_kek, new_kek = _derive_kek(old_root), _derive_kek(new_root)
    org = uuid4()
    sealed = _seal(SECRET, org, old_kek)
    aad = str(org).encode()
    original_ciphertext = sealed["ciphertext"]

    dek = AESGCM(old_kek).decrypt(sealed["dek_nonce"], sealed["wrapped_dek"], aad)
    new_nonce = os.urandom(NONCE_BYTES)
    sealed["wrapped_dek"] = AESGCM(new_kek).encrypt(new_nonce, dek, aad)
    sealed["dek_nonce"] = new_nonce

    assert sealed["ciphertext"] == original_ciphertext, "the secret was re-encrypted"
    assert _open(sealed, org, new_kek) == SECRET
    with pytest.raises(InvalidTag):
        _open(sealed, org, old_kek)


# --------------------------------------------------------------------------- #
# Key derivation and fingerprints
# --------------------------------------------------------------------------- #


def test_root_key_must_be_long_enough() -> None:
    """SHA-256 is a digest here, not a password KDF — a short root would be
    brute-forceable, so it is refused at construction."""
    with pytest.raises(ConfigurationError, match="at least 32 characters"):
        _derive_kek("too-short")


def test_derivation_is_deterministic_and_correctly_sized() -> None:
    root = _root()
    assert _derive_kek(root) == _derive_kek(root)
    assert len(_derive_kek(root)) == KEY_BYTES


def test_fingerprint_identifies_without_revealing() -> None:
    """Lets the UI show which token is stored without the value leaving the server."""
    assert fingerprint(SECRET) == fingerprint(SECRET)
    assert fingerprint(SECRET) != fingerprint(SECRET + "x")
    assert SECRET[:8] not in fingerprint(SECRET)
    assert len(fingerprint(SECRET)) == 8
