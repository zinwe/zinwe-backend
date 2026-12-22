"""
Secret cards: create, change, reveal with its log, auto-delete (specs/v19.md §4.1, §4.5–§4.8; NOTE-03, BE-08).

The values never leave `reveal()` (§4.8 never-list): not in NoteJSON, live events, pushes, emails, the owner feed,
search, logs, Django admin or staff routes. Every reveal writes a `SecretReveal` row in the same transaction as the
decrypt; no row -> no answer. Functions that hold plain values are `@sensitive_variables()`; validation messages
name a field, never a value.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from django.db import transaction
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from . import crypto, events
from .access import is_creator
from .models import Note, SecretCard, SecretReveal
from .render import SECRET_FIELDS, secret_expired
from .services import NO_EXTENSION_SECRET, NoteForbidden, NoteGone, NoteRefused, get_note, one_of
from .viewer import Viewer

EXPIRES = {"1h": timedelta(hours=1), "1d": timedelta(days=1), "7d": timedelta(days=7), "30d": timedelta(days=30)}
UNLOCKS = {"biometric", "device_pin", "none"}
PURPOSES = {"show", "copy"}
VALUE_MAX = 2000
HIDE_AFTER_S = 30
CLEAR_CLIPBOARD_AFTER_S = 30
LOG_MAX = 200
CARD_TOMBSTONE_KEEP = timedelta(days=90)   # §4.5: the creator can still read "who looked" after a delete
REVEAL_KEEP = timedelta(days=365)           # §4.5: reveal rows kept 1 year
SECURITY_CODE_NAMES = {"cvv", "cvc", "cvv2", "cvc2", "security_code", "securitycode", "csc", "cid"}

UNLOCK_REQUIRED = NoteForbidden("unlock_required", "Unlock your phone to see Secret cards.")


class SecretsOffError(Exception):
    """No usable keys file (503 secrets_off)."""


@dataclass
class SecretSpec:
    type: str
    fields: dict[str, str]
    expires: str | None
    expires_given: bool
    after_view: bool | None

    def __repr__(self) -> str:  # never the values
        return f"SecretSpec(type={self.type!r}, field_names={sorted(self.fields)!r})"


def require_keys() -> None:
    if not crypto.available():
        raise SecretsOffError()


@sensitive_variables("raw", "fields", "value")
def parse_secret(raw: Any, *, creating: bool, card_type: str | None = None) -> SecretSpec:
    """The `secret` block of a create (`type`, `fields`, `expires`, `after_view`) or the body of `PUT …/secret/`
    (`fields`, `expires`, `after_view`). Messages name the field, never its value."""
    if not isinstance(raw, dict):
        raise NoteRefused("Fill in the Secret card.", field="secret")
    kind = raw.get("type", card_type) if creating else card_type
    if not one_of(kind, SECRET_FIELDS):
        raise NoteRefused("Pick login, password, key or card.", field="secret")
    allowed = SECRET_FIELDS[kind]
    fields_raw = raw.get("fields")
    fields: dict[str, str] = {}
    if fields_raw is not None or creating:
        if not isinstance(fields_raw, dict):
            raise NoteRefused("Fill in the Secret card.", field="secret")
        for name, value in fields_raw.items():
            key = str(name).lower()
            if key in SECURITY_CODE_NAMES:
                raise NoteRefused("Never store the 3-digit code.", field="secret")
            if key not in allowed:
                raise NoteRefused(f"A {kind} card has {', '.join(allowed)}.", field="secret")
            if value is None:
                value = ""
            if not isinstance(value, str):
                raise NoteRefused(f"The {key} must be text.", field="secret")
            if len(value) > VALUE_MAX:
                raise NoteRefused(f"The {key} is too long.", field="secret")
            fields[key] = value.replace("\x00", "")
        if creating and not any(v.strip() for v in fields.values()):
            raise NoteRefused("Fill in the Secret card.", field="secret")
    expires_given = "expires" in raw
    expires = raw.get("expires")
    if expires is not None and not one_of(expires, EXPIRES):
        raise NoteRefused("Pick 1h, 1d, 7d, 30d or keep.", field="secret")
    after_view = raw.get("after_view")
    if after_view is not None and not isinstance(after_view, bool):
        raise NoteRefused("after_view is true or false.", field="secret")
    return SecretSpec(kind, fields, expires, expires_given, after_view)


@sensitive_variables("fields")
def _plain_columns(kind: str, fields: dict[str, str]) -> tuple[str, str]:
    """`hint` = a card number's last 4 digits; `site` = the host of a login's URL (for "Open site")."""
    hint, site = "", ""
    if kind == "card":
        digits = "".join(ch for ch in fields.get("number", "") if ch.isdigit())
        hint = digits[-4:] if len(digits) >= 4 else ""
    if kind == "login" and fields.get("url"):
        url = fields["url"].strip()
        if "://" not in url:
            url = "https://" + url
        try:
            parts = urlsplit(url)
            if parts.scheme in ("http", "https") and parts.hostname:
                site = parts.hostname[:200]
        except ValueError:
            site = ""
    return hint, site


@sensitive_variables("spec")
def create_card(note: Note, spec: SecretSpec, now: datetime) -> SecretCard:
    """Inside the create transaction: the encrypted part of a new card."""
    card = SecretCard(note=note, type=spec.type, after_view=bool(spec.after_view), updated_at=now)
    card.expires_at = now + EXPIRES[spec.expires] if spec.expires else None
    card.hint, card.site = _plain_columns(spec.type, spec.fields)
    _seal(card, spec.fields)
    card.save()
    return card


@sensitive_variables("fields")
def _seal(card: SecretCard, fields: dict[str, str]) -> None:
    try:
        crypto.seal(card, fields)
    except crypto.SecretsOff:
        raise SecretsOffError() from None
    except crypto.SecretCryptoError as exc:
        if "4 KB" in str(exc):
            raise NoteRefused("A Secret card holds at most 4 KB.", field="secret") from None
        raise


def chosen_expiry(card: SecretCard) -> timedelta:
    """The auto-delete time the creator picked (1h / 1d / 7d / 30d). Not stored: every write of `expires_at` (create,
    PUT) also sets `updated_at` to the same `now`, and nothing else moves either, so their gap IS the choice (the
    nearest of the four absorbs any rounding)."""
    gap = card.expires_at - card.updated_at
    return min(EXPIRES.values(), key=lambda choice: abs(choice - gap))


@sensitive_variables("spec", "current", "merged")
def update_card(viewer: Viewer, note_id: Any, raw: Any) -> Note | None:
    """`PUT /api/notes/<id>/secret/` (creator only): the given fields replace those values (others kept), `expires`
    counts again from now (a new choice, or the card's own one when the body has no `expires`, §4.6 "from the last
    change"), `after_view` switches. None = not in the caller's audience (or not a card)."""
    with transaction.atomic():
        note = get_note(viewer, note_id, lock=True)
        if note is None or note.kind != Note.Kind.SECRET:
            return None
        if viewer.is_extension:
            raise NO_EXTENSION_SECRET
        card = SecretCard.objects.select_for_update().select_related("note", "dek").filter(note=note).first()
        if card is None or secret_expired(card):
            raise NoteGone()
        if not is_creator(viewer, note):
            raise NoteForbidden("not_creator", "Only the person who made this Secret card can change it.")
        spec = parse_secret(raw, creating=False, card_type=card.type)
        require_keys()
        now = timezone.now()
        if spec.fields:
            try:
                current = crypto.open_card(card)
            except crypto.SecretsOff:
                raise SecretsOffError() from None
            merged = {**{k: v for k, v in current.items() if k in SECRET_FIELDS[card.type]}, **spec.fields}
            if not any(v.strip() for v in merged.values()):
                raise NoteRefused("Fill in the Secret card.", field="secret")
            card.hint, card.site = _plain_columns(card.type, merged)
            _seal(card, merged)
        if spec.expires_given:
            card.expires_at = now + EXPIRES[spec.expires] if spec.expires else None
        elif card.expires_at is not None:
            # §4.6: `expires` counts "from the last change", so any change restarts the card's chosen time.
            card.expires_at = now + chosen_expiry(card)
        if spec.after_view is not None:
            card.after_view = spec.after_view
        card.updated_at = now
        card.save()
        Note.objects.filter(pk=note.pk).update(rev=note.rev + 1, updated_at=now)
        from .render import with_details

        note = with_details(Note.objects.filter(pk=note.pk)).get()
        events.note_upsert(note, "secret", viewer)
        return note


@dataclass
class Revealed:
    fields: dict[str, str]
    reveal_id: int

    def __repr__(self) -> str:  # never the values
        return f"Revealed(reveal_id={self.reveal_id}, field_names={sorted(self.fields)!r})"


@sensitive_variables("plain", "fields")
def reveal(viewer: Viewer, note_id: Any, raw: Any) -> Revealed | None:
    """
    `POST /api/notes/<id>/secret/reveal/ {"purpose", "field"?, "unlock"}` (§4.5, §4.7). Order: 404 outside the
    audience (or not a card) -> 403 from the extension -> 400 body -> 403 unlock_required (Android with unlock none)
    -> 410 expired -> 503 secrets_off -> decrypt + log row in one transaction.
    """
    note = get_note(viewer, note_id)
    if note is None or note.kind != Note.Kind.SECRET:
        return None
    if viewer.is_extension:
        raise NO_EXTENSION_SECRET
    if not isinstance(raw, dict):
        raise NoteRefused("Say what to reveal.", field="purpose")
    purpose = raw.get("purpose")
    if not one_of(purpose, PURPOSES):
        raise NoteRefused("Pick show or copy.", field="purpose")
    field = raw.get("field")
    if field is not None and not isinstance(field, str):
        raise NoteRefused("Name one field, or none for all.", field="field")
    unlock = raw.get("unlock") or "none"
    if not one_of(unlock, UNLOCKS):
        raise NoteRefused("Pick biometric, device_pin or none.", field="unlock")
    if viewer.is_android and unlock == "none":
        raise UNLOCK_REQUIRED
    with transaction.atomic():
        # The audience again, under the note's row lock: an unshare (it locks the same row) that committed after the
        # check above now wins, so access removed a moment ago never lets one more reveal through.
        note = get_note(viewer, note_id, lock=True)
        if note is None or note.kind != Note.Kind.SECRET:
            return None
        card = SecretCard.objects.select_for_update().select_related("note", "dek").filter(note=note).first()
        now = timezone.now()
        if card is None or secret_expired(card, now):
            raise NoteGone()
        if field is not None and field not in SECRET_FIELDS[card.type]:
            raise NoteRefused(f"A {card.type} card has {', '.join(SECRET_FIELDS[card.type])}.", field="field")
        try:
            plain = crypto.open_card(card)
        except crypto.SecretsOff:
            raise SecretsOffError() from None
        names = [field] if field else list(SECRET_FIELDS[card.type])
        fields = {name: str(plain.get(name, "") or "") for name in names}
        first_view = card.after_view and card.first_view_at is None and not is_creator(viewer, note)
        if first_view:
            card.first_view_at = now
            card.save(update_fields=["first_view_at"])
        try:
            row = SecretReveal.objects.create(
                owner_id=note.owner_id, note=note, label=note.title[:200], actor_kind=viewer.kind,
                member=viewer.member if viewer.kind == "member" else None, app=(viewer.app or "")[:16],
                device_name=(viewer.device_name or "")[:80], purpose=purpose, field=(field or "")[:16],
                unlock=unlock, at=now)
        except Exception:  # noqa: BLE001 -- no row, no answer (§4.5); the value never reaches the traceback
            raise crypto.SecretCryptoError("The reveal could not be logged.") from None
        if first_view:
            events.note_upsert(note, "secret", viewer)  # the card now shows when it goes
        return Revealed(fields, row.pk)


def reveal_log(viewer: Viewer, note_id: Any) -> list[dict[str, Any]] | None:
    """`GET /api/notes/<id>/secret/log/`: newest first, 200 max; the creator sees every row, others their own. The
    creator still reads it 90 days after a delete (the tombstone keeps the rows)."""
    from .render import iso, person_json

    note = get_note(viewer, note_id, tombstones=True)
    if note is None or note.kind != Note.Kind.SECRET:
        return None
    creator = is_creator(viewer, note)
    if note.deleted_at is not None and not creator:
        return None
    rows = SecretReveal.objects.filter(note=note).select_related("member")
    if not creator:
        rows = rows.filter(actor_kind="owner") if viewer.kind == "owner" else rows.filter(
            actor_kind="member", member_id=viewer.member_id)
    out = []
    for r in rows.order_by("-at", "-pk")[:LOG_MAX]:
        out.append({"at": iso(r.at), "by": person_json(r.actor_kind, r.member, note.owner),
                    "purpose": r.purpose, "field": r.field or None, "app": r.app, "device_name": r.device_name})
    return out


def wipe_card(note: Note, now: datetime) -> None:
    """The blob goes (in the caller's transaction): a deleted or expired card can never be opened again. Its plain
    columns go too (`hint`, a card's last 4 digits; `site`, a login's host), like the note's title and body: the
    90-day tombstone keeps only what the reveal log needs."""
    SecretCard.objects.filter(note=note).update(blob=None, wiped_at=now, hint="", site="")


# --- jobs (§4.6, §12) ----------------------------------------------------------------------------------------------


def due_cards(now: datetime | None = None):  # type: ignore[no-untyped-def]
    """Cards past their auto-delete that the job hasn't wiped yet."""
    from django.db.models import Q

    now = now or timezone.now()
    return SecretCard.objects.filter(wiped_at__isnull=True, note__deleted_at__isnull=True).filter(
        Q(expires_at__lte=now) | Q(after_view=True, first_view_at__lte=now - timedelta(minutes=10))
        | Q(blob__isnull=True))


def wipe_due(now: datetime | None = None) -> int:
    """Wipe every card past its auto-delete: blob null, note deleted, `note.removed` (reason expired)."""
    from .services import soft_delete

    now = now or timezone.now()
    done = 0
    for pk in list(due_cards(now).values_list("pk", flat=True)[:5000]):
        with transaction.atomic():
            card = (SecretCard.objects.select_for_update().select_related("note").filter(pk=pk).first())
            if card is None or card.wiped_at is not None or card.note.deleted_at is not None:
                continue
            if not secret_expired(card, now):
                continue
            soft_delete(card.note, "expired")
            done += 1
    return done
