"""Envelope encryption for datasource credentials (P1.3, ADR-009).

Design (see ADR-009 for the full rationale and rejected alternatives):
- KEK (master key) comes from env: APP_KEK_V1 (current) and optionally
  APP_KEK_V2 (during rotation). 32 bytes, base64.
- DEK is derived per workspace via HKDF-SHA256(KEK, salt=workspace_id,
  info=b"ai-data-pilot/credentials/v1") — a leaked blob from one workspace
  cannot be opened with another workspace's derivation.
- Sealed value format: enc:v1:<nonce-b64>:<ciphertext-b64> (AES-256-GCM,
  fresh 12-byte nonce on EVERY seal, AAD = "<ws_id>:<field_name>").
- Fail-closed: no KEK → MissingKekError (never plaintext, never a silent
  empty password). AAD/ciphertext mismatch → InvalidTag (decryption error).

Compatibility rule: a value that does not match ``enc:vN:`` is LEGACY
PLAINTEXT. Only the migration tool (scripts/encrypt_credentials.py) may
read it — to seal it; runtime reads of such a value raise DecryptionError
(fail-closed) — the migration must run first.
"""
from __future__ import annotations

import base64
import os
import re

# Literal v1 prefix (kept for callers that assert on it). For "is this a
# sealed blob of ANY version?" use is_sealed().
BLOB_PREFIX = "enc:v1:"
_SEALED_RE = re.compile(r"^enc:v\d+:")
HKDF_INFO = b"ai-data-pilot/credentials/v1"
FIELD_PASSWORD = "connection.password"


class MissingKekError(RuntimeError):
    """KEK is not configured — credentials cannot be opened or sealed.
    Fail-closed: the caller must surface an honest error, never plaintext."""


class DecryptionError(RuntimeError):
    """Blob is damaged, was sealed for another workspace/field (AAD
    mismatch) or with a different KEK."""


def is_sealed(blob: str) -> bool:
    """True if ``blob`` carries the sealed-value envelope of any version."""
    return bool(_SEALED_RE.match(blob or ""))


def _kek_bytes() -> bytes:
    """Current KEK (V2 during rotation) as raw bytes; fail-closed."""
    v2 = os.environ.get("APP_KEK_V2")
    v1 = os.environ.get("APP_KEK_V1")
    raw = v2 or v1
    if not raw:
        raise MissingKekError(
            "APP_KEK_V1 is not set: credential encryption is unavailable "
            "(fail-closed — plaintext fallback is disabled by design, ADR-009)"
        )
    try:
        kek = base64.b64decode(raw, validate=True)
    except Exception as e:  # noqa: BLE001
        raise MissingKekError(f"APP_KEK is not valid base64: {e}") from e
    if len(kek) != 32:
        raise MissingKekError(f"APP_KEK must be 32 bytes base64 (got {len(kek)})")
    return kek


def _kek_for_version(version: int) -> bytes:
    raw = os.environ.get(f"APP_KEK_V{version}")
    if not raw:
        raise MissingKekError(f"APP_KEK_V{version} is not set (needed for v{version} blobs)")
    try:
        kek = base64.b64decode(raw, validate=True)
    except Exception as e:  # noqa: BLE001 — a bad KEK is a config error, not a blob error
        raise MissingKekError(f"APP_KEK_V{version} is not valid base64: {e}") from e
    if len(kek) != 32:
        raise MissingKekError(f"APP_KEK_V{version} must be 32 bytes base64 (got {len(kek)})")
    return kek


def _dek(kek: bytes, workspace_id: str) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(
        algorithm=hashes.SHA256(), length=32, salt=workspace_id.encode("utf-8"),
        info=HKDF_INFO,
    ).derive(kek)


def seal_password(workspace_id: str, password: str, field: str = FIELD_PASSWORD) -> str:
    """Encrypt a password for <workspace_id, field>. Fresh nonce every call.
    The blob records which KEK generation sealed it (v1/v2/…)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    version = 2 if os.environ.get("APP_KEK_V2") else 1
    kek = _kek_for_version(version)
    dek = _dek(kek, workspace_id)
    nonce = os.urandom(12)
    aad = f"{workspace_id}:{field}".encode("utf-8")
    ct = AESGCM(dek).encrypt(nonce, password.encode("utf-8"), aad)
    return f"enc:v{version}:{base64.b64encode(nonce).decode()}:{base64.b64encode(ct).decode()}"


def open_password(workspace_id: str, blob: str, field: str = FIELD_PASSWORD) -> str:
    """Decrypt a sealed blob. Fail-closed on every failure mode:
    plaintext input, missing KEK for the blob's version, AAD mismatch."""
    if not is_sealed(blob):
        raise DecryptionError(
            "credential is not sealed (enc:vN:) — run scripts/encrypt_credentials.py "
            "first; runtime plaintext reads are disabled by design (ADR-009)"
        )
    try:
        _, version, nonce_b64, ct_b64 = blob.split(":", 3)
        version_n = int(version.removeprefix("v"))
        nonce = base64.b64decode(nonce_b64, validate=True)
        ct = base64.b64decode(ct_b64, validate=True)
    except Exception as e:  # noqa: BLE001 — malformed blob
        raise DecryptionError(f"malformed credential blob: {e}") from e
    kek = _kek_for_version(version_n)  # MissingKekError propagates as-is

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.exceptions import InvalidTag

    aad = f"{workspace_id}:{field}".encode("utf-8")
    try:
        return AESGCM(_dek(kek, workspace_id)).decrypt(nonce, ct, aad).decode("utf-8")
    except InvalidTag as e:
        raise DecryptionError(
            "credential decryption failed (wrong workspace, wrong field, "
            "or wrong KEK version)"
        ) from e


def generate_kek() -> str:
    """Helper for operators: print a fresh KEK (base64) to put in env."""
    return base64.b64encode(os.urandom(32)).decode()
