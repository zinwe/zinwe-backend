"""
Live events for notes (specs/v19.md §7; core §3.7 "Notes", §3.14; NOTE-01, BE-01). Called inside the saving
transaction (never from `on_commit`, F-05a), `ref = "note:<id>"`.

| type | recipients | data |
|---|---|---|
| `note.upsert` | `audience(note)` | `{note_id, rev, reason, actor, note: NoteJSON for that viewer}`; a Secret card is
  ALWAYS cut: `{note_id, rev, title}` + `fetch: true` (X-13: ids and the label only) |
| `note.removed` | those who lost it (deleted, expired, unshared) | `{note_id, rev, reason}` |
| `note.state` | the viewer's own subject | `{note_id, pinned, updated_at}` |

Guards (z_live.publish): (d) a `note.upsert` / `note.state` row outside `audience(note)`, (e) any data holding a
`fields` key: raise in the test run, log and drop elsewhere. Scrubs: on delete or expiry the earlier rows of the note
lose their NoteJSON and title; on unshare, only the rows of the people who lost it. No reveal event exists, and no
push or email is sent for notes in v1.9 (Q30).
"""
from __future__ import annotations

from typing import Any, Iterable

from z_live.publish import emit, scrub

from . import access
from .models import Note
from .viewer import Viewer, from_subject


def _ref(note: Note) -> str:
    return f"note:{note.pk}"


def actor_json(viewer: Viewer | None) -> dict[str, Any] | None:
    from .render import person_json

    if viewer is None:
        return None
    return person_json(viewer.kind, viewer.member, viewer.owner)


def note_upsert(note: Note, reason: str, viewer: Viewer | None, subjects: Iterable[str] | None = None) -> int:
    """The note became visible to these subjects or its NoteJSON changed (edit, tick, share, file, ink, secret)."""
    from z_devices.models import Member

    from .render import Renderer

    audience = access.audience(note)
    targets = list(subjects) if subjects is not None else audience
    if note.kind == Note.Kind.SECRET:
        # X-13: never more than ids and the label, whatever the size; the client reloads the card over REST.
        data = {"note_id": note.pk, "rev": note.rev, "title": note.title}
        return emit(note.owner_id, "note.upsert", targets, lambda _s: dict(data), ref=_ref(note),
                    ids={"note_id": note.pk, "rev": note.rev}, audience=audience, force_fetch=True)
    who = actor_json(viewer)
    member_ids = [int(s[1:]) for s in targets if s.startswith("m") and s[1:].isdigit()]
    members = {m.pk: m for m in Member.objects.filter(pk__in=member_ids)}

    def render(subject: str) -> dict[str, Any] | None:
        seen_by = from_subject(subject, note.owner, members)
        if seen_by is None:
            return None
        return {"note_id": note.pk, "rev": note.rev, "reason": reason, "actor": who,
                "note": Renderer(seen_by, [note]).note(note)}

    return emit(note.owner_id, "note.upsert", targets, render, ref=_ref(note),
                ids={"note_id": note.pk, "rev": note.rev}, audience=audience)


def note_removed(note: Note, subjects: Iterable[str], reason: str, *, scrub: bool = True) -> int:
    """Deleted / expired (`subjects` = the audience before the delete) or unshared (the people who lost it). The
    earlier rows of the note lose their content: all of them on delete or expiry, the lost people's on unshare."""
    targets = list(dict.fromkeys(subjects))
    if scrub:
        scrub_note(note, None if reason in ("deleted", "expired") else targets)
    return emit(note.owner_id, "note.removed", targets,
                lambda _s: {"note_id": note.pk, "rev": note.rev, "reason": reason}, ref=_ref(note))


def note_state(note: Note, subject: str, pinned: bool, updated_at: Any) -> int:
    """The viewer's own pin: their subject only (guard d still checks they can read the note)."""
    from .render import iso

    return emit(note.owner_id, "note.state", [subject],
                lambda _s: {"note_id": note.pk, "pinned": pinned, "updated_at": iso(updated_at)},
                ref=_ref(note), audience=access.audience(note))


def scrub_note(note: Note, recipients: Iterable[str] | None = None) -> int:
    """Blank the note's NoteJSON (and a card's title) in earlier outbox rows (core §3.14 scrubs, by `ref`)."""

    def blank(data: dict[str, Any]) -> bool:
        changed = False
        if data.get("note") is not None:
            data["note"] = None
            changed = True
        if data.get("title"):
            data["title"] = ""
            changed = True
        return changed

    return scrub(_ref(note), blank, recipients=list(recipients) if recipients is not None else None)


def _bump_and_upsert(note_ids: Iterable[int], reason: str) -> int:
    """A note's NoteJSON changed without anyone editing it (one of its files changed state): `rev` + 1 and
    `note.upsert` with no actor, in the caller's transaction (core §3.14)."""
    from django.db.models import F
    from django.utils import timezone

    from .render import with_details

    sent = 0
    for note_id in sorted(set(note_ids)):
        if not Note.objects.filter(pk=note_id, deleted_at__isnull=True).update(rev=F("rev") + 1,
                                                                               updated_at=timezone.now()):
            continue
        note = with_details(Note.objects.filter(pk=note_id)).get()
        sent += note_upsert(note, reason, None)
    return sent


def note_file_changed(f: Any) -> int:
    """BD5a: a note's file stopped being shared or its holder lost it (`z_chat.files._line_changed`): reason
    `file_state` (the word L79 gives task files). A file already unlinked from its note sends nothing here."""
    from .access import notes_of_file

    return _bump_and_upsert(notes_of_file(f.pk), "file_state")


def note_files_expired(file_ids: Iterable[Any]) -> int:
    """BD5a: the hourly prune marked these files too old (30 days): their notes show "Not shared any more"."""
    from .models import NoteFile, NoteInk

    ids = list(file_ids)
    note_ids = list(NoteFile.objects.filter(file_id__in=ids).values_list("note_id", flat=True))
    note_ids += list(NoteInk.objects.filter(png_file_id__in=ids).values_list("note_id", flat=True))
    return _bump_and_upsert(note_ids, "file_state")
