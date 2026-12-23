"""
Drawings and files in notes (specs/v19.md §5, §6; NOTE-04, NOTE-05; BD4, BD5a).

Ink (§5): one drawing per note, kept as stroke JSON v1 + a <= 40 KB JPEG/WebP preview in the database (always), plus an
optional PNG file under the normal file rules. The drawing never dies when the PNG's holder is off or the file passes
30 days: clients redraw from the strokes.

Files (§6): no new storage. A note's file is one of the caller's own unattached chat registrations (`z_chat.files.claim`),
marked attached with `files.attach_to_note` (no line) and linked by `NoteFile` here. Holders are a PC (`d<id>`) or the
owner's browser tab (`b<owner>.<browser>`); a member session, the extension and phones attach only when the company's
upload path is Google Drive (`files_send = "drive"`, v1.8; BD5b) — else 403 `files_need_pc` (member-api R4).
BD5b (the v1.8 Drive path): such a caller registers with `target {"kind": "note", "id"}` on its own file prefix
(member F2 / owner `POST /api/chat/files/`), uploads to Drive (F8 session / done), then attaches the `file_id` here;
`files.bind` checks the target and that a holder-less file is ready in Drive (400 `wrong_target`, 409
`upload_not_done`). Or it sends `file_ref`: a ready Drive file it may already open becomes a copy row on this note
(`files.copy_ref`, the From Drive picker; the only way onto a note the owner can't read, DR7 / L69(a)). A file ready in
Drive has no 30-day end (DR10).
Files need the team chat module and the owner's "allow files" switch, like every chat file (core C50, L82 be-notes
(1)): 403 `plan_feature` / the sharing-off 403 here, at registration and on the download routes.
Who may download a note's file is `audience(note)` only (`z_chat.files.owner_may_get` / `member_may_get` ask
`access.file_access`). Removing a file unlinks it and stops sharing it; deleting a note stops all its files.

Same rules as the rest of z_notes: a note outside the caller's audience is None (404, checked before the body), edits
need `may_edit` (403 `read_only`), a Secret card holds neither a drawing nor files (its content is encrypted; files and
strokes would not be), and every change bumps `rev` and sends `note.upsert` inside the transaction.
"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any

from django.db import transaction
from django.utils import timezone

from . import events
from .access import may_edit
from .models import Note, NoteFile, NoteInk
from .render import with_details
from .services import NoteForbidden, NoteRefused, check_alive, get_note, READ_ONLY
from .viewer import Viewer

INK_VERSION = 1
INK_MAX_SIDE = 4096
INK_MAX_STROKES = 2000
INK_MAX_POINTS = 50_000
INK_MAX_BYTES = 256 * 1024
INK_MAX_WIDTH = 64           # stroke width in pixels (clients offer 3 widths)
INK_MAX_MS = 10 * 60 * 1000  # ms since the stroke started: a stroke longer than 10 minutes is not a stroke
INK_TOOLS = ("pen", "highlight")
COLOUR = re.compile(r"^#[0-9A-Fa-f]{6}$")
FILES_PER_NOTE = 20          # §3.6: files that can still be opened (stopped / lost / old ones don't count)
# Review findings 5 / 12: a note keeps at most this many file links in all. Stopped, lost and old files stay listed
# ("Not shared any more") until a new file needs the room; then the oldest of them leave the note (never a usable one,
# and at most 20 are usable), so add-and-stop can't grow NoteJSON without end.
FILE_LINKS_PER_NOTE = 100

NO_SECRET_INK = "A Secret card can't hold a drawing."
NO_SECRET_FILES = "A Secret card can't hold files."
RISKY = "This type of file can't go in a note."
PNG_ONLY = "The drawing's file must be a PNG picture."
BAD_INK = "That drawing isn't valid. Draw it again."


def files_need_pc(viewer: Viewer) -> NoteForbidden:
    if viewer.kind == "owner":
        return NoteForbidden("files_need_pc", "Connect Google Drive to add files from here, or add them on the dashboard.")
    return NoteForbidden("files_need_pc", "Add files from the Zinwe app on your PC.")


def _may_hold_files(viewer: Viewer) -> bool:
    """§6: a PC (`Device`) and the owner's dashboard tab hold their own files. A member session (member web, phones,
    the member's extension) and the owner's extension (not a browser holder) send files only through Drive."""
    if viewer.route == "device":
        return True
    if viewer.kind == "owner" and not viewer.is_extension:
        return True
    from z_apps.services import files_send

    return files_send(viewer.owner) == "drive"


def _editable(viewer: Viewer, note: Note, secret_message: str) -> None:
    check_alive(note)
    if note.kind == Note.Kind.SECRET:
        raise NoteRefused(secret_message, field="kind")
    if not may_edit(viewer, note):
        raise READ_ONLY


def _bump(note: Note, now: Any) -> Note:
    Note.objects.filter(pk=note.pk).update(rev=note.rev + 1, updated_at=now)
    return with_details(Note.objects.filter(pk=note.pk)).get()


def _file_uuid(raw: Any, field: str = "file_id") -> uuid.UUID:
    try:
        return raw if isinstance(raw, uuid.UUID) else uuid.UUID(str(raw))
    except (TypeError, ValueError, AttributeError):
        raise NoteRefused("That file wasn't found. Attach it again.", field=field) from None


def _files_gate(viewer: Viewer) -> None:
    """Core C50 (L82 be-notes (1)): note files follow the team-chat files rule. No team chat on the plan -> 403
    `plan_feature`; the owner's "allow files" off -> the sharing-off 403 (the same answers as registering)."""
    from rest_framework.exceptions import PermissionDenied

    from z_auth import entitlements as plan
    from z_chat import files
    from z_chat.services import settings_for

    if not plan.entitlements_for(viewer.owner).has(plan.TEAM_CHAT):
        raise plan.FeatureLocked(plan.TEAM_CHAT)
    if not settings_for(viewer.owner).allow_files:
        raise PermissionDenied(files.SHARING_OFF)


def _claim(viewer: Viewer, file_id: Any, field: str = "file_id", *, note: Note | None = None) -> Any:
    """The caller's own unattached registration, locked (z_chat.files.claim), as a 400 on `field` when missing.
    With `note` (v1.8 attach rules, BD5b): a file registered with a `target` must name this note (400
    `wrong_target`), and a holder-less one must be ready in Drive (409 `upload_not_done`); `files.FileBindError`
    goes up to the view with its code."""
    from z_chat import files

    try:
        f = files.claim(viewer.owner_id, viewer.member_id if viewer.kind == "member" else None, file_id)
    except files.FileRefused as exc:
        raise NoteRefused(exc.message, field=field) from None
    if note is not None:
        files.bind(f, "note", note.pk)
    return f


def _still_drive_ok(note: Note, f: Any) -> None:
    """Wave 14 finding 5 (L69(a) timing): registration decided Drive while the owner could read the note; if the note
    went private (or dropped the owner) before the attach, a new Drive upload must not land on it. 400 `wrong_target`
    ("Attach it again."): registering again now answers `files_need_pc` / `private_note`, so the client sends it from
    a PC. A `file_ref` copy is not checked here: that is the allowed way onto a private note (L69(a))."""
    from z_chat import files

    from .access import owner_reads

    if f.store == files.STORE_DRIVE and not owner_reads(note):
        raise files.FileBindError(files.WRONG_TARGET, field="file_id", code="wrong_target", status=400)


def stop_unlinked(viewer: Viewer, f: Any) -> None:
    """A file that just left a note (removed, or a drawing's PNG replaced) stops being shared. Wave 14 finding 1: since
    BD5b a note's file can be a Drive original that others copied elsewhere with `file_ref`. Only its sender's stop
    reaches those copies (`files.stop`, v18 §3.8); another editor stops this row only, `stopped_by` "owner" for the
    owner (as a task's file removal) and "sender" for a member editor (the only other wire value, v18 §3.7.4)."""
    from z_chat import files

    member = viewer.member if viewer.kind == "member" else None
    if files.is_sender(f, viewer.owner, member):
        files.stop(f)
    elif viewer.is_owner:
        files.stop(f, by=files.STOPPED_BY_OWNER)
    else:
        files.stop(f, by=files.STOPPED_BY_SENDER, copies=False)


def _copy_ref(viewer: Viewer, note: Note, file_ref: Any) -> Any:
    """BD5b (v18 §3.8, the From Drive picker): a copy row of a ready Drive file the caller may already open, made
    for this note, then claimed like an upload. Refusals as on a chat line: 400 on `file_ref` (unknown, not openable,
    not shared any more), 400 `file_ref_not_drive`, 409 `drive_disconnected`."""
    from z_chat import files

    if viewer.kind == "owner":
        def may_open(f: Any) -> bool:
            return files.owner_may_get(viewer.owner, f)
    else:
        def may_open(f: Any) -> bool:
            return files.member_may_get(viewer.member, f)
    try:
        copy = files.copy_ref(file_ref, owner_id=viewer.owner_id, by_member=viewer.member_id, may_open=may_open,
                              target_kind="note", target_id=note.pk)
    except files.FileRefused as exc:
        if exc.code:
            raise
        raise NoteRefused(exc.message, field="file_ref") from None
    return _claim(viewer, copy.pk, "file_ref", note=note)


# --- ink (BD4, §5) --------------------------------------------------------------------------------------------------


def _int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _side(raw: Any, field: str) -> int:
    if not _int(raw) or not 1 <= raw <= INK_MAX_SIDE:
        raise NoteRefused(f"The drawing's {'width' if field == 'w' else 'height'} is 1 to {INK_MAX_SIDE} pixels.",
                          field=field)
    return raw


def parse_strokes(w_raw: Any, h_raw: Any, raw: Any) -> dict[str, Any]:
    """Stroke JSON v1 (§5): `{"v": 1, "w", "h", "bg", "strokes": [{"c", "s", "t", "p": [[x, y, pressure, ms]]}]}`.
    `raw` may be that whole object (its `w` / `h` must match) or just the strokes list. Shape and limits only: w, h
    <= 4096; <= 2,000 strokes; <= 50,000 points; integer pixels inside w x h, pressure 0-1 (kept to 2 decimals),
    ms >= 0. Returns the clean v1 object that is stored and served by `GET …/ink/`.

    Two readings, written down (review finding 6): "inside w x h" takes the edge too (0 <= x <= w, 0 <= y <= h): a pen
    on the pad's border reports x == w, and refusing the whole drawing for one border point would lose the user's
    work. The 256 KB limit is measured on the CLEAN object as stored (compact JSON, pressure at 2 decimals), not on the
    request body: what we keep and serve is what is capped; the request body itself is capped by Django's
    DATA_UPLOAD_MAX_MEMORY_SIZE."""
    w, h = _side(w_raw, "w"), _side(h_raw, "h")
    bg = "#FFFFFF"
    if isinstance(raw, dict):
        if raw.get("v") != INK_VERSION or isinstance(raw.get("v"), bool):
            raise NoteRefused("Send stroke JSON version 1.", field="strokes")
        if raw.get("w", w) != w or raw.get("h", h) != h:
            raise NoteRefused("The strokes' size must match the drawing's size.", field="strokes")
        if set(raw) - {"v", "w", "h", "bg", "strokes"}:
            raise NoteRefused(BAD_INK, field="strokes")
        bg_raw = raw.get("bg", bg)
        if not isinstance(bg_raw, str) or not COLOUR.match(bg_raw):
            raise NoteRefused("The background is a colour like #FFFFFF.", field="strokes")
        bg = bg_raw.upper()
        raw = raw.get("strokes")
    if not isinstance(raw, list):
        raise NoteRefused("Send the strokes as a list.", field="strokes")
    if len(raw) > INK_MAX_STROKES:
        raise NoteRefused(f"A drawing can have at most {INK_MAX_STROKES:,} strokes.", field="strokes")
    strokes: list[dict[str, Any]] = []
    points = 0
    for stroke in raw:
        if not isinstance(stroke, dict) or set(stroke) - {"c", "s", "t", "p"}:
            raise NoteRefused(BAD_INK, field="strokes")
        colour, width, tool, pts = stroke.get("c"), stroke.get("s"), stroke.get("t", "pen"), stroke.get("p")
        if not isinstance(colour, str) or not COLOUR.match(colour):
            raise NoteRefused("Each stroke's colour is like #111111.", field="strokes")
        if not _number(width) or not 0 < width <= INK_MAX_WIDTH:
            raise NoteRefused(f"Each stroke's width is more than 0 and at most {INK_MAX_WIDTH}.", field="strokes")
        if not isinstance(tool, str) or tool not in INK_TOOLS:
            raise NoteRefused("Each stroke is pen or highlight.", field="strokes")
        if not isinstance(pts, list) or not pts:
            raise NoteRefused("Each stroke needs its points.", field="strokes")
        points += len(pts)
        if points > INK_MAX_POINTS:
            raise NoteRefused(f"A drawing can have at most {INK_MAX_POINTS:,} points.", field="strokes")
        clean = []
        for p in pts:
            if not isinstance(p, list) or len(p) != 4:
                raise NoteRefused("Each point is [x, y, pressure, ms].", field="strokes")
            x, y, pressure, ms = p
            if not (_int(x) and _int(y) and 0 <= x <= w and 0 <= y <= h):
                raise NoteRefused("Each point is a whole pixel inside the drawing.", field="strokes")
            if not _number(pressure) or not 0 <= pressure <= 1:
                raise NoteRefused("Pressure is from 0 to 1.", field="strokes")
            if not _int(ms) or not 0 <= ms <= INK_MAX_MS:
                raise NoteRefused("Each point's time is whole milliseconds since the stroke began.", field="strokes")
            clean.append([x, y, round(float(pressure), 2), ms])
        strokes.append({"c": colour.upper(), "s": width, "t": tool, "p": clean})
    body = {"v": INK_VERSION, "w": w, "h": h, "bg": bg, "strokes": strokes}
    if len(json.dumps(body, separators=(",", ":"))) > INK_MAX_BYTES:
        raise NoteRefused("That drawing is too big. Clear some strokes and save again.", field="strokes")
    return body


def _thumb(raw: Any) -> bytes:
    from z_chat import files

    if raw in (None, ""):
        raise NoteRefused("Send the drawing's preview (JPEG or WebP, up to 40 KB).", field="thumb_b64")
    if not isinstance(raw, str):
        raise NoteRefused(files.BAD_THUMB, field="thumb_b64")
    try:
        data = files.decode_thumb(raw)
    except files.FileRefused as exc:
        raise NoteRefused(exc.message, field="thumb_b64") from None
    assert data is not None
    return data


def put_ink(viewer: Viewer, note_id: Any, data: Any) -> Note | None:
    """`PUT /api/notes/<id>/ink/ {"w", "h", "strokes", "thumb_b64", "png_file_id"?}` (§5): the note's drawing, as a
    whole. `png_file_id` = a registration the caller just made (claimed and marked attached like a note file); the
    same id again keeps the PNG; a different one or none stops the old PNG (it no longer shows this drawing)."""
    from z_chat import files

    with transaction.atomic():
        note = get_note(viewer, note_id, lock=True)
        if note is None:
            return None
        if not isinstance(data, dict):
            raise NoteRefused("Send the drawing as an object.")
        _editable(viewer, note, NO_SECRET_INK)
        strokes = parse_strokes(data.get("w"), data.get("h"), data.get("strokes"))
        thumb = _thumb(data.get("thumb_b64"))
        ink = NoteInk.objects.select_for_update().filter(note=note).select_related("png_file").first()
        old_png = ink.png_file if ink is not None else None
        png = None
        raw_png = data.get("png_file_id")
        if raw_png not in (None, ""):
            wanted = _file_uuid(raw_png, "png_file_id")
            if old_png is not None and old_png.pk == wanted:
                png = old_png
            else:
                _files_gate(viewer)
                if not _may_hold_files(viewer):
                    raise files_need_pc(viewer)
                png = _claim(viewer, wanted, "png_file_id", note=note)
                _still_drive_ok(note, png)
                if files.is_risky(png.name) or files.extension(png.name) != "png" or png.kind != "image":
                    raise NoteRefused(PNG_ONLY, field="png_file_id")
                files.attach_to_note(png)
        now = timezone.now()
        if ink is None:
            ink = NoteInk(note=note)
        ink.w, ink.h, ink.strokes, ink.thumb, ink.png_file, ink.updated_at = (
            strokes["w"], strokes["h"], strokes, thumb, png, now)
        ink.save()
        if old_png is not None and (png is None or png.pk != old_png.pk):
            stop_unlinked(viewer, old_png)  # unlinked first, so no note event comes from the stop itself
        note = _bump(note, now)
        events.note_upsert(note, "ink", viewer)
        return note


def get_ink(viewer: Viewer, note_id: Any) -> dict[str, Any] | None:
    """`GET /api/notes/<id>/ink/`: the stroke JSON v1, or None (404) when not in the audience or no drawing."""
    note = get_note(viewer, note_id)
    if note is None:
        return None
    ink = NoteInk.objects.filter(note=note).values_list("strokes", flat=True).first()
    return ink if ink is not None else None


def get_thumb(viewer: Viewer, note_id: Any) -> tuple[bytes, str] | None:
    """`GET /api/notes/<id>/ink/thumb/`: the preview's bytes and type, or None (404)."""
    from z_chat import files

    note = get_note(viewer, note_id)
    if note is None:
        return None
    thumb = NoteInk.objects.filter(note=note).values_list("thumb", flat=True).first()
    if not thumb:
        return None
    data = bytes(thumb)
    return data, files.sniff_thumb(data) or "application/octet-stream"


# --- files (BD5a, §6) -----------------------------------------------------------------------------------------------


def _make_room(note: Note, now: Any) -> int:
    """Before a file is linked: how many of the note's files can still be opened (`z_chat.files.state == ok`; only
    these count toward the 20), after dropping the oldest dead links (stopped / lost / old) beyond
    FILE_LINKS_PER_NOTE - 1, so the new one fits under the total cap. Dead files are already unshared: unlinking them
    sends nothing of its own (the caller's `note.upsert` carries the new list)."""
    from z_chat import files

    links = list(NoteFile.objects.filter(note=note).select_related("file").order_by("added_at", "pk"))
    usable = [nf for nf in links if files.state(nf.file, now) == files.STATE_OK]
    extra = len(links) - (FILE_LINKS_PER_NOTE - 1)
    if extra > 0 and len(usable) < FILES_PER_NOTE:
        dead = [nf.pk for nf in links if files.state(nf.file, now) != files.STATE_OK][:extra]
        NoteFile.objects.filter(pk__in=dead).delete()
    return len(usable)


def add_file(viewer: Viewer, note_id: Any, data: Any) -> Note | None:
    """`POST /api/notes/<id>/files/ {"file_id"} | {"file_ref"}` (§6): claim the caller's own registration (< 1 hour
    unattached; 24 hours for a Drive upload), mark it attached to the note, link it; or (BD5b) a copy of a ready
    Drive file the caller may open (`file_ref`). Exactly one of the two. 403 `files_need_pc` for a caller without a
    file holder while Drive is off (R4)."""
    from z_chat import files

    with transaction.atomic():
        note = get_note(viewer, note_id, lock=True)
        if note is None:
            return None
        if not isinstance(data, dict):
            raise NoteRefused("Send the file as an object.")
        _editable(viewer, note, NO_SECRET_FILES)
        _files_gate(viewer)
        if not _may_hold_files(viewer):
            raise files_need_pc(viewer)
        has_id, has_ref = data.get("file_id") not in (None, ""), data.get("file_ref") not in (None, "")
        if has_id and has_ref:
            raise NoteRefused("Send file_id or file_ref, not both.", field="file_ref")
        if not has_id and not has_ref:
            raise NoteRefused("Pick a file to add.", field="file_id")
        field = "file_ref" if has_ref else "file_id"
        if has_ref:
            f = _copy_ref(viewer, note, _file_uuid(data.get("file_ref"), "file_ref"))
        else:
            f = _claim(viewer, _file_uuid(data.get("file_id")), note=note)
            _still_drive_ok(note, f)
        if files.is_risky(f.name):
            raise NoteRefused(RISKY, field=field)
        now = timezone.now()
        if _make_room(note, now) >= FILES_PER_NOTE:
            raise NoteRefused(f"A note holds at most {FILES_PER_NOTE} files.", field=field)
        files.attach_to_note(f)
        NoteFile.objects.create(note=note, file=f, added_by_kind=viewer.kind,
                                added_by_member=viewer.member if viewer.kind == "member" else None, added_at=now)
        note = _bump(note, now)
        events.note_upsert(note, "file_added", viewer)
        return note


def remove_file(viewer: Viewer, note_id: Any, file_id: Any) -> Note | None:
    """`DELETE /api/notes/<id>/files/<file_id>/` (§6): anyone who may edit the note. The file leaves the note and
    stops being shared (`stop_unlinked`: its copies elsewhere only when the sender removes it). None (404) when the
    note or that file of it isn't there for the caller."""
    from z_chat.models import ChatFile

    with transaction.atomic():
        note = get_note(viewer, note_id, lock=True)
        if note is None:
            return None
        check_alive(note)
        try:
            pk = _file_uuid(file_id)
        except NoteRefused:
            return None
        link = NoteFile.objects.select_for_update().filter(note=note, file_id=pk).first()
        if link is None:
            return None
        if not may_edit(viewer, note):
            raise READ_ONLY
        link.delete()
        f = ChatFile.objects.select_for_update().filter(pk=pk).first()
        if f is not None:
            stop_unlinked(viewer, f)  # unlinked first: the stop sends no second note event
        note = _bump(note, timezone.now())
        events.note_upsert(note, "file_removed", viewer)
        return note
