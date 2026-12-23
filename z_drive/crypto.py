"""
Drive tokens at rest (v18 §3.4, DR3). The ONLY module that turns a token into ciphertext and back.

- AES-256-GCM (`cryptography`'s AESGCM), a fresh random 12-byte nonce on every write.
- Blob = `b"v1"` + key id length (1 byte) + key id (ASCII) + nonce (12) + ciphertext with its 16-byte tag.
- AAD binds the blob to its row and field: `zinwe.drive:conn:<owner id>:<field>` or
  `zinwe.drive:grant:<grant id>:<field>`, so a blob copied to another row or field fails to open.
- Keys: env `ZINWE_DRIVE_TOKEN_KEYS = "k2:<base64 32 bytes>,k1:<base64 32 bytes>"`. The first key writes; every key
  reads (picked by the id in the blob). Never the database, never `SECRET_KEY`, never the Secret card keys (v1.9 has
  its own module). A missing or malformed value = no keys = Drive off (fail closed, `config.drive_enabled`).
- Rotation: `manage.py rotate_drive_keys` re-encrypts every blob with the first key (`rotate()` here); then the lead
  drops the old key from the env.

Key material and plaintext never reach a log or an exception message.
"""
from __future__ import annotations

import base64
import binascii
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings

logger = logging.getLogger("zinwe.drive")

VERSION = b"v1"
NONCE_BYTES = 12
KEY_BYTES = 32
_KEY_ID = re.compile(r"^[A-Za-z0-9_-]{1,16}$")

# The encrypted fields, by row kind (AAD field names).
CONN_FIELDS = ("refresh_token", "access_token")
GRANT_FIELDS = ("verifier", "pending_refresh", "pending_access")


class CryptoError(Exception):
    """A blob that can't be opened here (unknown key id, wrong row / field, damaged), or no key to write with."""


@dataclass(frozen=True)
class Keys:
    """The parsed key ring: `order` = ids, writer first; `by_id` = id -> 32 raw bytes."""

    order: tuple[str, ...]
    by_id: dict[str, bytes]

    @property
    def writer(self) -> str:
        return self.order[0]


_cache: dict[str, Any] = {"raw": None, "keys": None}


def _parse(raw: str) -> Keys | None:
    order: list[str] = []
    by_id: dict[str, bytes] = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        key_id, sep, b64 = item.partition(":")
        key_id = key_id.strip()
        if not sep or not _KEY_ID.match(key_id) or key_id in by_id:
            return None
        try:
            secret = base64.b64decode(b64.strip(), validate=True)
        except (binascii.Error, ValueError):
            return None
        if len(secret) != KEY_BYTES:
            return None
        order.append(key_id)
        by_id[key_id] = secret
    if not order:
        return None
    return Keys(tuple(order), by_id)


def keys() -> Keys | None:
    """The key ring from `ZINWE_DRIVE_TOKEN_KEYS`, or None (unset or malformed: Drive is off, fail closed)."""
    raw = str(getattr(settings, "ZINWE_DRIVE_TOKEN_KEYS", "") or "")
    if _cache["raw"] == raw:
        return _cache["keys"]
    parsed = _parse(raw) if raw.strip() else None
    if raw.strip() and parsed is None:
        # Never the value: only that it is unusable.
        logger.error("drive: ZINWE_DRIVE_TOKEN_KEYS can't be read (want id:<base64 of 32 bytes>, comma separated); "
                     "Google Drive stays off")
    _cache["raw"], _cache["keys"] = raw, parsed
    return parsed


def writer_key_id() -> str:
    ring = keys()
    if ring is None:
        raise CryptoError("no Drive token key")
    return ring.writer


def conn_aad(owner_id: int, field: str) -> str:
    if field not in CONN_FIELDS:
        raise ValueError(f"unknown connection field {field!r}")
    return f"zinwe.drive:conn:{int(owner_id)}:{field}"


def grant_aad(grant_id: int, field: str) -> str:
    if field not in GRANT_FIELDS:
        raise ValueError(f"unknown grant field {field!r}")
    return f"zinwe.drive:grant:{int(grant_id)}:{field}"


def encrypt(plaintext: str, aad: str) -> bytes:
    """A blob written with the first (writer) key."""
    ring = keys()
    if ring is None:
        raise CryptoError("no Drive token key")
    key_id = ring.writer
    nonce = os.urandom(NONCE_BYTES)
    sealed = AESGCM(ring.by_id[key_id]).encrypt(nonce, plaintext.encode("utf-8"), aad.encode("utf-8"))
    kid = key_id.encode("ascii")
    return VERSION + bytes([len(kid)]) + kid + nonce + sealed


def key_id_of(blob: bytes | memoryview | None) -> str:
    """The key id inside a blob ("" when it isn't one of ours)."""
    data = bytes(blob or b"")
    if len(data) < 3 or data[:2] != VERSION:
        return ""
    size = data[2]
    kid = data[3:3 + size]
    try:
        text = kid.decode("ascii")
    except UnicodeDecodeError:
        return ""
    return text if _KEY_ID.match(text) and len(kid) == size else ""


def decrypt(blob: bytes | memoryview | None, aad: str) -> str:
    """The plaintext, or CryptoError (unknown key id, AAD of another row / field, damaged blob)."""
    data = bytes(blob or b"")
    key_id = key_id_of(data)
    if not key_id:
        raise CryptoError("not a Drive token blob")
    ring = keys()
    if ring is None or key_id not in ring.by_id:
        raise CryptoError("the key this blob was written with isn't configured")
    start = 3 + len(key_id)
    nonce, sealed = data[start:start + NONCE_BYTES], data[start + NONCE_BYTES:]
    if len(nonce) != NONCE_BYTES or len(sealed) < 16:
        raise CryptoError("damaged Drive token blob")
    try:
        plain = AESGCM(ring.by_id[key_id]).decrypt(nonce, sealed, aad.encode("utf-8"))
    except InvalidTag as exc:
        raise CryptoError("this blob doesn't belong to this row and field, or it was changed") from exc
    return plain.decode("utf-8")


def needs_rotation(blob: bytes | memoryview | None) -> bool:
    kid = key_id_of(blob)
    ring = keys()
    return bool(kid) and ring is not None and kid != ring.writer


# --- rotation (manage.py rotate_drive_keys) --------------------------------------------------------------------------


@dataclass
class RotateResult:
    connections: int = 0
    grants: int = 0
    blobs: int = 0
    failed: int = 0

    def summary(self) -> str:
        return (f"re-encrypted {self.blobs} blob(s) on {self.connections} connection(s) and {self.grants} grant(s); "
                f"{self.failed} could not be read")


def _rotate_row(row: Any, fields: dict[str, str]) -> tuple[bool, int, int]:
    """Re-encrypt this row's blobs (`model field -> AAD`) with the writer key. (changed, blobs, failed)."""
    changed, blobs, failed = False, 0, 0
    for name, aad in fields.items():
        blob = getattr(row, name)
        if not blob or not key_id_of(blob) or not needs_rotation(blob):
            continue
        try:
            plain = decrypt(blob, aad)
        except CryptoError:
            failed += 1
            continue
        setattr(row, name, encrypt(plain, aad))
        changed, blobs = True, blobs + 1
    return changed, blobs, failed


def rotate() -> RotateResult:
    """Every blob not written with the first key is re-encrypted with it, row by row under a row lock."""
    from django.db import transaction

    from .models import DriveConnection, DriveGrant

    if keys() is None:
        raise CryptoError("no Drive token key")
    result = RotateResult()
    for pk in list(DriveConnection.objects.values_list("pk", flat=True)):
        with transaction.atomic():
            row = DriveConnection.objects.select_for_update().filter(pk=pk).first()
            if row is None:
                continue
            changed, blobs, failed = _rotate_row(row, {
                "refresh_token_enc": conn_aad(row.pk, "refresh_token"),
                "access_token_enc": conn_aad(row.pk, "access_token"),
            })
            result.blobs, result.failed = result.blobs + blobs, result.failed + failed
            if changed:
                if not failed:
                    row.key_id = writer_key_id()
                row.save(update_fields=["refresh_token_enc", "access_token_enc", "key_id", "updated_at"])
                result.connections += 1
    for pk in list(DriveGrant.objects.values_list("pk", flat=True)):
        with transaction.atomic():
            row = DriveGrant.objects.select_for_update().filter(pk=pk).first()
            if row is None:
                continue
            changed, blobs, failed = _rotate_row(row, {
                "verifier_enc": grant_aad(row.pk, "verifier"),
                "pending_refresh_enc": grant_aad(row.pk, "pending_refresh"),
                "pending_access_enc": grant_aad(row.pk, "pending_access"),
            })
            result.blobs, result.failed = result.blobs + blobs, result.failed + failed
            if changed:
                row.save(update_fields=["verifier_enc", "pending_refresh_enc", "pending_access_enc"])
                result.grants += 1
    return result
