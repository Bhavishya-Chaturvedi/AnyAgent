"""Encrypted credential storage.

Envelope encryption with AES-256-GCM:

    root key (KEK, from configuration)
       └─ wraps ─► data key (DEK, random 256-bit, one per credential)
                      └─ encrypts ─► the secret

Encrypting directly under the root would be simpler and worse:

* **Rotation would be unaffordable.** Rotating the root would mean decrypting and
  re-encrypting every stored secret. Here it re-wraps a handful of 32-byte keys,
  so rotation is cheap enough to actually happen.
* **One leaked key would expose everything.** A leaked DEK exposes exactly one
  credential.
* **An interrupted rotation would corrupt.** ``key_version`` per row means a
  half-finished pass leaves a coherent mixture, and re-running completes it.

GCM is authenticated, so tampered ciphertext fails to decrypt rather than
yielding attacker-chosen plaintext. The org id is bound in as associated data:
a row copied between tenants will not decrypt, so a database-level mix-up cannot
silently hand one tenant another's token.
"""

from __future__ import annotations

import base64
import hashlib
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID  # noqa: TC003 — dataclass field evaluated at runtime

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr
from sqlalchemy import text

from anyagent.core.errors import ConfigurationError, CredentialError
from anyagent.core.ids import uuid7
from anyagent.observability import get_logger

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

log = get_logger("anyagent.persistence.vault")

#: AES-GCM nonces must never repeat under the same key. 96 bits is the standard
#: width and is safe with random generation at any volume this system will see.
NONCE_BYTES = 12
KEY_BYTES = 32


@dataclass(frozen=True, slots=True)
class CredentialRecord:
    """Non-secret metadata. Safe to log, list and return over the API."""

    id: UUID
    org_id: UUID
    plugin: str
    account_ref: str
    scopes: list[str]
    key_version: int
    created_at: datetime
    verified_at: datetime | None
    last_used_at: datetime | None
    verification_error: str | None

    @property
    def verified(self) -> bool:
        return self.verified_at is not None


def _derive_kek(root: str) -> bytes:
    """Derive a 256-bit key from the configured root secret.

    The root arrives as a URL-safe token of arbitrary length, and AES needs
    exactly 32 bytes. SHA-256 is used as a fixed-length digest of an already
    high-entropy secret — not as a password KDF. If the root ever becomes
    user-chosen rather than generated, this must become Argon2id or scrypt,
    because SHA-256 over a guessable input is brute-forceable.
    """
    if len(root) < 32:
        raise ConfigurationError(
            "credential_encryption_key must be at least 32 characters; generate one "
            "with: python -c 'import secrets; print(secrets.token_urlsafe(48))'"
        )
    return hashlib.sha256(root.encode()).digest()


class CredentialVault:
    """Stores and retrieves third-party credentials, encrypted at rest."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        root_key: SecretStr,
        key_version: int = 1,
    ) -> None:
        self._sessions = session_factory
        self._kek = _derive_kek(root_key.get_secret_value())
        self._version = key_version

    # ------------------------------------------------------------------ #
    # Crypto
    # ------------------------------------------------------------------ #

    def _seal(self, secret: str, org_id: UUID) -> dict[str, Any]:
        """Encrypt a secret under a fresh data key."""
        dek = os.urandom(KEY_BYTES)
        dek_nonce = os.urandom(NONCE_BYTES)
        nonce = os.urandom(NONCE_BYTES)
        aad = str(org_id).encode()

        return {
            # The org id is authenticated, not encrypted: moving this row to
            # another tenant makes it undecryptable rather than usable.
            "ciphertext": AESGCM(dek).encrypt(nonce, secret.encode(), aad),
            "nonce": nonce,
            "wrapped_dek": AESGCM(self._kek).encrypt(dek_nonce, dek, aad),
            "dek_nonce": dek_nonce,
            "key_version": self._version,
        }

    def _open(self, row: Any, org_id: UUID) -> str:
        """Decrypt a stored secret."""
        aad = str(org_id).encode()
        try:
            dek = AESGCM(self._kek).decrypt(bytes(row.dek_nonce), bytes(row.wrapped_dek), aad)
            plaintext = AESGCM(dek).decrypt(bytes(row.nonce), bytes(row.ciphertext), aad)
        except Exception as exc:
            # Deliberately undifferentiated. Wrong key, tampered ciphertext and
            # wrong tenant are all "this did not decrypt"; saying which would
            # tell an attacker how close they are.
            raise CredentialError(
                f"could not decrypt credential for {row.plugin!r}; the encryption key "
                f"may have changed or the record may have been tampered with",
                subject=row.plugin,
            ) from exc
        return plaintext.decode()

    # ------------------------------------------------------------------ #
    # Storage
    # ------------------------------------------------------------------ #

    async def put(
        self,
        *,
        org_id: UUID,
        plugin: str,
        secret: SecretStr,
        account_ref: str = "",
        scopes: list[str] | None = None,
    ) -> UUID:
        """Store a credential, replacing any existing one for the same account."""
        sealed = self._seal(secret.get_secret_value(), org_id)
        credential_id = uuid7()

        async with self._sessions() as session, session.begin():
            await session.execute(
                text("""
                    INSERT INTO credentials
                        (id, org_id, plugin, account_ref, ciphertext, nonce,
                         wrapped_dek, dek_nonce, key_version, scopes, created_at, updated_at)
                    VALUES (:id, :org_id, :plugin, :account_ref, :ciphertext, :nonce,
                            :wrapped_dek, :dek_nonce, :key_version, :scopes, now(), now())
                    ON CONFLICT (org_id, plugin, account_ref) DO UPDATE SET
                        ciphertext = :ciphertext, nonce = :nonce,
                        wrapped_dek = :wrapped_dek, dek_nonce = :dek_nonce,
                        key_version = :key_version, scopes = :scopes,
                        -- Re-connecting invalidates any previous verification:
                        -- the new secret has not been proven to work yet.
                        verified_at = NULL, verification_error = NULL, updated_at = now()
                """),
                {
                    "id": credential_id,
                    "org_id": org_id,
                    "plugin": plugin,
                    "account_ref": account_ref,
                    "scopes": scopes or [],
                    **sealed,
                },
            )
        log.info("credential_stored", plugin=plugin, account=account_ref or "default")
        return credential_id

    async def get(self, *, org_id: UUID, plugin: str) -> SecretStr:
        """Return a usable secret, or raise.

        Returns ``SecretStr`` so the value cannot reach a log line, a traceback
        or an event payload by accident.
        """
        async with self._sessions() as session, session.begin():
            row = (
                await session.execute(
                    text("""
                        SELECT plugin, ciphertext, nonce, wrapped_dek, dek_nonce
                        FROM credentials
                        WHERE org_id = :org_id AND plugin = :plugin AND revoked = false
                        ORDER BY created_at DESC LIMIT 1
                    """),
                    {"org_id": org_id, "plugin": plugin},
                )
            ).one_or_none()

            if row is None:
                raise CredentialError(f"no credential stored for {plugin!r}", subject=plugin)

            await session.execute(
                text("""
                    UPDATE credentials SET last_used_at = now()
                    WHERE org_id = :org_id AND plugin = :plugin AND revoked = false
                """),
                {"org_id": org_id, "plugin": plugin},
            )

        return SecretStr(self._open(row, org_id))

    async def list_for(self, org_id: UUID) -> list[CredentialRecord]:
        """Metadata for every credential. Never returns a secret."""
        async with self._sessions() as session:
            rows = (
                (
                    await session.execute(
                        text("""
                            SELECT id, org_id, plugin, account_ref, scopes, key_version,
                                   created_at, verified_at, last_used_at, verification_error
                            FROM credentials WHERE org_id = :org_id AND revoked = false
                            ORDER BY plugin
                        """),
                        {"org_id": org_id},
                    )
                )
                .mappings()
                .all()
            )
        return [CredentialRecord(**dict(row)) for row in rows]

    async def mark_verified(self, *, org_id: UUID, plugin: str, error: str | None = None) -> None:
        """Record the outcome of a live probe.

        A credential is only ``verified`` once a real read-only call has
        succeeded with it. Holding a token is not evidence it works, and a
        dashboard that conflates the two will report a revoked token as healthy.
        """
        async with self._sessions() as session, session.begin():
            await session.execute(
                text("""
                    UPDATE credentials
                    SET verified_at = CASE WHEN :error IS NULL THEN now() ELSE NULL END,
                        verification_error = :error, updated_at = now()
                    WHERE org_id = :org_id AND plugin = :plugin AND revoked = false
                """),
                {"org_id": org_id, "plugin": plugin, "error": error},
            )

    async def revoke(self, *, org_id: UUID, plugin: str) -> bool:
        """Revoke locally. Returns whether anything was revoked.

        Upstream revocation is the caller's job where the provider supports it —
        local-only revocation leaves a live token that everyone believes is gone,
        which is worse than not revoking at all.
        """
        async with self._sessions() as session, session.begin():
            revoked = (
                await session.execute(
                    text("""
                        UPDATE credentials SET revoked = true, updated_at = now()
                        WHERE org_id = :org_id AND plugin = :plugin AND revoked = false
                        RETURNING id
                    """),
                    {"org_id": org_id, "plugin": plugin},
                )
            ).one_or_none()
        if revoked:
            log.info("credential_revoked", plugin=plugin)
        return revoked is not None

    async def rotate_root_key(self, *, new_root: SecretStr, new_version: int) -> int:
        """Re-wrap every data key under a new root. Returns the count.

        Resumable by construction: each row is re-wrapped in its own transaction
        and stamped with the new version, so an interrupted pass leaves a
        coherent mixture and re-running finishes the job. Secrets are never
        re-encrypted — only the 32-byte data keys are.
        """
        new_kek = _derive_kek(new_root.get_secret_value())
        rotated = 0

        async with self._sessions() as session:
            rows = (
                (
                    await session.execute(
                        text("""
                            SELECT id, org_id, wrapped_dek, dek_nonce
                            FROM credentials WHERE key_version < :version AND revoked = false
                        """),
                        {"version": new_version},
                    )
                )
                .mappings()
                .all()
            )

        for row in rows:
            aad = str(row["org_id"]).encode()
            try:
                dek = AESGCM(self._kek).decrypt(
                    bytes(row["dek_nonce"]), bytes(row["wrapped_dek"]), aad
                )
            except Exception as exc:
                log.error("rotation_failed_for_row", credential_id=str(row["id"]), exc_info=exc)
                continue

            nonce = os.urandom(NONCE_BYTES)
            async with self._sessions() as session, session.begin():
                await session.execute(
                    text("""
                        UPDATE credentials
                        SET wrapped_dek = :wrapped, dek_nonce = :nonce,
                            key_version = :version, updated_at = now()
                        WHERE id = :id
                    """),
                    {
                        "id": row["id"],
                        "wrapped": AESGCM(new_kek).encrypt(nonce, dek, aad),
                        "nonce": nonce,
                        "version": new_version,
                    },
                )
            rotated += 1

        log.info("root_key_rotated", credentials=rotated, version=new_version)
        return rotated


def fingerprint(secret: str) -> str:
    """A short, non-reversible identifier for a secret.

    Lets the UI show *which* token is stored ("ends …a91f") so a user can tell two
    apart, without the value ever leaving the server.
    """
    digest = hashlib.sha256(secret.encode()).digest()
    return base64.urlsafe_b64encode(digest)[:8].decode()


__all__ = ["UTC", "CredentialRecord", "CredentialVault", "fingerprint"]
