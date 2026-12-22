"""
NoteJSON (specs/v19.md §3.2): one function for REST and live events (core §3.7 rule: an event never shows more than
REST). Rendered per viewer (the `me` block, `share.member_ids`, the Secret card's own reveal facts differ).

A Secret card's NoteJSON never holds a value (§4.8, X-13): `secret` carries `field_names` (never a `fields` key, the
live guard (e) trips on one), the card's type, the last 4 digits of a card number, a login's host, the auto-delete
facts and reveal counts.
"""
from __future__ import annotations

import base64
from collections import defaultdict
from datetime import timedelta
from typing import Any, Iterable

from django.db.models import Count, Max, Q
from django.utils import timezone

from .access import is_creator, may_edit
from .models import Note, NoteFile, NoteShare, NoteUserState, SecretReveal
from .viewer import Viewer

AFTER_VIEW_DELAY = timedelta(minutes=10)  # §4.6: a card viewed once goes 10 minutes after that view
SECRET_FIELDS: dict[str, tuple[str, ...]] = {
    "login": ("username", "password", "url", "notes"),
    "password": ("password", "notes"),
    "key": ("key", "notes"),
    "card": ("number", "name", "expiry", "notes"),
}


def iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


def person_json(kind: str, member: Any, owner: Any) -> dict[str, Any] | None:
    from z_devices.work_tasks import owner_first_name

    if kind == "owner":
        return {"kind": "owner", "member_id": None, "name": owner_first_name(owner)}
    if kind == "member":
        return {"kind": "member", "member_id": getattr(member, "pk", None),
                "name": getattr(member, "name", "") or "Someone who left"}
    return None


def secret_due(card: Any) -> Any:
    """When the card goes: the earlier of its expiry and 10 minutes after the first view (after_view)."""
    due = card.expires_at
    if card.after_view and card.first_view_at is not None:
        viewed = card.first_view_at + AFTER_VIEW_DELAY
        due = viewed if due is None or viewed < due else due
    return due


def secret_expired(card: Any, now: Any = None) -> bool:
    if card.wiped_at is not None or card.blob is None:
        return True
    due = secret_due(card)
    return due is not None and due <= (now or timezone.now())


def removed_reason(note: Any) -> str:
    """Why a deleted note is gone, the same word its `note.removed` event used: `expired` for a Secret card wiped at
    or after its auto-delete time (the hourly job, or a delete of a card already past it), else `deleted`."""
    if note.kind == Note.Kind.SECRET:
        card = getattr(note, "secret", None)
        if card is not None and card.wiped_at is not None:
            due = secret_due(card)
            if due is not None and due <= card.wiped_at:
                return "expired"
    return "deleted"


class Renderer:
    """Renders a batch of notes for one viewer with a fixed number of queries (no N+1 in lists)."""

    def __init__(self, viewer: Viewer, notes: Iterable[Note]) -> None:
        self.viewer = viewer
        self.notes = list(notes)
        ids = [n.pk for n in self.notes]
        self.pinned: set[int] = set()
        self.shares: dict[int, list[int]] = defaultdict(list)
        self.files: dict[int, list[Any]] = defaultdict(list)
        self.reveals: dict[int, dict[str, Any]] = {}
        if not ids:
            return
        if all(hasattr(n, "pin_first") for n in self.notes):  # the list query already knows the viewer's pins
            self.pinned = {n.pk for n in self.notes if n.pin_first}
        else:
            self.pinned = set(NoteUserState.objects.filter(note_id__in=ids, subject=viewer.subject, pinned=True)
                              .values_list("note_id", flat=True))
        mine = [n.pk for n in self.notes if is_creator(viewer, n)]
        for note_id, member_id in (NoteShare.objects.filter(note_id__in=mine).order_by("member_id")
                                   .values_list("note_id", "member_id")):
            self.shares[note_id].append(member_id)
        for nf in (NoteFile.objects.filter(note_id__in=ids).select_related("file", "added_by_member")
                   .order_by("added_at", "pk")):
            self.files[nf.note_id].append(nf)
        secret_ids = [n.pk for n in self.notes if n.kind == Note.Kind.SECRET]
        if secret_ids:
            own = Q(actor_kind="owner") if viewer.kind == "owner" else Q(actor_kind="member",
                                                                          member_id=viewer.member_id)
            mine_rows = {r["note_id"]: r for r in SecretReveal.objects.filter(own, note_id__in=secret_ids)
                         .values("note_id").annotate(n=Count("pk"), last=Max("at"))}
            all_rows = {r["note_id"]: r["n"] for r in SecretReveal.objects.filter(note_id__in=secret_ids)
                        .values("note_id").annotate(n=Count("pk"))}
            for note_id in secret_ids:
                own_row = mine_rows.get(note_id) or {}
                self.reveals[note_id] = {"last": own_row.get("last"), "mine": own_row.get("n", 0),
                                         "all": all_rows.get(note_id, 0)}

    # --- parts -------------------------------------------------------------------------------------------------------

    def _link(self, note: Note) -> dict[str, Any] | None:
        if note.kind != Note.Kind.LINK and not note.link_url:
            return None
        icon = bytes(note.link_icon) if note.link_icon else b""
        return {"url": note.link_url, "title": note.link_title, "site": note.link_site,
                "icon": ("data:image/png;base64," + base64.b64encode(icon).decode("ascii")) if icon else None}

    def _secret(self, note: Note) -> dict[str, Any] | None:
        if note.kind != Note.Kind.SECRET:
            return None
        card = getattr(note, "secret", None)
        if card is None:
            return None
        facts = self.reveals.get(note.pk, {})
        creator = is_creator(self.viewer, note)
        return {
            "type": card.type,
            "field_names": list(SECRET_FIELDS.get(card.type, ())),
            "hint": card.hint, "site": card.site,
            "expires_at": iso(secret_due(card)), "after_view": bool(card.after_view),
            "my_last_reveal_at": iso(facts.get("last")),
            "reveals": facts.get("all", 0) if creator else facts.get("mine", 0),
        }

    def _ink(self, note: Note) -> dict[str, Any] | None:
        try:
            ink = note.ink
        except Exception:  # noqa: BLE001 -- RelatedObjectDoesNotExist: no drawing
            return None
        png = None
        if ink.png_file_id:
            from z_chat.files import file_json

            png = file_json(ink.png_file, None, viewer_member_id=self.viewer.member_id, route=self.viewer.route)
        return {"w": ink.w, "h": ink.h, "has_strokes": bool((ink.strokes or {}).get("strokes")), "png": png,
                "thumb_url": f"/api/notes/{note.pk}/ink/thumb/"}

    def _files(self, note: Note) -> list[dict[str, Any]]:
        from z_chat.files import file_json

        out = []
        for nf in self.files.get(note.pk, []):
            body = file_json(nf.file, None, viewer_member_id=self.viewer.member_id, route=self.viewer.route)
            if body is None:
                continue
            body["added_by"] = person_json(nf.added_by_kind, nf.added_by_member, note.owner)
            out.append(body)
        return out

    def _items(self, note: Note) -> list[dict[str, Any]]:
        out = []
        for item in note.items.all():
            out.append({
                "id": item.pk, "text": item.text, "done": item.done,
                "done_by": person_json(item.done_by_kind, item.done_by_member, note.owner) if item.done else None,
                "done_at": iso(item.done_at) if item.done else None,
            })
        return out

    # --- the whole note ----------------------------------------------------------------------------------------------

    def note(self, note: Note) -> dict[str, Any]:
        if note.deleted_at is not None:
            return tombstone(note, removed_reason(note))
        creator = is_creator(self.viewer, note)
        share: dict[str, Any] = {
            "mode": note.share_mode, "owner": bool(note.share_owner or note.share_mode == Note.Share.TEAM),
            "member_ids": self.shares.get(note.pk, []) if creator else [], "can_edit": bool(note.can_edit),
        }
        if not creator:
            share["shared_with_me"] = True
        return {
            "id": note.pk, "rev": note.rev, "kind": note.kind,
            "title": note.title, "body": note.body,
            "items": self._items(note) if note.kind == Note.Kind.CHECKLIST else [],
            "link": self._link(note),
            "secret": self._secret(note),
            "ink": self._ink(note),
            "files": self._files(note),
            "share": share,
            "me": {"mine": creator, "can_edit": may_edit(self.viewer, note), "pinned": note.pk in self.pinned},
            "created_by": person_json(note.created_by_kind, note.created_by_member, note.owner),
            "created_via": note.created_via,
            "source": note.source,
            "client_id": note.client_id or None, "deleted": False,
            "created_at": iso(note.created_at), "updated_at": iso(note.updated_at),
        }

    def all(self) -> list[dict[str, Any]]:
        return [self.note(n) for n in self.notes]


def tombstone(note: Note, reason: str, rev: int | None = None, at: Any = None) -> dict[str, Any]:
    """A note gone for this viewer, in `changed_since` syncs and retried creates (L20 rule): ids only."""
    return {"id": note.pk, "rev": rev if rev is not None else note.rev, "kind": note.kind, "deleted": True,
            "reason": reason, "client_id": note.client_id or None, "updated_at": iso(at or note.updated_at)}


def with_details(qs: Any) -> Any:
    """The joins and prefetches NoteJSON needs."""
    return (qs.select_related("owner", "created_by_member", "secret", "ink")
            .prefetch_related("items__done_by_member"))


def note_json(viewer: Viewer, note: Note) -> dict[str, Any]:
    return Renderer(viewer, [note]).note(note)
