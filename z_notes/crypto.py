"""
Secret card encryption (specs/v19.md §4.2–§4.4, NOTE-03, security checklist S1, S2, S8).

Envelope encryption, no cloud KMS:
- KEK (key-encryption key): 32 random bytes, one active at a time, ids like `k1`, `k2`. Only in the keys file named by
  `ZINWE_SECRET_KEKS_FILE` (`{"active": "k2", "keys": {"k1": {"b64": "…", "added": "…"}, …}}`), loaded once per
  process (per path) into memory. Never in the database, never in a backup.
- DEK (data key): 32 random bytes per company, made with the first card, stored only wrapped in `CompanyKey`:
  `0x01 ‖ nonce(12) ‖ AESGCM(KEK).encrypt(nonce, DEK, "zinwe.dek.v1|<owner id>|<version>|<kek_id>")`.
- Card: `SecretCard.blob = 0x01 ‖ nonce(12) ‖ AESGCM(DEK).encrypt(nonce, json, "zinwe.sc.v1|<owner id>|<note id>|<dek
  version>")`. A fresh random nonce per write (`os.urandom(12)`). The AAD binds a blob to its company and card: a
  blob copied to another row or company fails to open.

This module is the ONLY importer of AESGCM (S1; a test greps the tree). No unwrapped DEK is cached between calls.
Functions that hold plain values are `@sensitive_variables()`, and any failure while one is in scope is raised again
`from None` with a fixed message, so no value reaches a traceback, the journal or the staff Logs page.

No keys file (or a broken one): `available()` is False and every caller answers 503 `secrets_off`; nothing ever falls
back to plain text (fails closed).
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import secrets as _random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

logger = logging.getLogger("zinwe.notes.crypto")

FORMAT = b"\x01"
NONCE_BYTES = 12
KEY_BYTES = 32
KEK_ID = re.compile(r"^[a-z0-9]{1,8}$")
BATCH = 500
MAX_PLAIN_BYTES = 4096  # §4.1: the card's plaintext JSON


class SecretsOff(Exception):
    """No usable keys file: Secret cards are unavailable (503 `secrets_off`)."""


class SecretCryptoError(Exception):
    """A seal / open / wrap failed. Its message is fixed and never holds a value."""


class KeysFileError(Exception):
    """The keys file is missing, unreadable or malformed (the message names the problem, never a key)."""


@dataclass(frozen=True)
class KeyRing:
    active: str
    keys: dict[str, bytes] = field(repr=False)

    def __repr__(self) -> str:  # never a key
        return f"KeyRing(active={self.active!r}, ids={sorted(self.keys)!r})"


_rings: dict[str, KeyRing] = {}


def keys_path() -> str:
    return str(getattr(settings, "ZINWE_SECRET_KEKS_FILE", "") or "")


@sensitive_variables()
def parse_keys(text: str) -> KeyRing:
    """The keys file's JSON -> KeyRing; KeysFileError (without any key in the message) when malformed."""
    try:
        raw = json.loads(text)
    except ValueError:
        raise KeysFileError("The keys file is not valid JSON.") from None
    if not isinstance(raw, dict) or not isinstance(raw.get("keys"), dict) or not isinstance(raw.get("active"), str):
        raise KeysFileError("The keys file needs \"active\" and \"keys\".")
    keys: dict[str, bytes] = {}
    for kid, entry in raw["keys"].items():
        if not isinstance(kid, str) or not KEK_ID.match(kid):
            raise KeysFileError("A key id in the keys file is not like k1, k2 ….")
        b64 = entry.get("b64") if isinstance(entry, dict) else None
        try:
            key = base64.b64decode(b64 or "", validate=True)
        except (ValueError, TypeError):
            raise KeysFileError(f"Key {kid} is not base64.") from None
        if len(key) != KEY_BYTES:
            raise KeysFileError(f"Key {kid} is not {KEY_BYTES} bytes.")
        keys[kid] = key
    if raw["active"] not in keys:
        raise KeysFileError("The active key is not in the keys file.")
    return KeyRing(raw["active"], keys)


def read_keys(path: str) -> KeyRing:
    if not path:
        raise KeysFileError("ZINWE_SECRET_KEKS_FILE is not set.")
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        raise KeysFileError("The keys file can't be read.") from None
    return parse_keys(text)


def keyring() -> KeyRing:
    """The loaded keys (once per process and path). SecretsOff when there is no usable keys file."""
    path = keys_path()
    ring = _rings.get(path)
    if ring is not None:
        return ring
    try:
        ring = read_keys(path)
    except KeysFileError as exc:
        logger.warning("Secret cards are off: %s", exc)
        raise SecretsOff(str(exc)) from None
    _rings[path] = ring
    return ring


def available() -> bool:
    try:
        keyring()
    except SecretsOff:
        return False
    return True


def reset() -> None:
    """Forget the loaded keys (tests; commands that just changed the file)."""
    _rings.clear()


@sensitive_variables()
def new_keys_json(kid: str = "k1") -> str:
    """A new keys file with one fresh key (`secret_keys init-dev`)."""
    key = base64.b64encode(_random.token_bytes(KEY_BYTES)).decode("ascii")
    return json.dumps({"active": kid, "keys": {kid: {"b64": key, "added": timezone.localdate().isoformat()}}},
                      indent=2) + "\n"


# --- the two envelope layers ---------------------------------------------------------------------------------------


def dek_aad(owner_id: int, version: int, kek_id: str) -> bytes:
    return f"zinwe.dek.v1|{owner_id}|{version}|{kek_id}".encode("ascii")


def card_aad(owner_id: int, note_id: int, dek_version: int) -> bytes:
    return f"zinwe.sc.v1|{owner_id}|{note_id}|{dek_version}".encode("ascii")


def _seal_bytes(key: bytes, plain: bytes, aad: bytes) -> bytes:
    nonce = os.urandom(NONCE_BYTES)  # never a counter, never reused (S1)
    return FORMAT + nonce + AESGCM(key).encrypt(nonce, plain, aad)


def _open_bytes(key: bytes, sealed: bytes, aad: bytes) -> bytes:
    if not sealed or sealed[:1] != FORMAT or len(sealed) < 1 + NONCE_BYTES + 16:
        raise ValueError("bad format")
    return AESGCM(key).decrypt(sealed[1:1 + NONCE_BYTES], sealed[1 + NONCE_BYTES:], aad)


@sensitive_variables()
def _wrap(ring: KeyRing, kid: str, owner_id: int, version: int, dek: bytes) -> bytes:
    try:
        return _seal_bytes(ring.keys[kid], dek, dek_aad(owner_id, version, kid))
    except Exception:  # noqa: BLE001
        raise SecretCryptoError("A Secret card key could not be locked.") from None


@sensitive_variables()
def unwrap(ck: Any, ring: KeyRing | None = None) -> bytes:
    """The plain DEK of a CompanyKey row (never cached)."""
    ring = ring or keyring()
    if ck.retired_at is not None or not ck.wrapped:
        raise SecretCryptoError("That Secret card key was retired.")
    if ck.kek_id not in ring.keys:
        raise SecretCryptoError("The key that locks this company's Secret cards is not loaded.")
    try:
        return _open_bytes(ring.keys[ck.kek_id], bytes(ck.wrapped), dek_aad(ck.owner_id, ck.version, ck.kek_id))
    except Exception:  # noqa: BLE001
        raise SecretCryptoError("A Secret card key could not be opened.") from None


def active_key(owner_id: int) -> Any | None:
    from .models import CompanyKey

    return (CompanyKey.objects.filter(owner_id=owner_id, retired_at__isnull=True)
            .order_by("-version").first())


@sensitive_variables()
def _new_company_key(owner_id: int, version: int, ring: KeyRing) -> Any:
    from .models import CompanyKey

    dek = _random.token_bytes(KEY_BYTES)
    wrapped = _wrap(ring, ring.active, owner_id, version, dek)
    with transaction.atomic():
        return CompanyKey.objects.create(owner_id=owner_id, version=version, kek_id=ring.active, wrapped=wrapped)


def ensure_company_key(owner_id: int) -> Any:
    """The company's active DEK row, made with the first card (lazily). Two first cards at once: one wins the
    (owner, version) unique constraint, the other reads it."""
    ring = keyring()
    current = active_key(owner_id)
    if current is not None:
        return current
    from .models import CompanyKey

    last = CompanyKey.objects.filter(owner_id=owner_id).order_by("-version").values_list("version", flat=True).first()
    try:
        return _new_company_key(owner_id, (last or 0) + 1, ring)
    except IntegrityError:
        found = active_key(owner_id)
        if found is None:
            raise
        return found


def sealing_key(owner_id: int) -> Any:
    """The company's active DEK row, LOCKED (`select_for_update`) until the caller's transaction ends, and checked
    live under that lock. A rotation retires old versions only while holding the same row locks (`_retire_old`), so
    a card sealed here either commits before the retirement looks for stragglers (and is re-sealed by it) or waits
    and then picks the new version: no card is ever left on a retired, emptied key (S8). Callers run inside
    `transaction.atomic()` (create, PUT secret)."""
    from .models import CompanyKey

    for _ in range(5):
        ck = ensure_company_key(owner_id)
        with transaction.atomic():  # a savepoint inside the caller's transaction: the row lock lasts until it ends
            locked = CompanyKey.objects.select_for_update().filter(pk=ck.pk, retired_at__isnull=True).first()
        if locked is not None:
            return locked
    raise SecretCryptoError("The Secret card key is being changed. Try again.")


@sensitive_variables("fields", "plain", "dek")
def seal(card: Any, fields: dict[str, str], ck: Any | None = None) -> None:
    """Encrypt `fields` into `card.blob` under the company's active DEK (locked, `sealing_key`) or `ck`; sets
    `card.dek`. The card's note must be saved (its id is in the AAD). Never logs or raises with a value."""
    ring = keyring()
    owner_id = card.note.owner_id
    ck = ck or sealing_key(owner_id)
    try:
        plain = json.dumps(fields, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    except Exception:  # noqa: BLE001
        raise SecretCryptoError("A Secret card could not be locked.") from None
    if len(plain) > MAX_PLAIN_BYTES:
        raise SecretCryptoError("A Secret card holds at most 4 KB.")
    dek = unwrap(ck, ring)
    try:
        card.blob = _seal_bytes(dek, plain, card_aad(owner_id, card.note_id, ck.version))
    except Exception:  # noqa: BLE001
        raise SecretCryptoError("A Secret card could not be locked.") from None
    card.dek = ck


@sensitive_variables("plain", "dek")
def open_card(card: Any) -> dict[str, str]:
    """The card's plain fields (only for the reveal route and the rotation command)."""
    if card.blob is None or not bytes(card.blob):
        raise SecretCryptoError("This Secret card was deleted.")
    ring = keyring()
    ck = card.dek
    dek = unwrap(ck, ring)
    try:
        plain = _open_bytes(dek, bytes(card.blob), card_aad(card.note.owner_id, card.note_id, ck.version))
        out = json.loads(plain.decode("utf-8"))
    except Exception:  # noqa: BLE001
        raise SecretCryptoError("A Secret card could not be opened.") from None
    if not isinstance(out, dict):
        raise SecretCryptoError("A Secret card could not be opened.")
    return out


# --- rotation (§4.4) -----------------------------------------------------------------------------------------------


@dataclass
class RotationResult:
    companies: int = 0
    keys: int = 0
    cards: int = 0
    skipped: int = 0

    def summary(self) -> str:
        return (f"{self.companies} company(ies), {self.keys} key(s) re-wrapped or made, {self.cards} card(s) re-sealed, "
                f"{self.skipped} already done")


@sensitive_variables("dek")
def rewrap(to_kid: str, batch: int = BATCH) -> RotationResult:
    """Re-wrap every live CompanyKey under KEK `to_kid` (must be in the keys file). Card blobs are untouched.
    Batches of `batch`, each key in its own transaction, idempotent (keys already on `to_kid` are skipped)."""
    from .models import CompanyKey

    ring = keyring()
    if to_kid not in ring.keys:
        raise KeysFileError(f"Key {to_kid} is not in the keys file.")
    out = RotationResult()
    last_id = 0
    while True:
        ids = list(CompanyKey.objects.filter(pk__gt=last_id, retired_at__isnull=True)
                   .order_by("pk").values_list("pk", flat=True)[:batch])
        if not ids:
            return out
        last_id = ids[-1]
        for pk in ids:
            with transaction.atomic():
                ck = CompanyKey.objects.select_for_update().get(pk=pk)
                if ck.kek_id == to_kid or ck.retired_at is not None:
                    out.skipped += 1
                    continue
                dek = unwrap(ck, ring)
                ck.wrapped = _wrap(ring, to_kid, ck.owner_id, ck.version, dek)
                ck.kek_id = to_kid
                ck.save(update_fields=["wrapped", "kek_id"])
                out.keys += 1


def rotate_dek(owner_id: int, batch: int = BATCH) -> RotationResult:
    """
    New DEK for one company: a new CompanyKey version, every card re-sealed under it (each card in its own
    transaction under `select_for_update`), then the old versions retired with their wrapped bytes emptied.
    Idempotent after a crash: when older live versions are still there, the newest is kept and the run finishes the
    move instead of making another version.
    """
    from .models import CompanyKey, SecretCard

    ring = keyring()
    out = RotationResult(companies=1)
    live = list(CompanyKey.objects.filter(owner_id=owner_id, retired_at__isnull=True).order_by("-version"))
    if not live:
        return out  # no card was ever made
    if len(live) == 1:
        last = CompanyKey.objects.filter(owner_id=owner_id).order_by("-version").values_list("version", flat=True)[0]
        target = _new_company_key(owner_id, last + 1, ring)
        out.keys += 1
    else:
        target = live[0]
    last_pk = 0
    while True:
        pks = list(SecretCard.objects.filter(note__owner_id=owner_id, pk__gt=last_pk)
                   .exclude(dek=target).order_by("pk").values_list("pk", flat=True)[:batch])
        if not pks:
            break
        last_pk = pks[-1]
        for pk in pks:
            _reseal_one(pk, target, out)
    _retire_old(owner_id, target, out)
    return out


RETIRE_TRIES = 20


def cards_on(key_ids: list[int]) -> list[int]:
    """Cards still pointing at these key versions (wiped ones too: they follow the move)."""
    from .models import SecretCard

    return list(SecretCard.objects.filter(dek_id__in=key_ids).order_by("pk").values_list("pk", flat=True))


def _retire_old(owner_id: int, target: Any, out: RotationResult) -> None:
    """
    Retire every older live version, race-free (S8). Under row locks on those versions (the same locks
    `sealing_key` takes while a card is sealed), look again for cards on them: a create that picked an old version
    before `target` existed has either committed by now (found here) or waits on the lock and then sees it retired.
    Stragglers are re-sealed OUTSIDE the lock (a card lock is never taken while key locks are held, so no deadlock
    with a PUT that holds its card and waits for a key) and the check runs again, until none is left.
    """
    from .models import CompanyKey

    for _ in range(RETIRE_TRIES):
        with transaction.atomic():
            old = list(CompanyKey.objects.select_for_update().filter(owner_id=owner_id, retired_at__isnull=True)
                       .exclude(pk=target.pk).order_by("pk").values_list("pk", flat=True))
            if not old:
                return
            stray = cards_on(old)
            if not stray:
                CompanyKey.objects.filter(pk__in=old).update(retired_at=timezone.now(), wrapped=b"")
                return
        for pk in stray:
            _reseal_one(pk, target, out)
    raise SecretCryptoError("Old Secret card keys are still in use. Run rotate-dek again.")


@sensitive_variables("fields")
def _reseal_one(pk: int, target: Any, out: RotationResult) -> None:
    from .models import SecretCard

    with transaction.atomic():
        card = SecretCard.objects.select_for_update().select_related("note", "dek").get(pk=pk)
        if card.dek_id == target.pk:
            out.skipped += 1
            return
        if card.blob is None or not bytes(card.blob):  # wiped: nothing to re-seal, just point at the new key
            SecretCard.objects.filter(pk=pk).update(dek=target)
            out.skipped += 1
            return
        fields = open_card(card)
        seal(card, fields, ck=target)
        card.save(update_fields=["blob", "dek"])
        out.cards += 1


def owners_with_keys() -> Iterable[int]:
    from .models import CompanyKey

    return (CompanyKey.objects.filter(retired_at__isnull=True).order_by("owner_id")
            .values_list("owner_id", flat=True).distinct())
