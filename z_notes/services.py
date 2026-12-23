"""
Notes: create, read, edit, tick, pin, share, delete, list, search (specs/v19.md §3; NOTE-01, NOTE-02, BE-08).

Views parse the request and call these; these decide who may do what (z_notes.access) and raise:
- NoteRefused(field, message) -> 400 {"<field>": ["Plain sentence."]} (never echoing a value)
- NoteForbidden(code, detail) -> 403 {"code", "detail"}
- NoteConflict(note) -> 409 {"code": "conflict", "note": NoteJSON}
- NoteGone -> 410 secret_expired
A note outside the caller's audience is answered like a wrong id (None -> 404, never 403: no existence leak).

Every write runs in one transaction and writes its live events inside it (z_notes.events, core §3.14). A Secret
card's values go through z_notes.secrets / z_notes.crypto only.
"""
from __future__ import annotations

import base64
import binascii
import io
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from django.db import IntegrityError, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import access, events
from .access import is_creator, may_edit, may_manage, visible
from .models import Note, NoteFile, NoteInk, NoteItem, NoteRemoval, NoteShare, NoteUserState, SecretCard
from .render import Renderer, secret_expired, tombstone, with_details
from .viewer import Viewer

TITLE_MAX = 200
BODY_MAX = 20_000
ITEMS_MAX = 200
ITEM_MAX = 500
LINK_MAX = 2000
LIVE_NOTES_MAX = 5000
SHARE_MAX = 500
CLIENT_ID = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
Q_MIN, Q_MAX = 2, 100
LIST_DEFAULT, LIST_MAX = 50, 200
SYNC_OVERLAP = timedelta(seconds=10)   # §3.4 / L22 a: server_time = query time minus 10 s
TOMBSTONE_KEEP = timedelta(days=90)    # changed_since older than this -> 400 (tombstones are pruned then)
ICON_MAX_BYTES = 8 * 1024
ICON_MAX_PIXELS = 1024 * 1024

KINDS = {k.value for k in Note.Kind}
SCOPES = {"mine", "shared", "all"}
VIAS = {v.value for v in Note.Via}
SHARE_MODES = {m.value for m in Note.Share}
# `source` (§3.4): where a note was made from. Only these keys, typed, like tasks §6.5 (`kind`, `id`, `url`) plus the
# page `title` the extension sends on Save page (§10.4 EXT-02). Anything else is refused, so a client can never park a
# `fields` key (live guard e) or other data in a NoteJSON the whole audience receives.
SOURCE_KINDS = {"web", "page", "chat_line", "admin_line", "voice", "share"}
SOURCE_KEYS = {"kind", "id", "url", "title"}
SOURCE_TITLE_MAX = 300


def one_of(value: Any, choices: Any) -> bool:
    """`value in choices` for a JSON value: a list or object is never a choice (and never a 500 on an unhashable)."""
    return isinstance(value, str) and value in choices


class NoteRefused(Exception):
    """400 `{"<field>": ["Plain sentence."]}`, plus `"code"` when the contract names one (v19 §3.6, L79:
    `client_id_taken`)."""

    def __init__(self, message: str, field: str = "detail", code: str | None = None) -> None:
        super().__init__(message)
        self.message, self.field, self.code = message, field, code


class NoteForbidden(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail


class NoteConflict(Exception):
    def __init__(self, note: Note) -> None:
        super().__init__("conflict")
        self.note = note


class NoteGone(Exception):
    """A Secret card that expired, was viewed once or was deleted (410 secret_expired)."""


NOT_CREATOR = NoteForbidden("not_creator", "Only the person who made this note can change who sees it.")
NOT_CREATOR_DELETE = NoteForbidden("not_creator", "Only the person who made this note can delete it.")
READ_ONLY = NoteForbidden("read_only", "You can read this note but not change it.")
NO_EXTENSION_SECRET = NoteForbidden("extension_secret", "Secret cards can't be made or opened in the extension.")


# --- reading --------------------------------------------------------------------------------------------------------


def get_note(viewer: Viewer, note_id: Any, *, tombstones: bool = False, lock: bool = False) -> Note | None:
    try:
        pk = int(note_id)
    except (TypeError, ValueError):
        return None
    qs = visible(viewer, tombstones=tombstones).filter(pk=pk)
    if lock:
        qs = qs.select_for_update(of=("self",))
    return with_details(qs).first()


def check_alive(note: Note) -> None:
    """A Secret card past its auto-delete answers 410 at once, before any job wipes it (§4.6)."""
    if note.kind == Note.Kind.SECRET:
        card = getattr(note, "secret", None)
        if card is None or secret_expired(card):
            raise NoteGone()


def render(viewer: Viewer, note: Note) -> dict[str, Any]:
    return Renderer(viewer, [note]).note(note)


def _encode_cursor(data: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).decode().rstrip("=")


def _aware(raw: Any) -> datetime:
    """An ISO time with its zone from a cursor (ValueError otherwise)."""
    if not isinstance(raw, str):
        raise ValueError
    stamp = parse_datetime(raw)
    if stamp is None or stamp.tzinfo is None:
        raise ValueError
    return stamp


def _whole(raw: Any) -> int:
    if not isinstance(raw, int) or isinstance(raw, bool) or raw < 0:
        raise ValueError
    return raw


def _decode_cursor(raw: str | None) -> dict[str, Any] | None:
    """A cursor made by `_encode_cursor`, checked part by part: anything else (hand-made, cut, old) is a 400."""
    if not raw:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        if not isinstance(data, dict):
            raise ValueError
        out: dict[str, Any] = {"s": _aware(data.get("s")), "p": data.get("p")}
        if out["p"] == "n":
            key = data.get("k")
            if not isinstance(key, list) or len(key) != 2 or key[0] not in (0, 1) or isinstance(key[0], bool):
                raise ValueError
            out["k"] = (bool(key[0]), _aware(key[1]))
            out["i"] = _whole(data.get("i"))
        elif out["p"] == "r":
            out["i"] = _whole(data.get("i", 0))
        else:
            raise ValueError
        return out
    except (ValueError, KeyError, TypeError, OverflowError, RecursionError, binascii.Error):
        raise NoteRefused("That cursor isn't valid. Load the list again.", field="cursor") from None


def list_notes(viewer: Viewer, *, q: str = "", kind: str = "", scope: str = "all", pinned: bool = False,
               changed_since: datetime | None = None, cursor: str | None = None,
               limit: int = LIST_DEFAULT) -> dict[str, Any]:
    """
    `GET /api/notes/` (§3.4): my pinned first, then `updated_at` desc, keyset cursor (pinned, updated_at, id).
    `changed_since` adds tombstones (deleted notes, notes that left this viewer) after the notes; older than 90 days
    -> 400. `server_time` = query time minus 10 s, the same on every page of one cursor walk.
    """
    q = (q or "").strip()
    if q and not Q_MIN <= len(q) <= Q_MAX:
        raise NoteRefused(f"Search with {Q_MIN} to {Q_MAX} characters.", field="q")
    if kind and not one_of(kind, KINDS):
        raise NoteRefused("Pick text, checklist, link, secret or ink.", field="kind")
    if not one_of(scope, SCOPES):
        raise NoteRefused("Pick mine, shared or all.", field="scope")
    limit = max(1, min(int(limit or LIST_DEFAULT), LIST_MAX))
    position = _decode_cursor(cursor)
    server_time = position["s"] if position is not None else timezone.now() - SYNC_OVERLAP
    stamp = server_time.isoformat()
    sync = changed_since is not None
    if sync and changed_since < server_time - TOMBSTONE_KEEP:
        raise NoteRefused(f"That sync is older than {TOMBSTONE_KEEP.days} days. Load the full list again.",
                          field="changed_since")
    if position is not None and position["p"] == "r" and not sync:
        raise NoteRefused("That cursor isn't valid. Load the list again.", field="cursor")

    results: list[dict[str, Any]] = []
    next_cursor: str | None = None
    if position is None or position["p"] == "n":
        qs = visible(viewer, tombstones=sync)
        if kind:
            qs = qs.filter(kind=kind)
        mine = Q(created_by_kind=Note.By.OWNER) if viewer.kind == "owner" else Q(
            created_by_kind=Note.By.MEMBER, created_by_member_id=viewer.member_id)
        if scope == "mine":
            qs = qs.filter(mine)
        elif scope == "shared":
            qs = qs.exclude(mine)
        if q:
            qs = qs.filter(search_text__contains=q.lower())
        if sync:
            qs = qs.filter(updated_at__gte=changed_since)
        qs = qs.annotate(pin_first=Exists(NoteUserState.objects.filter(note_id=OuterRef("pk"), subject=viewer.subject,
                                                                   pinned=True)))
        if pinned:
            qs = qs.filter(pin_first=True)
        if position is not None:
            (p, u), i = position["k"], position["i"]
            after = Q(pin_first=p, updated_at__lt=u) | Q(pin_first=p, updated_at=u, pk__lt=i)
            if p:
                after |= Q(pin_first=False)
            qs = qs.filter(after)
        qs = qs.order_by("-pin_first", "-updated_at", "-pk")
        notes = list(with_details(qs)[:limit + 1])
        if len(notes) > limit:
            notes = notes[:limit]
            last = notes[-1]
            next_cursor = _encode_cursor({"s": stamp, "p": "n", "k": [int(last.pin_first), last.updated_at.isoformat()],
                                          "i": last.pk})
        now = timezone.now()
        renderer = Renderer(viewer, notes)
        for note in notes:
            if note.deleted_at is None and note.kind == Note.Kind.SECRET and _expired(note, now):
                if sync:
                    results.append(tombstone(note, "expired"))
                continue  # a card past its auto-delete is gone for everyone at once (§4.6)
            results.append(renderer.note(note))
        if next_cursor is not None or not sync:
            return {"results": results, "next_cursor": next_cursor, "server_time": stamp}
        position = {"p": "r", "i": 0}
        room = limit - len(notes)
    else:
        room = limit
    # Phase 2 (syncs only): notes that left this viewer without a delete (unshared), oldest first.
    removals = (NoteRemoval.objects.filter(subject=viewer.subject, owner_id=viewer.owner_id, at__gte=changed_since,
                                           pk__gt=position.get("i") or 0)
                .select_related("note").order_by("pk"))
    if room <= 0:
        if removals.exists():
            next_cursor = _encode_cursor({"s": stamp, "p": "r", "i": 0})
        return {"results": results, "next_cursor": next_cursor, "server_time": stamp}
    rows = list(removals[:room + 1])
    if len(rows) > room:
        rows = rows[:room]
        next_cursor = _encode_cursor({"s": stamp, "p": "r", "i": rows[-1].pk})
    for row in rows:
        results.append(tombstone(row.note, row.reason, rev=row.rev, at=row.at))
    return {"results": results, "next_cursor": next_cursor, "server_time": stamp}


def _expired(note: Note, now: datetime) -> bool:
    card = getattr(note, "secret", None)
    return card is None or secret_expired(card, now)


# --- parsing --------------------------------------------------------------------------------------------------------


def _text(data: dict[str, Any], key: str, limit: int, label: str) -> str:
    value = data.get(key, "")
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise NoteRefused(f"{label} must be text.", field=key)
    value = value.replace("\x00", "")
    if len(value) > limit:
        raise NoteRefused(f"{label} can be at most {limit:,} characters.", field=key)
    return value


def _items(raw: Any) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise NoteRefused("Send the checklist as a list.", field="items")
    if len(raw) > ITEMS_MAX:
        raise NoteRefused(f"A checklist can have at most {ITEMS_MAX} items.", field="items")
    out = []
    for entry in raw:
        if not isinstance(entry, dict):
            raise NoteRefused("Each checklist item needs its text.", field="items")
        text = entry.get("text", "")
        if not isinstance(text, str) or not text.strip():
            raise NoteRefused("Each checklist item needs its text.", field="items")
        if len(text) > ITEM_MAX:
            raise NoteRefused(f"A checklist item can be at most {ITEM_MAX} characters.", field="items")
        item_id = entry.get("id")
        if item_id is not None and (not isinstance(item_id, int) or isinstance(item_id, bool)):
            raise NoteRefused("A checklist item id is a number.", field="items")
        done = entry.get("done")
        if done is not None and not isinstance(done, bool):
            raise NoteRefused("Done is true or false.", field="items")
        out.append({"id": item_id, "text": text.replace("\x00", "").strip(), "done": done})
    return out


def link_url(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise NoteRefused("Add the link.", field="link")
    url = raw.strip()
    if len(url) > LINK_MAX:
        raise NoteRefused(f"A link can be at most {LINK_MAX:,} characters.", field="link")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise NoteRefused("Only http and https links can be saved.", field="link")
    if any(ch.isspace() or ord(ch) < 32 for ch in url):
        raise NoteRefused("Only http and https links can be saved.", field="link")
    return url


def _link(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise NoteRefused("Add the link.", field="link")
    url = link_url(raw.get("url"))
    title = raw.get("title") or ""
    site = raw.get("site") or ""
    if not isinstance(title, str) or not isinstance(site, str):
        raise NoteRefused("The link's title and site are text.", field="link")
    return {"url": url, "title": title.strip()[:300], "site": site.strip()[:200]}


def _source(raw: Any) -> dict[str, Any] | None:
    """`{"kind", "id"?, "url"?, "title"?}` only (typed); 400 for any other key or value."""
    if raw is None or raw == {}:
        return None
    if not isinstance(raw, dict):
        raise NoteRefused("Source is an object.", field="source")
    if set(raw) - SOURCE_KEYS:
        raise NoteRefused("Source holds only kind, id, url and title.", field="source")
    kind = raw.get("kind")
    if not one_of(kind, SOURCE_KINDS):
        raise NoteRefused("Pick what the note was made from.", field="source")
    out: dict[str, Any] = {"kind": kind}
    source_id = raw.get("id")
    if source_id is not None:
        if not isinstance(source_id, int) or isinstance(source_id, bool) or source_id < 1:
            raise NoteRefused("The source id is a number.", field="source")
        out["id"] = source_id
    url = raw.get("url")
    if url not in (None, ""):
        try:
            out["url"] = link_url(url)
        except NoteRefused:
            raise NoteRefused("The source link must be an http or https link.", field="source") from None
    title = raw.get("title")
    if title not in (None, ""):
        if not isinstance(title, str):
            raise NoteRefused("The source title is text.", field="source")
        out["title"] = title.replace("\x00", "").strip()[:SOURCE_TITLE_MAX]
    return out


def _client_id(raw: Any) -> str:
    if raw in (None, ""):
        return ""
    if not isinstance(raw, str) or not CLIENT_ID.match(raw):
        raise NoteRefused("client_id is 8 to 64 letters, digits, - or _.", field="client_id")
    return raw


@dataclass
class ShareSpec:
    mode: str
    owner: bool
    member_ids: list[int]
    can_edit: bool


def _share(viewer: Viewer, raw: Any, creator_kind: str, creator_member_id: int | None, owner_id: int) -> ShareSpec:
    if raw is None:
        return ShareSpec(Note.Share.PRIVATE, False, [], False)
    if not isinstance(raw, dict):
        raise NoteRefused("Pick who sees this note.", field="share")
    mode = raw.get("mode", Note.Share.PRIVATE)
    if not one_of(mode, SHARE_MODES):
        raise NoteRefused("Pick only me, named people or the whole team.", field="share")
    owner_flag = raw.get("owner", False)
    can_edit = raw.get("can_edit", False)
    if not isinstance(owner_flag, bool) or not isinstance(can_edit, bool):
        raise NoteRefused("Owner and can_edit are true or false.", field="share")
    ids_raw = raw.get("member_ids") or []
    if not isinstance(ids_raw, list) or any(not isinstance(i, int) or isinstance(i, bool) for i in ids_raw):
        raise NoteRefused("Pick people from your team.", field="share")
    if len(ids_raw) > SHARE_MAX:
        raise NoteRefused("Too many people. Share with the whole team instead.", field="share")
    ids = [i for i in dict.fromkeys(ids_raw) if i != creator_member_id]
    if creator_kind == Note.By.OWNER:
        owner_flag = False  # the owner made it: always in its audience
    if mode == Note.Share.PRIVATE:
        return ShareSpec(mode, False, [], False)
    if mode == Note.Share.TEAM:
        return ShareSpec(mode, creator_kind == Note.By.MEMBER, [], can_edit)
    found = access.member_ids_of_company(owner_id, ids)
    if len(found) != len(ids):
        raise NoteRefused("Pick people from your team.", field="share")
    if not found and not owner_flag:
        raise NoteRefused("Pick at least one person to share with.", field="share")
    return ShareSpec(mode, owner_flag, found, can_edit)


def default_via(viewer: Viewer) -> str:
    if viewer.is_extension:
        return Note.Via.EXTENSION
    if viewer.kind == "owner":
        return Note.Via.BUSINESS if viewer.app == "zinwe_business" else Note.Via.DASHBOARD
    if viewer.route == "device":
        return Note.Via.WINDOWS
    if viewer.platform == "web":
        return Note.Via.MEMBER_WEB
    return Note.Via.ANDROID


def _via(viewer: Viewer, raw: Any) -> str:
    if raw in (None, ""):
        return default_via(viewer)
    if not one_of(raw, VIAS):
        raise NoteRefused("That created_via isn't known.", field="created_via")
    return raw


def search_text(note: Note, items: list[str] | None = None) -> str:
    """Lower-cased text the `q` search looks in. A Secret card: its title only (never a value or username)."""
    if note.kind == Note.Kind.SECRET:
        return note.title.lower()
    parts = [note.title, note.body, *(items or []), note.link_title, note.link_url, note.link_site]
    return "\n".join(p for p in parts if p).lower()


# --- link icons (§3.2, S11) -------------------------------------------------------------------------------------------


def fetch_link_card(url: str) -> dict[str, Any] | None:
    """The v1.7 link preview (D9: SSRF guard, public hosts only, 3 s, capped reads). None when there is no card."""
    from z_chat import preview

    try:
        answer = preview.preview(url)
    except Exception:  # noqa: BLE001 -- a missing icon never stops a save
        return None
    return answer.body if answer.status == 200 and isinstance(answer.body, dict) else None


def icon_png(data_uri: str) -> bytes | None:
    """A preview's data: icon (PNG, ICO, JPEG, WebP, GIF; never SVG) -> a <= 8 KB PNG, or None."""
    from PIL import Image

    if not isinstance(data_uri, str) or not data_uri.startswith("data:image/") or ";base64," not in data_uri:
        return None
    head, b64 = data_uri.split(";base64,", 1)
    if "svg" in head.lower():
        return None
    try:
        raw = base64.b64decode(b64, validate=True)
        with Image.open(io.BytesIO(raw)) as img:
            if img.format not in ("PNG", "ICO", "JPEG", "WEBP", "GIF"):
                return None
            w, h = img.size
            if w <= 0 or h <= 0 or w * h > ICON_MAX_PIXELS:
                return None
            img.load()
            work = img.convert("RGBA")
        for side in (64, 32, 16):
            copy = work.copy()
            copy.thumbnail((side, side))
            out = io.BytesIO()
            copy.save(out, format="PNG", optimize=True)
            if out.tell() <= ICON_MAX_BYTES:
                return out.getvalue()
    except Exception:  # noqa: BLE001 -- a broken icon is no icon
        return None
    return None


def link_details(link: dict[str, str]) -> dict[str, Any]:
    """Title / site / icon for a link note: the client's words first, the preview's for the rest."""
    card = fetch_link_card(link["url"]) or {}
    site = link["site"] or (urlsplit(link["url"]).hostname or "")[:200]
    title = link["title"] or str(card.get("title") or "")[:300]
    return {"link_url": link["url"], "link_title": title, "link_site": site,
            "link_icon": icon_png(card.get("icon") or "")}


# --- writing --------------------------------------------------------------------------------------------------------


def _existing(viewer: Viewer, client_id: str) -> Note | None:
    """This creator's own earlier note with `client_id` (a retry). Only ever the caller's own note in the caller's
    company: never a note of a member deleted since (its creator is NULL like the owner's), never one the member made
    in a company they were moved out of (L53)."""
    if not client_id:
        return None
    if viewer.kind == "owner":
        qs = Note.objects.filter(owner_id=viewer.owner_id, created_by_kind=Note.By.OWNER,
                                 created_by_member__isnull=True, client_id=client_id)
    else:
        qs = Note.objects.filter(owner_id=viewer.owner_id, created_by_kind=Note.By.MEMBER,
                                 created_by_member_id=viewer.member_id, client_id=client_id)
    return with_details(qs).first()


def _creator_fields(viewer: Viewer) -> dict[str, Any]:
    if viewer.kind == "owner":
        return {"created_by_kind": Note.By.OWNER, "created_by_member": None}
    return {"created_by_kind": Note.By.MEMBER, "created_by_member": viewer.member}


def _live_count(viewer: Viewer) -> int:
    qs = Note.objects.filter(owner_id=viewer.owner_id, deleted_at__isnull=True)
    if viewer.kind == "owner":
        return qs.filter(created_by_kind=Note.By.OWNER).count()
    return qs.filter(created_by_member_id=viewer.member_id).count()


def _write_items(note: Note, items: list[dict[str, Any]], viewer: Viewer, now: datetime) -> list[str]:
    """Replace the checklist: items with a known id keep their row (and tick unless `done` says otherwise)."""
    held = {i.pk: i for i in NoteItem.objects.filter(note=note)}
    keep: set[int] = set()
    texts = []
    for position, entry in enumerate(items):
        texts.append(entry["text"])
        row = held.get(entry["id"]) if entry["id"] is not None else None
        if row is None:
            row = NoteItem(note=note)
        else:
            keep.add(row.pk)
        row.text, row.position = entry["text"], position
        if entry["done"] is not None and entry["done"] != row.done:
            _set_done(row, entry["done"], viewer, now)
        row.save()
    NoteItem.objects.filter(note=note, pk__in=[pk for pk in held if pk not in keep]).delete()
    return texts


def _set_done(item: NoteItem, done: bool, viewer: Viewer, now: datetime) -> None:
    item.done = done
    if done:
        item.done_by_kind = viewer.kind
        item.done_by_member = viewer.member if viewer.kind == "member" else None
        item.done_at = now
    else:
        item.done_by_kind, item.done_by_member, item.done_at = "", None, None


def _item_texts(note: Note) -> list[str]:
    return list(NoteItem.objects.filter(note=note).order_by("position", "pk").values_list("text", flat=True))


def _write_share(note: Note, spec: ShareSpec) -> None:
    note.share_mode, note.share_owner, note.can_edit = spec.mode, spec.owner, spec.can_edit
    wanted = set(spec.member_ids) if spec.mode == Note.Share.PEOPLE else set()
    NoteShare.objects.filter(note=note).exclude(member_id__in=wanted).delete()
    have = set(NoteShare.objects.filter(note=note).values_list("member_id", flat=True))
    NoteShare.objects.bulk_create([NoteShare(note=note, member_id=i) for i in sorted(wanted - have)])


def create(viewer: Viewer, data: dict[str, Any]) -> tuple[Note, bool]:
    """`POST /api/notes/` (§3.4). Returns (note, created); a repeated `client_id` of this creator answers the existing
    note (also when deleted: its tombstone, L20)."""
    from . import secrets

    if not isinstance(data, dict):
        raise NoteRefused("Send the note as an object.")
    kind = data.get("kind")
    if not one_of(kind, KINDS):
        raise NoteRefused("Pick text, checklist, link, secret or ink.", field="kind")
    client_id = _client_id(data.get("client_id"))
    found = _existing(viewer, client_id)
    if found is not None:
        return found, False
    if kind == Note.Kind.SECRET and viewer.is_extension:
        raise NO_EXTENSION_SECRET
    title = _text(data, "title", TITLE_MAX, "The title")
    body = _text(data, "body", BODY_MAX, "The note")
    items = _items(data.get("items"))
    if items and kind != Note.Kind.CHECKLIST:
        raise NoteRefused("Only a checklist has items.", field="items")
    creator = _creator_fields(viewer)
    share = _share(viewer, data.get("share"), creator["created_by_kind"], viewer.member_id, viewer.owner_id)
    pinned = data.get("pinned", False)
    if not isinstance(pinned, bool):
        raise NoteRefused("Pinned is true or false.", field="pinned")
    source = _source(data.get("source"))
    via = _via(viewer, data.get("created_via"))
    secret_spec = None
    if kind == Note.Kind.SECRET:
        if body:
            raise NoteRefused("Put a Secret card's notes inside the card.", field="body")
        secret_spec = secrets.parse_secret(data.get("secret"), creating=True)
        secrets.require_keys()
    link_fields: dict[str, Any] = {}
    if kind == Note.Kind.LINK:
        link_fields = link_details(_link(data.get("link")))  # network, before the transaction (§3.2)
    elif data.get("link") is not None:
        raise NoteRefused("Only a link note has a link.", field="link")
    if _live_count(viewer) >= LIVE_NOTES_MAX:
        raise NoteRefused(f"You have {LIVE_NOTES_MAX:,} notes. Delete some to add more.", field="kind")

    now = timezone.now()
    try:
        with transaction.atomic():
            note = Note(owner=viewer.owner, kind=kind, title=title, body=body, client_id=client_id, source=source,
                        created_via=via, created_at=now, updated_at=now, **creator, **link_fields)
            note.share_mode, note.share_owner, note.can_edit = share.mode, share.owner, share.can_edit
            note.save()
            texts = _write_items(note, items, viewer, now) if items else []
            _write_share(note, share)
            if pinned:
                NoteUserState.objects.create(note=note, subject=viewer.subject, pinned=True, updated_at=now)
            if secret_spec is not None:
                secrets.create_card(note, secret_spec, now)
            note.search_text = search_text(note, texts)
            note.save(update_fields=["search_text"])
            note = with_details(Note.objects.filter(pk=note.pk)).get()
            events.note_upsert(note, "created", viewer)
    except IntegrityError:
        # The same client_id raced in from two requests: the first one won. No own note holds it: the id is taken by a
        # row that is not this caller's (a deleted member's, or the member's in a company they left): a 400, never theirs.
        found = _existing(viewer, client_id)
        if found is None:
            if not client_id:
                raise
            raise NoteRefused("That client_id was already used. Send a new one.", field="client_id",
                              code="client_id_taken") from None
        return found, False
    return note, True


def _lost(before: list[str], after: list[str]) -> list[str]:
    keep = set(after)
    return [s for s in before if s not in keep]


def _prefetch_link(viewer: Viewer, note_id: Any, data: Any) -> tuple[str, dict[str, Any]] | None:
    """A PATCH with a new link: its title / site / icon (D9 fetch, up to 3 s) BEFORE the transaction, so the network
    never runs while the note row is locked (§3.2, the create path does the same). Only for a caller who may edit
    this link note; anything odd is left to the checks under the lock (which keep their order: 404, then 400/403)."""
    if not isinstance(data, dict) or "link" not in data:
        return None
    note = get_note(viewer, note_id)
    if note is None or note.kind != Note.Kind.LINK or not may_edit(viewer, note):
        return None
    try:
        link = _link(data.get("link"))
    except NoteRefused:
        return None
    if link["url"] == note.link_url:
        return None
    return link["url"], link_details(link)


def _offline_link_details(link: dict[str, str]) -> dict[str, Any]:
    """Link details without the network (the URL changed under the lock after the prefetch): no icon."""
    site = link["site"] or (urlsplit(link["url"]).hostname or "")[:200]
    return {"link_url": link["url"], "link_title": link["title"], "link_site": site, "link_icon": None}


def update(viewer: Viewer, note_id: Any, data: dict[str, Any]) -> Note | None:
    """`PATCH /api/notes/<id>/` (§3.4): title, body, items (replace, ticks kept by id), link, share (managers only),
    `if_rev` (409 conflict when it isn't the stored rev). None = not in the caller's audience."""
    fetched = _prefetch_link(viewer, note_id, data)  # network, before the transaction
    with transaction.atomic():
        note = get_note(viewer, note_id, lock=True)
        if note is None:  # the audience first: a caller outside it learns nothing, not even a bad body
            return None
        if not isinstance(data, dict):
            raise NoteRefused("Send the change as an object.")
        if_rev = data.get("if_rev")
        if if_rev is not None and (not isinstance(if_rev, int) or isinstance(if_rev, bool)):
            raise NoteRefused("if_rev is a number.", field="if_rev")
        content = {k for k in ("title", "body", "items", "link") if k in data}
        wants_share = "share" in data
        check_alive(note)
        if wants_share and not may_manage(viewer, note):
            raise NOT_CREATOR
        if content and not may_edit(viewer, note):
            raise READ_ONLY
        if if_rev is not None and if_rev != note.rev:
            raise NoteConflict(note)
        if not content and not wants_share:
            return note
        now = timezone.now()
        fields = ["rev", "updated_at", "search_text"]
        if "title" in data:
            note.title = _text(data, "title", TITLE_MAX, "The title")
            fields.append("title")
        if "body" in data:
            body = _text(data, "body", BODY_MAX, "The note")
            if body and note.kind == Note.Kind.SECRET:
                raise NoteRefused("Put a Secret card's notes inside the card.", field="body")
            note.body = body
            fields.append("body")
        texts = None
        if "items" in data:
            items = _items(data.get("items"))
            if items and note.kind != Note.Kind.CHECKLIST:
                raise NoteRefused("Only a checklist has items.", field="items")
            texts = _write_items(note, items, viewer, now)
        if "link" in data:
            if note.kind != Note.Kind.LINK:
                raise NoteRefused("Only a link note has a link.", field="link")
            link = _link(data.get("link"))
            if link["url"] != note.link_url:
                if fetched is not None and fetched[0] == link["url"]:
                    details = fetched[1]  # made from this same link body before the lock
                else:
                    details = _offline_link_details(link)
            else:
                details = {"link_url": note.link_url, "link_title": link["title"] or note.link_title,
                           "link_site": link["site"] or note.link_site, "link_icon": note.link_icon}
            for key, value in details.items():
                setattr(note, key, value)
            fields += list(details)
        before = access.audience(note)
        if wants_share:
            spec = _share(viewer, data.get("share"), note.created_by_kind, note.created_by_member_id, note.owner_id)
            _write_share(note, spec)
            fields += ["share_mode", "share_owner", "can_edit"]
        note.rev += 1
        note.updated_at = now
        note.search_text = search_text(note, texts if texts is not None else _item_texts(note))
        note.save(update_fields=list(dict.fromkeys(fields)))
        note = with_details(Note.objects.filter(pk=note.pk)).get()
        after = access.audience(note)
        lost = _lost(before, after)
        NoteRemoval.objects.filter(note=note, subject__in=after).delete()  # back in: its old tombstone goes
        if lost:
            _record_removals(note, lost, "unshared", now)
            events.note_removed(note, lost, "unshared")
        events.note_upsert(note, "shared" if wants_share and not content else "edited", viewer, subjects=after)
        return note


def _record_removals(note: Note, subjects: list[str], reason: str, now: datetime) -> None:
    NoteRemoval.objects.bulk_create([NoteRemoval(note=note, owner_id=note.owner_id, subject=s, rev=note.rev,
                                                 reason=reason, at=now) for s in subjects])


def tick(viewer: Viewer, note_id: Any, item_id: Any, data: dict[str, Any]) -> Note | None:
    """`POST /api/notes/<id>/items/<item_id>/ {"done"}` (no if_rev: two people ticking never collide)."""
    with transaction.atomic():
        note = get_note(viewer, note_id, lock=True)
        if note is None:
            return None
        done = data.get("done") if isinstance(data, dict) else None
        if not isinstance(done, bool):
            raise NoteRefused("Done is true or false.", field="done")
        check_alive(note)
        if not may_edit(viewer, note):
            raise READ_ONLY
        try:
            item = NoteItem.objects.select_for_update().get(pk=int(item_id), note=note)
        except (NoteItem.DoesNotExist, TypeError, ValueError):
            return None
        if item.done == done:
            return note
        now = timezone.now()
        _set_done(item, done, viewer, now)
        item.save()
        note.rev += 1
        note.updated_at = now
        note.save(update_fields=["rev", "updated_at"])
        note = with_details(Note.objects.filter(pk=note.pk)).get()
        events.note_upsert(note, "ticked", viewer)
        return note


def set_pin(viewer: Viewer, note_id: Any, data: dict[str, Any]) -> dict[str, Any] | None:
    """`PUT /api/notes/<id>/state/ {"pinned"}`: the viewer's own pin (no rev change; `note.state` to them only)."""
    with transaction.atomic():
        note = get_note(viewer, note_id)
        if note is None:
            return None
        pinned = data.get("pinned") if isinstance(data, dict) else None
        if not isinstance(pinned, bool):
            raise NoteRefused("Pinned is true or false.", field="pinned")
        check_alive(note)
        now = timezone.now()
        state, _ = NoteUserState.objects.select_for_update().get_or_create(
            note=note, subject=viewer.subject, defaults={"pinned": pinned, "updated_at": now})
        if state.pinned != pinned or state.updated_at != now:
            state.pinned, state.updated_at = pinned, now
            state.save(update_fields=["pinned", "updated_at"])
        events.note_state(note, viewer.subject, pinned, now)
        return {"note_id": note.pk, "pinned": pinned, "updated_at": now.isoformat().replace("+00:00", "Z")}


def delete(viewer: Viewer, note_id: Any) -> bool:
    """`DELETE /api/notes/<id>/` (creator; the owner for a left member's shared note). False = not found."""
    with transaction.atomic():
        note = get_note(viewer, note_id, lock=True)
        if note is None:
            return False
        if not may_manage(viewer, note):
            raise NOT_CREATOR_DELETE
        # A card already past its auto-delete (the job hasn't run yet) goes as `expired`, the word its tombstone keeps.
        expired = note.kind == Note.Kind.SECRET and _expired(note, timezone.now())
        soft_delete(note, "expired" if expired else "deleted")
        return True


def soft_delete(note: Note, reason: str) -> None:
    """Delete a note in the caller's transaction: a Secret card's blob is wiped, the note's text is blanked (the row
    stays as the tombstone for syncs and, for a card, for its reveal log), its files stop, and the people who could
    read it get `note.removed` (earlier live rows of it are scrubbed)."""
    from z_chat.models import ChatFile

    from . import secrets

    subjects = access.audience(note)
    now = timezone.now()
    if note.kind == Note.Kind.SECRET:
        secrets.wipe_card(note, now)
    # BD5a: every file of the note (and its drawing's PNG) stops being shared. One UPDATE, not `files.stop()` per file:
    # the note itself is removed below, so no `note.upsert` for a file state may go out first (tasks' `_stop_files`).
    file_ids = list(NoteFile.objects.filter(note=note).values_list("file_id", flat=True))
    file_ids += list(NoteInk.objects.filter(note=note, png_file__isnull=False).values_list("png_file_id", flat=True))
    if file_ids:
        # Wave 14 finding 2: the v1.8 fields too (G3 newer-state-wins, FileJSON `stopped_by`), as tasks' `_stop_files`.
        ChatFile.objects.filter(pk__in=file_ids, stopped_at__isnull=True).update(
            stopped_at=now, thumb=None, state_at=now, stopped_by="sender")
    NoteItem.objects.filter(note=note).delete()
    NoteInk.objects.filter(note=note).delete()
    Note.objects.filter(pk=note.pk).update(
        deleted_at=now, updated_at=now, rev=note.rev + 1, title="", body="", search_text="", source=None,
        link_url="", link_title="", link_site="", link_icon=None)
    note.refresh_from_db()
    events.note_removed(note, subjects, reason, scrub=True)


def secret_card(note: Note) -> SecretCard | None:
    return getattr(note, "secret", None)
