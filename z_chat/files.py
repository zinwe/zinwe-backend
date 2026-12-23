"""
v1.5 file sharing in chat, round 2 (owner, 9 Nov 2026): FILES STAY ON THE SENDER'S DEVICE.

Our server never stores a file. The sender registers it (POST /api/chat/files/ or /api/devices/chat/files/, JSON: name,
size, type, its own pointer `local_ref`, a tiny preview), then sends a line with its `file_id` on any of the four chat
POSTs (group / direct line, owner -> member and member -> owner admin chat), exactly as in round 1. To download, a
receiver asks for a ticket (POST .../files/<id>/ticket/): Django runs the access check and signs a GET ticket; the
bytes then stream from the holder (the Windows PC, or the owner's browser tab) through the relay (z_relay.app, memory
only) to the receiver. The holder keeps a long-poll open with its SERVE ticket (GET .../files/serve-ticket/).

A file is downloadable while it isn't stopped (the sender stopped sharing it), isn't gone (the holder found the local
file changed, moved or deleted), its line isn't deleted (the row goes with it) and it is less than FILE_KEEP_DAYS old.
The size limit is the plan's `file_max_mb` (z_auth). The clean-up job only marks too-old files and deletes
registrations never attached within an hour: there is nothing on disk.

Privacy (owner decision, FINAL): the owner never reaches a file of a direct chat between members (404, like the chat).

v1.7 (TASK-07, contract tasks 6.6, be-tasks D5): a file can also sit on a task (`ChatFile.task`, the third attach
target; `z_devices.task_service.attach`). Who may get it follows who may see the task: the owner, the files of their
assigned tasks and of personal tasks they can read (`owner_can_read`), never a `private` one; a member, the files of
tasks they are on and of their own personal tasks (plus, as for every file, the ones they shared themselves).

v1.8 (Google Drive, spec v18 §3.1, §3.6, §3.7; items Z3b, Z4a, Z5): a file may also live in the company's Google Drive
(`store = "drive"`). Then the uploader PUTs its bytes straight to Google (our server only opens the session,
z_drive.uploads) and receivers download through the relay's Drive route with a `drive` ticket (no holder). A file is
registered for one place (`target_*`, bound at register and checked at attach, `bind`), so a file first shared in a
direct chat or on a private task never reaches Drive (DR7). State rules for a Drive file that is `ready`: no end date
(`ends_at` None, never pruned), and the holder losing its own copy (`gone_at`) changes nothing (the Drive copy still
opens); `drive_state = missing` shows as `gone`. Every other file follows the v1.7 rules unchanged. Each state change
(stop, gone, Drive ready / failed / missing) stamps `state_at` and tells the line's audience (G3, `_line_changed`).
"""
from __future__ import annotations

import base64
import binascii
import os
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from z_relay import tickets

from .models import ChatFile, ChatMessage

FILE_KEEP_DAYS = 30  # it is the sender's disk, not ours
UNATTACHED_LIFETIME = timedelta(hours=1)
# v1.8 (v18 §3.6): a holder-less Drive upload (a phone, member web, the owner's phone) waits up to a day for its
# bytes to reach Google on a slow line before it must be attached.
DRIVE_UNATTACHED_LIFETIME = timedelta(hours=24)
MAX_WAITING = 30  # registered, not attached yet, per sender
NAME_MAX = 200
CAPTION_MAX = 4000
LOCAL_REF_MAX = 500
THUMB_MAX_BYTES = 40 * 1024
SHARED_LIST_MAX = 200

IMAGE_EXTS = frozenset({"jpg", "jpeg", "png", "gif", "webp", "bmp", "heic", "heif", "avif", "tif", "tiff"})
VIDEO_EXTS = frozenset({"mp4", "m4v", "mov", "avi", "mkv", "webm", "wmv", "3gp", "mpg", "mpeg"})
AUDIO_EXTS = frozenset({"mp3", "wav", "m4a", "aac", "ogg", "oga", "opus", "flac", "wma"})
DOCUMENT_EXTS = frozenset({
    "pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "csv", "rtf", "odt", "ods", "odp", "md",
})
# CHAT-04 (v1.7 D8, DECISIONS L34): a voice note is a chat file the recorder registers with `voice_note: true`. It
# stays on the sender's device like every file (no storage change); the server checks the type and the length.
VOICE_MIMES = frozenset({"audio/webm", "audio/ogg", "audio/mp4"})
VOICE_MAX_SECONDS = 120  # 2 minutes (L34); `duration_s` is stored rounded, so 120.4 s passes and 120.5 s does not
# The names a voice note may have: a recorder's sound file (finding be-int17 #5/#10: `voice_note` never makes a
# program or any other file "audio", whatever MIME type it claims).
VOICE_EXTS = frozenset({"webm", "ogg", "oga", "opus", "m4a", "mp4"})
# Containers that hold sound or pictures: with an `audio/*` type from the allow-list they are audio, not video.
AUDIO_CONTAINER_EXTS = frozenset({"webm", "mp4", "ogg"})
RISKY_EXTS = frozenset({
    "exe", "msi", "bat", "cmd", "com", "scr", "ps1", "vbs", "vbe", "js", "jse", "wsf", "hta", "lnk", "reg", "jar",
    "appx", "msix",
})
# What the relay may show inline (?inline=1): pictures and videos a browser plays, and PDFs. SVG never.
INLINE_TYPES = {
    "jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp",
    "bmp": "image/bmp", "avif": "image/avif",
    "mp4": "video/mp4", "m4v": "video/mp4", "webm": "video/webm", "mov": "video/quicktime",
    "pdf": "application/pdf",
}

# Copy (BRIEF2 section 6 and round 1): use exactly.
TOO_BIG = "Files can be up to {limit} on your plan."
EMPTY = "That file is empty."
SHARING_OFF = "Your admin has turned off file sharing."
TOO_MANY = "Too many files waiting. Send or remove some first."
NOT_FOUND = "That file wasn't found. Attach it again."
NOT_SHARED = "This file isn't shared any more."
NO_EDIT = "A file can't be edited. Delete it and send it again."
BAD_THUMB = "The preview must be a JPEG or WebP picture of up to 40 KB."
BAD_SHA = "A SHA-256 is 64 hex characters."
SHA_CHANGED = "The file changed. Share it again."
BAD_BROWSER = "Not a valid browser id."
VOICE_BAD_TYPE = "A voice note is WebM, Ogg or MP4 audio."
VOICE_NO_LENGTH = "Say how long the voice note is."
VOICE_TOO_LONG = "A voice note can be up to 2 minutes."
WRONG_TARGET = "Attach it again."
UPLOAD_NOT_DONE = "This file is still uploading to Google Drive."
DRIVE_DISCONNECTED = "This file is in the company's Google Drive, which isn't connected now."
DRIVE_NOT_READY = "This file isn't in Google Drive yet."

# v1.8 store / drive_state words (spec v18 §3.1).
STORE_PC = "pc"
STORE_DRIVE = "drive"
DRIVE_REQUESTED = "requested"
DRIVE_UPLOADING = "uploading"
DRIVE_READY = "ready"
DRIVE_FAILED = "failed"
DRIVE_MISSING = "missing"
STOPPED_BY_SENDER = "sender"
STOPPED_BY_OWNER = "owner"

OWNER_ROUTE = "/api/chat/files/{id}/"
DEVICE_ROUTE = "/api/devices/chat/files/{id}/"
# member-api §2.4: the member apps' file routes (phone, member web). Served once the member chat routes ship.
MEMBER_ROUTE = "/api/member/chat/files/{id}/"
ROUTES = {"owner": OWNER_ROUTE, "device": DEVICE_ROUTE, "member": MEMBER_ROUTE}

STATE_OK = "ok"
STATE_STOPPED = "stopped"
STATE_GONE = "gone"
STATE_OLD = "old"


class FileRefused(Exception):
    """A 400 on `field` (or a 403 when `forbidden`). v1.8: with a `code` it is answered `{"code", "detail"}` with
    `status` (core §3.13 shape), e.g. 400 `wrong_target`, 409 `upload_not_done`."""

    def __init__(self, message: str, field: str = "file", forbidden: bool = False, *, code: str = "",
                 status: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.forbidden = forbidden
        self.code = code
        self.status = status

    def body(self) -> dict[str, Any]:
        if self.code:
            return {"code": self.code, "detail": self.message}
        if self.forbidden:
            return {"detail": self.message}
        return {self.field: [self.message]}

    def http_status(self) -> int:
        if self.code:
            return self.status
        return 403 if self.forbidden else 400


class FileBindError(FileRefused):
    """v1.8 (v18 §3.6 "Attach rules"): the claimed file can't go here. Raised by `bind`; callers let it through to the
    view untouched so its code reaches the client (400 `wrong_target`, 409 `upload_not_done`)."""


# --- Names, kinds, sizes -----------------------------------------------------------------------------------------


_WINDOWS_BAD = re.compile(r'[<>:"|?*]')
_SHA = re.compile(r"^[0-9a-fA-F]{64}$")


def safe_name(raw: str | None) -> str:
    """A plain base name: no folders, no control or direction characters, nothing Windows refuses, at most 200."""
    name = (raw or "").replace("\\", "/").split("/")[-1]
    name = unicodedata.normalize("NFC", name)
    name = "".join(ch for ch in name if unicodedata.category(ch)[0] != "C")  # control, format (RTL override), ...
    name = _WINDOWS_BAD.sub("_", name).strip().rstrip(". ")
    if name in ("", ".", ".."):
        name = "file"
    if len(name) > NAME_MAX:
        stem, ext = os.path.splitext(name)
        ext = ext[:20]
        name = stem[: NAME_MAX - len(ext)] + ext
    return name


def extension(name: str) -> str:
    return os.path.splitext(name)[1][1:].lower()


def is_risky(name: str) -> bool:
    return extension(name) in RISKY_EXTS


def base_mime(mime: str) -> str:
    """The type without its parameters, lower case: "audio/webm;codecs=opus" -> "audio/webm"."""
    return (mime or "").split(";", 1)[0].strip().lower()


def voice_note_duration(mime: str, duration: Any, name: str) -> int:
    """CHAT-04: the checks a voice note's registration gets (a sound file's name, type on the allow-list, a length of
    at most 2 minutes); returns the stored length in whole seconds (at least 1)."""
    if extension(name) not in VOICE_EXTS:
        raise FileRefused(VOICE_BAD_TYPE, field="name")
    if base_mime(mime) not in VOICE_MIMES:
        raise FileRefused(VOICE_BAD_TYPE, field="mime")
    if duration is None or duration <= 0:
        raise FileRefused(VOICE_NO_LENGTH, field="duration_s")
    seconds = int(round(duration))
    if seconds > VOICE_MAX_SECONDS:
        raise FileRefused(VOICE_TOO_LONG, field="duration_s")
    return max(seconds, 1)


def kind_for(name: str, mime: str = "") -> str:
    """image | video | audio | document | file, from the extension first, then the claimed type. A program is a file."""
    ext = extension(name)
    if ext in RISKY_EXTS:
        return ChatFile.Kind.FILE
    if ext in AUDIO_CONTAINER_EXTS and base_mime(mime) in VOICE_MIMES:
        return ChatFile.Kind.AUDIO  # a recorded voice note ("Voice note.webm", audio/webm;codecs=opus)
    for exts, kind in ((IMAGE_EXTS, ChatFile.Kind.IMAGE), (VIDEO_EXTS, ChatFile.Kind.VIDEO),
                       (AUDIO_EXTS, ChatFile.Kind.AUDIO), (DOCUMENT_EXTS, ChatFile.Kind.DOCUMENT)):
        if ext in exts:
            return kind
    mime = (mime or "").lower()
    if ext in ("svg", "svgz") or "svg" in mime:
        return ChatFile.Kind.FILE
    for prefix, kind in (("image/", ChatFile.Kind.IMAGE), ("video/", ChatFile.Kind.VIDEO),
                         ("audio/", ChatFile.Kind.AUDIO)):
        if mime.startswith(prefix):
            return kind
    return ChatFile.Kind.FILE


def inline_type(f: ChatFile) -> str:
    """The type the relay may show this file inline as (image / video / PDF), or "" (always an attachment)."""
    if f.kind not in (ChatFile.Kind.IMAGE, ChatFile.Kind.VIDEO, ChatFile.Kind.DOCUMENT):
        return ""
    found = INLINE_TYPES.get(extension(f.name), "")
    if f.kind == ChatFile.Kind.DOCUMENT and found != "application/pdf":
        return ""
    return found


def _one_decimal(value: float, unit: str) -> str:
    text = f"{value:.1f}"
    return f"{text[:-2] if text.endswith('.0') else text} {unit}"


def human_size(size: int) -> str:
    """The fallback text old clients show: 340 KB, 2.1 MB, 1.4 GB (".0" dropped)."""
    if size >= 1024 ** 3:
        return _one_decimal(size / 1024 ** 3, "GB")
    if size >= 1024 * 1024:
        return _one_decimal(size / (1024 * 1024), "MB")
    return f"{max(1, round(size / 1024))} KB"


def limit_text(max_mb: int) -> str:
    """The plan's limit in "Files can be up to N GB on your plan.": 2 GB, 1.5 GB, 500 MB."""
    if max_mb >= 1024:
        return _one_decimal(max_mb / 1024, "GB")
    return f"{max_mb} MB"


def fallback_body(f: ChatFile, caption: str) -> str:
    """The stored line body: what old clients (and reports) show for a file line."""
    text = f"\U0001F4CE {f.name} ({human_size(f.size)})"
    return f"{text}\n{caption}" if caption else text


def sniff_thumb(data: bytes) -> str | None:
    """image/jpeg or image/webp from the first bytes, or None."""
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def decode_thumb(raw: str | None) -> bytes | None:
    """thumb_b64 (plain base64 or a data: URL) -> the JPEG / WebP bytes. Refused when bad or over 40 KB."""
    if raw in (None, ""):
        return None
    text = str(raw)
    if text.startswith("data:"):
        text = text.partition(",")[2]
    if len(text) > (THUMB_MAX_BYTES * 4) // 3 + 8:
        raise FileRefused(BAD_THUMB, field="thumb_b64")
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        raise FileRefused(BAD_THUMB, field="thumb_b64") from None
    if not data or len(data) > THUMB_MAX_BYTES or sniff_thumb(data) is None:
        raise FileRefused(BAD_THUMB, field="thumb_b64")
    return data


def clean_sha(raw: str | None) -> str:
    raw = (raw or "").strip()
    if raw and not _SHA.match(raw):
        raise FileRefused(BAD_SHA, field="sha256")
    return raw.lower()


# --- Holders --------------------------------------------------------------------------------------------------------


def device_holder(device: Any) -> str:
    return f"d{device.pk}"


def browser_holder(owner_id: int, browser_id: str | None) -> str:
    if not browser_id:
        raise FileRefused("This field is required.", field="browser_id")
    if not tickets.BROWSER_ID_RE.match(browser_id):
        raise FileRefused(BAD_BROWSER, field="browser_id")
    return f"b{owner_id}.{browser_id}"


def is_owner_holder(owner_id: int, holder: str) -> bool:
    return holder.startswith(f"b{owner_id}.")


# --- Register -------------------------------------------------------------------------------------------------------


def attachable(now: datetime) -> Q:
    """Registrations still young enough to attach (v18 §3.6): 1 hour for a file a PC or browser holds, 24 hours for a
    holder-less Drive upload."""
    return (Q(holder="", created_at__gt=now - DRIVE_UNATTACHED_LIFETIME)
            | (~Q(holder="") & Q(created_at__gt=now - UNATTACHED_LIFETIME)))


def lifetime_of(f: ChatFile) -> timedelta:
    return DRIVE_UNATTACHED_LIFETIME if not f.holder else UNATTACHED_LIFETIME


def waiting(owner_id: int, by_member_id: int | None, now: datetime | None = None) -> int:
    """Registrations by this sender not attached yet (and still attachable)."""
    now = now or timezone.now()
    qs = ChatFile.objects.filter(attachable(now), owner_id=owner_id, attached_at__isnull=True)
    return qs.filter(by_member__isnull=True).count() if by_member_id is None else qs.filter(by_member_id=by_member_id).count()


def register(owner_id: int, by_member_id: int | None, holder: str, max_mb: int, data: dict[str, Any],
             **drive: Any) -> ChatFile:
    """A file the sender holds: only the record (no bytes). `data` is the validated JSON of the POST.
    v1.8: `drive` = extra fields from the Drive register (`store`, `drive_state`, `target_kind`, `target_id`,
    `target_personal`); a holder-less Drive upload has `holder = ""` and no `local_ref`."""
    size = int(data["size"])
    if size <= 0:
        raise FileRefused(EMPTY, field="size")
    if size > max_mb * 1024 * 1024:
        raise FileRefused(TOO_BIG.format(limit=limit_text(max_mb)), field="size")
    sha = clean_sha(data.get("sha256"))
    thumb = decode_thumb(data.get("thumb_b64"))
    if waiting(owner_id, by_member_id) >= MAX_WAITING:
        raise FileRefused(TOO_MANY)
    name = safe_name(data.get("name"))
    mime = (data.get("mime") or "")[:100]
    duration = data.get("duration_s")
    seconds = int(round(duration)) if duration is not None else None
    kind = kind_for(name, mime)
    if data.get("voice_note"):  # CHAT-04: a sound file's name + an allowed audio type: always audio
        seconds, kind = voice_note_duration(mime, duration, name), ChatFile.Kind.AUDIO
    now = timezone.now()
    return ChatFile.objects.create(
        id=uuid.uuid4(), owner_id=owner_id, by_member_id=by_member_id, name=name, mime=mime, size=size, sha256=sha,
        kind=kind, holder=holder, local_ref=data.get("local_ref") or "", thumb=thumb,
        width=data.get("width"), height=data.get("height"),
        duration_s=seconds,
        batch_id=data.get("batch_id"), created_at=now, expires_at=now + timedelta(days=FILE_KEEP_DAYS),
        **drive,
    )


# --- Attach -------------------------------------------------------------------------------------------------------


def claim(owner_id: int, by_member_id: int | None, file_id: Any) -> ChatFile:
    """The sender's own registration, not attached yet, still shared and attachable, locked. Inside transaction.atomic."""
    try:
        pk = file_id if isinstance(file_id, uuid.UUID) else uuid.UUID(str(file_id))
    except (TypeError, ValueError):
        raise FileRefused(NOT_FOUND, field="file_id") from None
    # A holder's lost copy blocks the attach, unless the file is ready in Drive (v18 §3.1: it still opens from there).
    qs = ChatFile.objects.select_for_update().filter(
        attachable(timezone.now()),
        Q(gone_at__isnull=True) | Q(store=STORE_DRIVE, drive_state=DRIVE_READY),
        pk=pk, owner_id=owner_id, attached_at__isnull=True, deleted_at__isnull=True, stopped_at__isnull=True,
    )
    qs = qs.filter(by_member__isnull=True) if by_member_id is None else qs.filter(by_member_id=by_member_id)
    found = qs.first()
    if found is None:
        raise FileRefused(NOT_FOUND, field="file_id")
    return found


def bind(f: ChatFile, kind: str, target_id: int | None = None, *, personal: bool | None = None) -> ChatFile:
    """v1.8 attach rules (v18 §3.6), for a claimed file about to go to (`kind`, `target_id`):
    - a file registered with a `target` must be attached exactly there (else 400 `wrong_target`); for `new_task` the
      created task's kind must match `target_personal` (`personal` = the new task is a personal one);
    - a holder-less file (nobody keeps the bytes) must be `ready` in Drive first (else 409 `upload_not_done`).
    A file registered without a target (an old client, v1.7) is not bound: nothing changes for it."""
    if f.target_kind:
        if f.target_kind == "new_task":
            same = kind == "new_task" and bool(f.target_personal) == bool(personal)
        else:
            same = f.target_kind == kind and f.target_id == target_id
        if not same:
            raise FileBindError(WRONG_TARGET, field="file_id", code="wrong_target", status=400)
    if not f.holder and not is_drive_ready(f):
        raise FileBindError(UPLOAD_NOT_DONE, field="file_id", code="upload_not_done", status=409)
    return f


def clean_caption(text: str | None) -> str:
    return (text or "").strip()[:CAPTION_MAX]


def keep_until(f: ChatFile) -> datetime | None:
    """`expires_at` once attached: none for a file that is ready in Drive (DR10), else today's 30 days."""
    if is_drive_ready(f):
        return None
    return f.expires_at or f.created_at + timedelta(days=FILE_KEEP_DAYS)


def attach(f: ChatFile, caption: str, *, line: Any = None, message: Any = None) -> ChatFile:
    """Tie a claimed registration to the line just posted."""
    at = (line or message).created_at or timezone.now()
    values = {
        "chat_line": line, "member_message": message, "caption": caption, "attached_at": at,
        "expires_at": keep_until(f),
    }
    # Conditional: a second attach of the same file (a race the row lock doesn't cover on SQLite) changes nothing.
    if ChatFile.objects.filter(pk=f.pk, attached_at__isnull=True).update(**values) != 1:
        raise FileRefused(NOT_FOUND, field="file_id")
    for k, v in values.items():
        setattr(f, k, v)
    return f


def attach_to_note(f: ChatFile) -> ChatFile:
    """v1.9 BD5a (specs/v19.md §6): tie a claimed registration to a note (a file in a note, or a drawing's PNG). Like
    `attach()` but with no line: the link lives in z_notes (`NoteFile`, `NoteInk.png_file`), so z_chat needs no
    migration. Sets `attached_at` (the hourly prune no longer deletes it as unsent) and `expires_at` (30 days, the chat
    rule, Q29; none for a file that is ready in Drive, v1.9 BD5b: "Drive files follow v1.8", DR10). Inside the
    caller's transaction, right after `claim()` (and `bind()` for a file registered with a `note` target)."""
    now = timezone.now()
    values = {"attached_at": now, "expires_at": keep_until(f)}
    # Conditional, as attach(): a second attach of the same registration (a race on SQLite) changes nothing.
    if ChatFile.objects.filter(pk=f.pk, attached_at__isnull=True).update(**values) != 1:
        raise FileRefused(NOT_FOUND, field="file_id")
    for k, v in values.items():
        setattr(f, k, v)
    return f


def _note_access(f: ChatFile, *, owner: Any = None, member: Any = None) -> bool | None:
    """v1.9 BD5a (§6): a file in a note or a note's drawing PNG is reachable by the note's audience only (z_notes).
    None = not a note's file (the other rules decide). Only an attached file with no line, message or task can be one,
    so other files cost no query."""
    if f.attached_at is None or f.task_id or f.chat_line_id or f.member_message_id:
        return None
    from z_notes.access import file_access

    return file_access(f, owner=owner, member=member)


def file_of(obj: Any) -> ChatFile | None:
    """The file on a ChatMessage or z_devices.Message (reverse one-to-one), or None."""
    if obj is None:
        return None
    try:
        return obj.chat_file
    except ObjectDoesNotExist:
        return None


def drop(obj: Any) -> None:
    """The line was deleted: its file record goes too."""
    f = file_of(obj)
    if f is not None:
        f.delete()
        try:
            del obj._state.fields_cache["chat_file"]
        except (AttributeError, KeyError):
            pass


# --- State + JSON ---------------------------------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


def is_drive_ready(f: ChatFile) -> bool:
    """The bytes are in the company's Google Drive (v18 §3.1): no end date, a lost holder copy doesn't matter."""
    return getattr(f, "store", STORE_PC) == STORE_DRIVE and getattr(f, "drive_state", "") == DRIVE_READY


def ends_at(f: ChatFile) -> datetime | None:
    """When the file stops opening: None for a Drive file that is ready (DR10); else the 30-day rule."""
    if is_drive_ready(f):
        return None
    return f.expires_at or f.created_at + timedelta(days=FILE_KEEP_DAYS)


def state(f: ChatFile, now: datetime | None = None) -> str:
    """ok | stopped | gone | old (in that order of precedence). v1.8: a Drive file gone from Drive (`missing`) is
    gone; a ready Drive file ignores its holder's lost copy and never grows old."""
    if f.stopped_at is not None:
        return STATE_STOPPED
    if getattr(f, "drive_state", "") == DRIVE_MISSING:
        return STATE_GONE
    ready = is_drive_ready(f)
    if f.gone_at is not None and not ready:
        return STATE_GONE
    end = ends_at(f)
    if f.deleted_at is not None or (end is not None and end <= (now or timezone.now())):
        return STATE_OLD
    return STATE_OK


def is_available(f: ChatFile, now: datetime | None = None) -> bool:
    return state(f, now) == STATE_OK


def sender_name(f: ChatFile) -> str:
    from .services import owner_name

    if f.by_member_id is not None:
        return f.by_member.name if f.by_member else ""
    return owner_name(f.owner)


def first_name(name: str) -> str:
    return name.split()[0] if name.split() else ""


def _route(f: ChatFile, route: str) -> str:
    return ROUTES[route].format(id=f.pk)


def _abs(request: Any, path: str) -> str:
    return request.build_absolute_uri(path) if request is not None else path


def drive_view(f: ChatFile, request: Any = None) -> tuple[dict[str, str] | None, bool]:
    """(`drive` of FileJSON, opens-anywhere) for this file (v18 §3.7.4). `drive.state` "off" = ready in a Drive that
    is not reachable now (disconnected, broken, or another Google account than the one connected). Only a `ready`
    file reads the connection (once per request: `z_drive.status.brief`), so a PC file costs no query."""
    drive_state = getattr(f, "drive_state", "")
    if not drive_state:
        return None, False
    if drive_state != DRIVE_READY or getattr(f, "store", STORE_PC) != STORE_DRIVE:
        return {"state": drive_state}, False
    from z_drive.status import brief

    connected, sub = brief(f.owner_id, request)
    reachable = connected and bool(f.drive_sub) and f.drive_sub == sub
    return {"state": DRIVE_READY if reachable else "off"}, reachable


def opens(f: ChatFile, st: str, anywhere: bool) -> str:
    """`anywhere` (a ready Drive file of the connected account), `holder_online` (a holder that still has it), `no`."""
    if st != STATE_OK:
        return "no"
    if anywhere:
        return "anywhere"
    if f.holder and f.gone_at is None:
        return "holder_online"
    return "no"


def file_json(f: ChatFile | None, request: Any = None, device: bool = False,
              viewer_member_id: int | None = None, route: str | None = None) -> dict[str, Any] | None:
    """FileJSON (BRIEF2 section 2). Routes are the device ones for the Zinwe window, the owner ones otherwise.
    `mine` = the viewer shared it (the owner: by_member is null; a member: by_member is them).
    `route` (member-api §2.4) = "owner" | "device" | "member"; when omitted, `device` picks owner or device.
    v1.8 (v18 §3.7.4, every route and event): `store`, `drive`, `opens`, `state_at`, `stopped_by` (additive; a ready
    Drive file has `expires_at` null). Never a Drive id, never a session URL."""
    if f is None:
        return None
    if route is None:
        route = "device" if device else "owner"
    if route not in ROUTES:
        raise ValueError(f"unknown file route {route!r}")
    by_member = route != "owner"
    now = timezone.now()
    st = state(f, now)
    available = st == STATE_OK
    name = sender_name(f)
    has_thumb = f.thumb is not None and len(f.thumb) > 0
    mine = (f.by_member_id is not None and f.by_member_id == viewer_member_id) if by_member else f.by_member_id is None
    drive, anywhere = drive_view(f, request)
    return {
        "id": str(f.pk), "name": f.name, "size": f.size, "mime": f.mime, "kind": f.kind, "caption": f.caption,
        "risky": is_risky(f.name), "batch_id": str(f.batch_id) if f.batch_id else None,
        "width": f.width, "height": f.height, "duration_s": f.duration_s,
        "thumb_url": _abs(request, _route(f, route) + "thumb/") if has_thumb and available else None,
        "sender": {"name": name, "first_name": first_name(name)},
        "mine": mine, "available": available, "state": st, "created_at": _iso(f.created_at),
        # Round 1 fields, kept for parsing.
        "expires_at": _iso(ends_at(f)), "expired": not available,
        # v1.8 (Drive).
        "store": getattr(f, "store", STORE_PC) or STORE_PC, "drive": drive, "opens": opens(f, st, anywhere),
        "state_at": _iso(getattr(f, "state_at", None)), "stopped_by": getattr(f, "stopped_by", "") or None,
    }


# --- Access -------------------------------------------------------------------------------------------------------


def find(file_id: Any) -> ChatFile | None:
    return (
        ChatFile.objects.filter(pk=file_id)
        .select_related("chat_line__conversation__owner", "member_message", "owner", "by_member")
        .first()
    )


def owner_may_get(user: Any, f: ChatFile) -> bool:
    """The owner: files in their groups, in their admin chats, and their own. NEVER a direct chat's file."""
    from . import services

    if f.owner_id != user.pk:
        return False
    if f.task_id:
        from z_devices.task_service import owner_visible

        return owner_visible(user).filter(pk=f.task_id).exists()
    if f.chat_line_id:
        line = f.chat_line
        conv = line.conversation
        if conv.kind != services.GROUP or conv.owner_id != user.pk:
            return False
        return services.visible_lines(conv, None).filter(pk=line.pk, deleted_at__isnull=True).exists()
    if f.member_message_id:
        return f.member_message.owner_id == user.pk
    in_note = _note_access(f, owner=user)  # BD5a: before the "own file" fallback (§6)
    if in_note is not None:
        return in_note
    return f.by_member_id is None


def member_may_get(member: Any, f: ChatFile) -> bool:
    """A member: files in chats they can see (same as visible_lines), their own admin-chat lines, their own files."""
    from . import services

    if member is None or f.owner_id != member.owner_id:
        return False
    if f.task_id:
        from z_devices.task_service import member_visible

        return f.by_member_id == member.pk or member_visible(member).filter(pk=f.task_id).exists()
    if f.chat_line_id:
        line = f.chat_line
        found = services.conversation_for_member(member, line.conversation_id)
        if found is None:
            return False
        conv, row = found
        return services.visible_lines(conv, row).filter(pk=line.pk, deleted_at__isnull=True).exists()
    if f.member_message_id:
        return f.member_message.member_id == member.pk
    in_note = _note_access(f, member=member)  # BD5a: before the "own file" fallback (§6)
    if in_note is not None:
        return in_note
    return f.by_member_id == member.pk


def is_sender(f: ChatFile, owner: Any, member: Any) -> bool:
    """Stop sharing: only who shared it (the owner for their own files; a member from any of their PCs)."""
    if member is not None:
        return f.owner_id == member.owner_id and f.by_member_id == member.pk
    return f.owner_id == owner.pk and f.by_member_id is None


def is_registrant(f: ChatFile, owner: Any, member: Any) -> bool:
    """v1.8 Drive upload calls (session / done / failed): who registered it (the same person on any of their PCs,
    phones or browsers)."""
    return is_sender(f, owner, member)


def is_holder(f: ChatFile, owner: Any, device: Any) -> bool:
    """PATCH: only the device / browser that holds it (any browser of the owner for the owner's own files)."""
    if device is not None:
        return f.holder == device_holder(device)
    return f.owner_id == owner.pk and f.by_member_id is None and is_owner_holder(owner.pk, f.holder)


# --- Holder changes -----------------------------------------------------------------------------------------------


def _line_changed(f: ChatFile, reason: str = "file_state") -> None:
    """The file's state changed on a shown line (in this transaction). An admin chat line gets `Message.edited_at =
    now()` and `admin_chat.message.updated` (v1.7, core §3.7, DECISIONS L10). v1.8 G3 (v18 §3.10): a team chat line
    gets `chat.message.edited` with `reason: "file_state"` to the line's audience (never the owner for a direct chat);
    `ChatMessage.edited_at` stays untouched (it drives the "edited" label), clients apply only `line.file` by its
    `state_at`. A file on a task (D5/D7): the task's `attachments[].state` changed, so its `rev` goes up and
    `task.upsert` goes out (`reason`: `file_removed` when it stopped being shared, `file_state` for every other state
    change: holder lost it, Drive ready / failed / missing; tasks C36)."""
    from z_drive.status import memo

    with memo():
        _announce(f, reason)


def _announce(f: ChatFile, reason: str) -> None:
    if isinstance(getattr(f, "task_id", None), int):
        from django.db.models import F

        from z_devices import task_events
        from z_devices.models import Task

        task = Task.objects.filter(pk=f.task_id).only("pk", "owner_id", "member_id", "kind").first()
        if task is not None:
            Task.objects.filter(pk=task.pk).update(rev=F("rev") + 1, updated_at=timezone.now())
            actor = None if f.by_member_id is None else task_events.member_actor(f.by_member)
            if actor is None:
                from z_devices.work_tasks import owner_first_name

                actor = {"kind": "owner", "member_id": None, "name": owner_first_name(f.owner)}
            task_events.upsert(task.pk, reason, actor)
        return
    if f.chat_line_id:
        from z_live import events

        line = (ChatMessage.objects.select_related("conversation", "sender_member", "reply_to__sender_member",
                                                    "chat_file__by_member", "chat_file__owner")
                .filter(pk=f.chat_line_id, deleted_at__isnull=True).first())
        if line is not None:
            events.chat_line_file_state(line)
        return
    if not f.member_message_id:
        if not f.chat_line_id and f.attached_at is not None:
            # v1.9 BD5a: a note's file (or drawing PNG) changed state: the note's `files` / `ink.png` changed too.
            from z_notes.events import note_file_changed

            note_file_changed(f)
        return
    from z_devices.models import Message
    from z_live import events

    Message.objects.filter(pk=f.member_message_id).update(edited_at=timezone.now())
    message = Message.objects.select_related("owner", "member", "about_task").filter(pk=f.member_message_id).first()
    if message is not None:
        events.admin_line_updated(message)


@transaction.atomic
def patch(f: ChatFile, sha256: str | None = None, gone: bool = False) -> ChatFile:
    fields: list[str] = []
    if sha256 is not None:
        sha = clean_sha(sha256)
        if sha and f.sha256 and f.sha256 != sha:
            raise FileRefused(SHA_CHANGED, field="sha256")
        if sha and not f.sha256:
            f.sha256 = sha
            fields.append("sha256")
    shown_before = state(f)
    if gone and f.gone_at is None:
        f.gone_at = timezone.now()
        fields.append("gone_at")
    # The shown state went ok -> gone (a stopped file stays stopped; a ready Drive file still opens from Drive).
    changed = "gone_at" in fields and shown_before == STATE_OK and state(f) == STATE_GONE
    if changed:
        f.state_at = f.gone_at
        fields.append("state_at")
    if fields:
        f.save(update_fields=fields)
    if changed:
        _line_changed(f)
    return f


@transaction.atomic
def stop(f: ChatFile, by: str = STOPPED_BY_SENDER, *, copies: bool = True) -> ChatFile:
    """Stop sharing: nobody can download it any more, and its preview goes. `by` (v1.8 `stopped_by`): "sender" when
    who shared it stopped it, "owner" when the owner stopped someone else's file.

    v1.8 (v18 §3.8 "Stopping copies"): when the sender stops an ORIGINAL (`reuse_of` null), every copy made from it
    with `file_ref` stops too (each copy's line gets its own G3). The poster of a copy stopping it stops only that copy.
    The owner's Storage stop is `stop_family` (the original and every copy, `stopped_by = "owner"`).
    `copies=False`: this row only, never its copies (wave 14 finding 1: a note editor who isn't the sender removes a
    file from the note; the copies others made of it elsewhere stay shared)."""
    if f.stopped_at is None:
        _stop_one(f, by)
    if copies and by == STOPPED_BY_SENDER and getattr(f, "reuse_of_id", None) is None:
        for copy in _live_copies(f):
            _stop_one(copy, STOPPED_BY_SENDER)
    return f


def _stop_one(f: ChatFile, by: str) -> None:
    f.stopped_at = timezone.now()
    f.thumb = None
    f.state_at = f.stopped_at
    f.stopped_by = by
    f.save(update_fields=["stopped_at", "thumb", "state_at", "stopped_by"])
    _line_changed(f, reason="file_removed")


def _live_copies(root: ChatFile) -> list[ChatFile]:
    """The copies of `root` still shared, locked (inside the caller's transaction)."""
    return list(ChatFile.objects.select_for_update().filter(reuse_of_id=root.pk, stopped_at__isnull=True)
                .select_related("owner", "by_member").order_by("created_at", "id"))


@transaction.atomic
def stop_family(f: ChatFile, by: str = STOPPED_BY_OWNER) -> ChatFile:
    """The owner's Storage stop (v18 §3.9.4): the original of `f` and every copy of it, `stopped_by = by`."""
    root_id = getattr(f, "reuse_of_id", None) or f.pk
    root = ChatFile.objects.select_for_update().select_related("owner", "by_member").get(pk=root_id)
    if root.stopped_at is None:
        _stop_one(root, by)
    for copy in _live_copies(root):
        _stop_one(copy, by)
    if root.pk == f.pk:
        return root
    f.refresh_from_db()
    return f


# --- Reuse a Drive file (v18 §3.8: `file_ref`, `attachment_refs`) ---------------------------------------------------

REF_NOT_DRIVE = "Only a file in Google Drive can be shared again this way. Send it from your device."
BOTH_FILE_AND_REF = "Send file_id or file_ref, not both."


def root_of(f: ChatFile) -> int | Any:
    return getattr(f, "reuse_of_id", None) or f.pk


def copy_ref(file_ref: Any, *, owner_id: int, by_member: Any, may_open: Any, target_kind: str,
             target_id: int | None = None, target_personal: bool | None = None) -> ChatFile:
    """v1.8 (v18 §3.8): a COPY ROW of a Drive file the caller may already open, made for one new place (a line, a task
    attach or a task create, inside that call's transaction). Same name, size, kind, preview, sha256 and Drive file;
    `holder = ""`, `store = drive`, `ready`, no end date; `by_member` = the caller; `reuse_of` = the original (root);
    `target_*` = this place (so `bind` passes). Nothing is read from or written to Google.

    Refused: an id that isn't a file the caller can open, or one never attached anywhere -> 400 on `file_ref` (nothing
    leaks); a file that isn't shared any more -> 400 on `file_ref`; a file kept on a PC (or still uploading) -> 400
    `file_ref_not_drive`; a ready Drive file in a Drive that isn't reachable now (disconnected, broken, another
    Google account) -> 409 `drive_disconnected`. A copy into a direct chat or a private task is allowed: its bytes
    are already in the company's Drive and the owner already saw the original (§2 rule 2: that place is still never listed to the owner)."""
    try:
        pk = file_ref if isinstance(file_ref, uuid.UUID) else uuid.UUID(str(file_ref))
    except (TypeError, ValueError):
        raise FileRefused(NOT_FOUND, field="file_ref") from None
    ref = (ChatFile.objects.select_related("chat_line__conversation__owner", "member_message", "owner", "by_member")
           .filter(pk=pk, owner_id=owner_id).first())
    # Never an unattached registration: it isn't shared anywhere yet, and the clean-up deletes it (and trashes its
    # Drive upload) after 24 h, which would leave every copy pointing at a trashed file. Same answer as not found.
    if ref is None or ref.attached_at is None or not may_open(ref):
        raise FileRefused(NOT_FOUND, field="file_ref")
    st = state(ref)
    if st != STATE_OK:
        raise FileRefused(NOT_SHARED, field="file_ref")
    if not is_drive_ready(ref):
        raise FileRefused(REF_NOT_DRIVE, field="file_ref", code="file_ref_not_drive", status=400)
    _, reachable = drive_view(ref)
    if not reachable:
        raise FileRefused(DRIVE_DISCONNECTED, field="file_ref", code="drive_disconnected", status=409)
    now = timezone.now()
    by_member_id = getattr(by_member, "pk", by_member)
    return ChatFile.objects.create(
        id=uuid.uuid4(), owner_id=owner_id, by_member_id=by_member_id, name=ref.name, mime=ref.mime, size=ref.size,
        sha256=ref.sha256, kind=ref.kind, holder="", local_ref="", thumb=ref.thumb, width=ref.width,
        height=ref.height, duration_s=ref.duration_s, created_at=now, expires_at=None,
        store=STORE_DRIVE, drive_state=DRIVE_READY, drive_file_id=ref.drive_file_id, drive_sub=ref.drive_sub,
        drive_md5=ref.drive_md5, drive_uploaded_at=ref.drive_uploaded_at, state_at=now,
        target_kind=target_kind, target_id=target_id, target_personal=target_personal, reuse_of_id=root_of(ref),
    )


def drive_state_changed(f: ChatFile) -> None:
    """v1.8 Z5: a Drive state change (ready / failed / missing) the caller just saved, `state_at` included: tell the
    line's audience (G3, admin chat update, or `task.upsert` reason `file_state`). Unattached files tell nobody."""
    if f.attached_at is None:
        return
    _line_changed(f, reason="file_state")


# --- Tickets -------------------------------------------------------------------------------------------------------


def relay_base(request: Any) -> str:
    """Where the relay is: ZINWE_RELAY_BASE when set (local dev: the relay's own port), else this host."""
    base = (getattr(settings, "ZINWE_RELAY_BASE", "") or "").rstrip("/")
    if base:
        return base
    return request.build_absolute_uri("/").rstrip("/")


def ticket_json(f: ChatFile, request: Any) -> dict[str, Any]:
    """POST .../files/<id>/ticket/ -> {url, inline_url, status_url, expires_at} (the GET ticket lives 15 minutes)."""
    t = quote(tickets.make_get(str(f.pk), f.size, f.name, f.holder, first_name(sender_name(f)), inline_type(f)),
              safe="")
    base = relay_base(request)
    url = f"{base}/relay/file/{f.pk}?t={t}"
    return {
        "url": url, "inline_url": f"{url}&inline=1", "status_url": f"{base}/relay/status/{f.pk}?t={t}",
        "expires_at": _iso(timezone.now() + timedelta(seconds=tickets.GET_MAX_AGE)),
    }


def drive_ticket_json(f: ChatFile, request: Any) -> dict[str, Any]:
    """v1.8 (v18 §3.7.2): the same answer shape, pointing at the relay's Drive route. The ticket has no holder key and
    never the Drive id; the relay gets a token from Django per download (and Django re-checks the file then)."""
    t = quote(tickets.make_drive(str(f.pk), f.size, f.name, first_name(sender_name(f)), inline_type(f)), safe="")
    base = relay_base(request)
    url = f"{base}/relay/drive/{f.pk}?t={t}"
    return {
        "url": url, "inline_url": f"{url}&inline=1", "status_url": f"{base}/relay/status/{f.pk}?t={t}",
        "expires_at": _iso(timezone.now() + timedelta(seconds=tickets.DRIVE_MAX_AGE)),
    }


def ticket_for(f: ChatFile, request: Any) -> tuple[int, dict[str, Any]]:
    """The ticket route after its access check (v18 §3.7.2 order): (2) stopped / old / gone -> 410; (3) a ready Drive
    file of the connected account -> a Drive ticket; (4) a holder that still has it -> today's holder ticket; (5) else
    409 `drive_disconnected` (ready in a Drive we can't reach now) or `drive_not_ready` (still uploading / failed)."""
    if not is_available(f):
        return 410, {"detail": NOT_SHARED}
    _, anywhere = drive_view(f, request)
    if anywhere:
        return 200, drive_ticket_json(f, request)
    if f.holder and f.gone_at is None:
        return 200, ticket_json(f, request)
    if is_drive_ready(f):
        return 409, {"code": "drive_disconnected", "detail": DRIVE_DISCONNECTED}
    return 409, {"code": "drive_not_ready", "detail": DRIVE_NOT_READY}


def serve_ticket_json(holder: str, request: Any) -> dict[str, Any]:
    """GET .../files/serve-ticket/ -> {ticket, wait_url, push_base, expires_at} (lives 24 hours; refresh it)."""
    ticket = tickets.make_serve(holder)
    base = relay_base(request)
    return {
        "ticket": ticket, "wait_url": f"{base}/relay/wait?t={quote(ticket, safe='')}", "push_base": f"{base}/relay/push/",
        "expires_at": _iso(timezone.now() + timedelta(seconds=tickets.SERVE_MAX_AGE)),
    }


# --- Shared by me -------------------------------------------------------------------------------------------------


def _chat_json(f: ChatFile, member: Any) -> dict[str, Any] | None:
    from . import services

    if f.chat_line_id:
        conv = f.chat_line.conversation
        if conv.kind == services.GROUP:
            return {"kind": "group", "id": conv.pk, "name": conv.name}
        other = next((p for p in conv.people.all() if member is None or p.member_id != member.pk), None)
        return {"kind": "direct", "id": conv.pk, "name": other.member.name if other else ""}
    if f.member_message_id:
        msg = f.member_message
        if member is None:
            return {"kind": "admin", "id": msg.member_id, "name": msg.member.name if msg.member else ""}
        return {"kind": "admin", "id": msg.member_id, "name": services.owner_name(f.owner)}
    return None


def shared_by(owner: Any, member: Any, request: Any, device: bool, route: str | None = None) -> list[dict[str, Any]]:
    """The sender's files still shared (sent, not stopped, not too old), newest first: FileJSON plus holder, local_ref,
    sha256 and the chat it was sent in."""
    now = timezone.now()
    qs = ChatFile.objects.filter(
        Q(expires_at__gt=now) | Q(store=STORE_DRIVE, drive_state=DRIVE_READY),  # v1.8: ready Drive files never end
        owner_id=owner.pk, attached_at__isnull=False, stopped_at__isnull=True, deleted_at__isnull=True,
    ).select_related(
        "owner", "by_member", "chat_line__conversation", "member_message__member",
    ).prefetch_related("chat_line__conversation__people__member")
    qs = qs.filter(by_member__isnull=True) if member is None else qs.filter(by_member_id=member.pk)
    out = []
    for f in qs.order_by("-created_at")[:SHARED_LIST_MAX]:
        row = file_json(f, request, device, member.pk if member is not None else None, route=route)
        row.update(holder=f.holder, local_ref=f.local_ref, sha256=f.sha256, chat=_chat_json(f, member))
        out.append(row)
    return out


# --- Clean-up (manage.py run_jobs) ----------------------------------------------------------------------------------


@dataclass
class FilePruneResult:
    expired: int = 0
    unattached: int = 0
    failed: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (f"{self.expired} chat file(s) marked too old, {self.unattached} unsent registration(s) deleted, "
                f"{len(self.failed)} failed")


def prune_chat_files(now: datetime | None = None, dry_run: bool = False) -> FilePruneResult:
    """Too old (FILE_KEEP_DAYS): marked (deleted_at) and the preview dropped; the row stays so the line says "Not
    shared any more". Registrations never attached within an hour: deleted. No disk work: there is nothing on disk.
    v1.8: a ready Drive file has no `expires_at`, so it is never marked; a holder-less Drive registration is left to
    the Drive reconcile job (`z_drive.uploads.reconcile`), which trashes its Drive copy before it deletes the row.

    A task whose file went from `ok` to `old` here gets `rev` + 1 and `task.upsert` (reason `file_state`, DECISIONS
    L79 be-drive (1); was `edited` before v1.8), in the same transaction, as a stop or a lost file does
    (`_line_changed`): clients holding the task see the file as no longer available without a reload (review finding
    13). Such a file's `state_at` is set to the prune time (L79), so the G3 "newer state wins" order covers `old` too.
    Stopped or lost files keep showing that state (it wins over `old`): they send nothing and keep their `state_at`."""
    now = now or timezone.now()
    result = FilePruneResult()
    old = ChatFile.objects.filter(deleted_at__isnull=True, expires_at__lte=now).exclude(
        store=STORE_DRIVE, drive_state=DRIVE_READY)
    result.expired = old.count()
    stale = ChatFile.objects.filter(attached_at__isnull=True, created_at__lt=now - UNATTACHED_LIFETIME).exclude(
        holder="")
    result.unattached = stale.count()
    if not dry_run:
        try:
            with transaction.atomic():
                # The rows whose SHOWN state turns ok -> old (stopped, lost or missing ones keep theirs).
                turning = old.filter(stopped_at__isnull=True).exclude(drive_state=DRIVE_MISSING).filter(
                    gone_at__isnull=True)
                task_ids = sorted(set(turning.filter(task__isnull=False).values_list("task_id", flat=True)))
                # v1.9 BD5a: note files (attached, no line / message / task) that go ok -> old, like task files.
                note_file_ids = list(turning.filter(task__isnull=True, chat_line__isnull=True,
                                                    member_message__isnull=True, attached_at__isnull=False)
                                     .values_list("pk", flat=True))
                turning.update(state_at=now)
                old.update(deleted_at=now, thumb=None)
                stale.delete()
                _tasks_files_expired(task_ids, now)
                if note_file_ids:
                    from z_notes.events import note_files_expired

                    note_files_expired(note_file_ids)
        except Exception as exc:  # noqa: BLE001 -- reported, the other jobs carry on
            result.failed.append(repr(exc))
    return result


def _tasks_files_expired(task_ids: list[int], now: datetime) -> None:
    """D5/D7: tasks whose files grew too old: `rev` + 1, `task.upsert` (reason `file_state`, L79; actor null:
    nobody did it)."""
    if not task_ids:
        return
    from django.db.models import F

    from z_devices import task_events
    from z_devices.models import Task

    for task_id in task_ids:
        if Task.objects.filter(pk=task_id).update(rev=F("rev") + 1, updated_at=now):
            task_events.upsert(task_id, "file_state", None)
