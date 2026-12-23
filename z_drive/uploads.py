"""
Uploads to the company's Google Drive (FILE-02 / BE-05, spec v18 §3.6; item Z3b) and the hourly reconcile (§3.15).

DR5: our server never carries upload bytes. It opens a Google **resumable upload session** for the file (metadata:
name, type, the Chat files or Task files folder, `appProperties {zinwe_file, zinwe_owner}` set here, so the uploader
can't change them) and gives the session URL to the one caller who uploads. The URL is never stored and never logged.
The PC, browser or phone PUTs the bytes straight to Google, then calls `done` with the Drive id it got back; the
server checks that Drive file with `files.get` before the row turns `ready`.

- `open_session(owner_id, f, access, origin)`: one session (the folder is made again once when it was deleted).
- `new_session(f, request)`: `POST {P}<uuid>/drive/session/` (the registrant, or the holder for a move job); at most
  5 per file (`drive_sessions`).
- `done(f, drive_file_id)`: `POST {P}<uuid>/drive/done/`, idempotent; a mismatch trashes OUR upload (only a file whose
  `appProperties.zinwe_file` is this file) and answers 400 `drive_file_mismatch`. A second upload of a file that is
  already ready (two sessions both finished) is trashed the same way and answers 409 `already_on_drive`.
- `failed(f, reason)`: `POST {P}<uuid>/drive/failed/`.
- `reconcile()`: `run_jobs`, hourly. Uploads still `uploading` 24 h after their newest session opened
  (`drive_started_at`) are looked up in Drive (found and valid -> ready; found but not valid -> that upload is trashed
  and the row failed; not found -> failed); holder-less registrations never attached within 24 h are trashed in
  Drive and deleted.

`tokens.access_token` refuses to run inside a transaction (it commits a broken connection on its own), so every
function here reads the token FIRST and only then opens its own atomic block.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from . import folders
from .config import DriveRefused
from .google import DRIVE_ID, FILE_FIELDS, GoogleError, client
from .models import DriveConnection

logger = logging.getLogger("zinwe.drive")

MAX_SESSIONS = 5
CHUNK_BYTES = 8 * 1024 * 1024  # a multiple of 256 KiB, as Google's resumable protocol asks
SESSION_LIFETIME = timedelta(days=7)  # Google keeps a resumable session about a week
STALE_UPLOAD = timedelta(hours=24)
FAILED_REASONS = ("network", "quota", "cancelled", "other")

ALREADY_ON_DRIVE = "This file is already in Google Drive."
TOO_MANY_TRIES = "This file couldn't be sent to Google Drive. Share it again."
MISMATCH = "That isn't the file Zinwe asked Google Drive for. Send it again."
NOT_STARTED = "No upload to Google Drive was started for this file."
BAD_REASON = "Choose network, quota, cancelled or other."
STAYS_ON_PC = "This file stays on the PC."
SESSION_STATES = ("uploading", "failed", "requested")


def _refused(status: int, code: str, detail: str) -> DriveRefused:
    return DriveRefused(status, code, detail)


def already_on_drive() -> DriveRefused:
    return _refused(409, "already_on_drive", ALREADY_ON_DRIVE)


def mismatch() -> DriveRefused:
    return _refused(400, "drive_file_mismatch", MISMATCH)


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def upload_origin(request: Any) -> str:
    """The page's `Origin`, only when it is on ZINWE_DRIVE_UPLOAD_ORIGINS (the portal origins + local dev)."""
    origin = (request.META.get("HTTP_ORIGIN") or "").strip() if request is not None else ""
    allowed = {o.rstrip("/") for o in (getattr(settings, "ZINWE_DRIVE_UPLOAD_ORIGINS", None) or []) if o}
    return origin if origin and origin.rstrip("/") in allowed else ""


def upload_json(session_url: str) -> dict[str, Any]:
    """`upload` of the register answer, and the session route's answer. Only ever to the one uploader."""
    return {"session_url": session_url, "expires_at": _iso(timezone.now() + SESSION_LIFETIME),
            "chunk_bytes": CHUNK_BYTES}


def _folder_attr(f: Any) -> str:
    return "task_folder_id" if (f.target_kind in ("task", "new_task") or f.task_id) else "chat_folder_id"


def _ensure_folders(owner_id: int, access: str, log_recreate: bool) -> DriveConnection:
    conn = DriveConnection.objects.get(owner_id=owner_id)
    folders.ensure(conn, access, log_recreate=log_recreate)
    DriveConnection.objects.filter(owner_id=owner_id).update(
        root_folder_id=conn.root_folder_id, chat_folder_id=conn.chat_folder_id, task_folder_id=conn.task_folder_id,
        updated_at=timezone.now())
    return conn


def open_session(owner_id: int, f: Any, access: str, origin: str = "") -> str:
    """A resumable session for `f` in its folder. A missing folder (deleted in Drive since) is made again, once."""
    conn = DriveConnection.objects.get(owner_id=owner_id)
    attr = _folder_attr(f)
    if not getattr(conn, attr):
        conn = _ensure_folders(owner_id, access, log_recreate=True)
    metadata = {
        "name": f.name, "mimeType": f.mime or "application/octet-stream", "parents": [getattr(conn, attr)],
        "appProperties": {"zinwe_file": str(f.pk), "zinwe_owner": str(owner_id)},
    }
    google = client()
    try:
        return google.open_upload_session(access, metadata, f.size, metadata["mimeType"], origin)
    except GoogleError as exc:
        if exc.code != "not_found":
            raise
    conn = _ensure_folders(owner_id, access, log_recreate=True)
    metadata["parents"] = [getattr(conn, attr)]
    return google.open_upload_session(access, metadata, f.size, metadata["mimeType"], origin)


def google_down() -> DriveRefused:
    from .tokens import google_down as down

    return down()


# --- session / done / failed -----------------------------------------------------------------------------------------


def _note_went_private(f: Any) -> bool:
    """Wave 14 finding 5: a file registered for a note that the owner could read, whose note has since gone private
    (or dropped the owner): no new upload session, so no further bytes go to Drive (DECISIONS L69(a)). The attach
    refuses it too (`z_notes.media`, 400 `wrong_target`)."""
    if getattr(f, "target_kind", "") != "note" or not f.target_id:
        return False
    from z_notes.access import owner_reads
    from z_notes.models import Note

    note = Note.objects.filter(pk=f.target_id, owner_id=f.owner_id, deleted_at__isnull=True).first()
    return note is not None and not owner_reads(note)


def new_session(f: Any, request: Any) -> dict[str, Any]:
    """Another session for a file that isn't in Drive yet (a broken upload, or the holder's move job)."""
    from z_chat import files

    from .tokens import access_token

    if files.is_drive_ready(f):
        raise already_on_drive()
    if not files.is_available(f):
        raise _refused(410, "not_shared", files.NOT_SHARED)
    if f.drive_state not in SESSION_STATES:
        # Only a Drive upload (registered for Drive) or a move job the owner asked for: a file kept on a PC never
        # goes to Drive on its own (DR7: a direct chat's or a private task's file must never get there).
        raise _refused(409, "not_movable", STAYS_ON_PC)
    if _note_went_private(f):
        raise _refused(409, "not_movable", STAYS_ON_PC)
    access = access_token(f.owner_id)  # outside any transaction; 409 drive_not_connected / drive_broken, 503
    taken = type(f).objects.filter(pk=f.pk, drive_sessions__lt=MAX_SESSIONS, drive_state__in=SESSION_STATES).update(
        drive_sessions=F("drive_sessions") + 1, store=files.STORE_DRIVE, drive_state=files.DRIVE_UPLOADING,
        drive_started_at=timezone.now())
    if taken != 1:
        f.refresh_from_db()
        if files.is_drive_ready(f):
            raise already_on_drive()
        raise _refused(409, "too_many_tries", TOO_MANY_TRIES)
    f.refresh_from_db()
    try:
        url = open_session(f.owner_id, f, access, upload_origin(request))
    except GoogleError as exc:
        logger.warning("drive: upload session for a file of owner %s not opened (%s)", f.owner_id, exc.code)
        raise google_down() from None
    return upload_json(url)


def _valid(meta: dict[str, Any], f: Any, conn: DriveConnection) -> bool:
    """v18 §3.6 done checks: not trashed; appProperties = this file and this owner; a parent is one of our folders;
    the same size; the same SHA-256 when both sides have one."""
    props = meta.get("appProperties") if isinstance(meta.get("appProperties"), dict) else {}
    ours = {i for i in (conn.root_folder_id, conn.chat_folder_id, conn.task_folder_id) if i}
    parents = {str(p) for p in meta.get("parents") or []}
    try:
        size = int(meta.get("size"))
    except (TypeError, ValueError):
        return False
    theirs_sha = str(meta.get("sha256Checksum") or "").lower()
    return (
        not meta.get("trashed")
        and props.get("zinwe_file") == str(f.pk)
        and props.get("zinwe_owner") == str(f.owner_id)
        and bool(parents & ours)
        and size == f.size
        and not (theirs_sha and f.sha256 and theirs_sha != f.sha256.lower())
    )


def _ours(meta: dict[str, Any], f: Any) -> bool:
    """The Drive file is this file's own upload (so trashing it can never hit another file)."""
    props = meta.get("appProperties") if isinstance(meta.get("appProperties"), dict) else {}
    return props.get("zinwe_file") == str(f.pk) and props.get("zinwe_owner") == str(f.owner_id)


def _trash_ours(access: str, drive_file_id: str, meta: dict[str, Any], f: Any) -> None:
    """Trash an upload of THIS file that nothing points to (a mismatch, or a second copy of a ready file). Never
    another file's (appProperties must name this file and owner). A Google error is logged, never raised."""
    if not _ours(meta, f) or meta.get("trashed"):
        return
    try:
        client().trash_file(access, drive_file_id)
    except GoogleError as exc:
        logger.warning("drive: an unused upload of owner %s was not trashed (%s)", f.owner_id, exc.code)


def _trash_duplicate(f: Any, drive_file_id: str) -> None:
    """`done` with another Drive id for a file that is already ready: that upload is a spare copy; trash it when it
    is ours. Best effort: Drive unreachable leaves it (the answer is 409 `already_on_drive` either way)."""
    from .tokens import access_token

    try:
        access = access_token(f.owner_id)  # outside any transaction
        meta = client().get_file(access, drive_file_id, FILE_FIELDS)
    except (DriveRefused, GoogleError) as exc:
        logger.info("drive: a spare upload of owner %s was not checked (%s)", f.owner_id, getattr(exc, "code", ""))
        return
    _trash_ours(access, drive_file_id, meta, f)


def _mark(f: Any, drive_state: str, **values: Any) -> bool:
    """Set the Drive state on the locked row and tell the line's audience (Z5). False when nothing changed."""
    from z_chat import files

    now = timezone.now()
    row = type(f).objects.select_for_update().get(pk=f.pk)
    if row.drive_state == drive_state and not values:
        return False
    before = files.state(row, now)
    row.drive_state = drive_state
    for key, value in values.items():
        setattr(row, key, value)
    after = files.state(row, now)
    changed = ["drive_state", *values]
    # Clients see it when the shown state changes (gone -> ok when Drive gets a file whose PC lost its copy; ok ->
    # gone when Drive lost it), or when an `ok` file's `drive` block changes. A stopped file stays stopped.
    if row.stopped_at is None and (before != after or after == files.STATE_OK):
        row.state_at = now
        changed.append("state_at")
    row.save(update_fields=changed)
    for key in ("drive_state", "state_at", *values):
        setattr(f, key, getattr(row, key))
    if "state_at" in changed:
        files.drive_state_changed(row)
    return True


def fail_upload(f: Any) -> None:
    """The upload can't finish (Drive disconnected or broken meanwhile): `failed`; a PC still serves its copy."""
    from z_chat import files

    with transaction.atomic():
        if type(f).objects.filter(pk=f.pk, drive_state__in=(files.DRIVE_UPLOADING, files.DRIVE_REQUESTED)).exists():
            _mark(f, files.DRIVE_FAILED)


def done(f: Any, drive_file_id: Any) -> Any:
    """The uploader's last PUT finished: check the Drive file, then `ready` (+ G3). Idempotent."""
    from z_chat import files

    from .tokens import access_token, not_connected

    if not isinstance(drive_file_id, str) or not DRIVE_ID.match(drive_file_id):
        raise mismatch()
    if files.is_drive_ready(f):
        if f.drive_file_id == drive_file_id:
            return f
        _trash_duplicate(f, drive_file_id)
        raise already_on_drive()
    if f.drive_state not in (files.DRIVE_UPLOADING, files.DRIVE_FAILED, files.DRIVE_REQUESTED):
        raise _refused(409, "drive_not_ready", NOT_STARTED)
    conn = DriveConnection.objects.filter(owner_id=f.owner_id).first()
    if conn is None or conn.state != DriveConnection.State.CONNECTED:
        fail_upload(f)
        raise _refused(409, "drive_disconnected", files.DRIVE_DISCONNECTED)
    try:
        access = access_token(f.owner_id)  # outside any transaction
    except DriveRefused as exc:
        if exc.code in ("drive_broken", "drive_not_connected"):
            fail_upload(f)
            raise _refused(409, "drive_disconnected", files.DRIVE_DISCONNECTED) from None
        raise
    try:
        meta = client().get_file(access, drive_file_id, FILE_FIELDS)
    except GoogleError as exc:
        if exc.code == "not_found":
            raise mismatch() from None
        logger.warning("drive: done for a file of owner %s: files.get failed (%s)", f.owner_id, exc.code)
        raise google_down() from None
    conn.refresh_from_db()
    if conn.state != DriveConnection.State.CONNECTED:
        raise not_connected()
    if not _valid(meta, f, conn):
        _trash_ours(access, drive_file_id, meta, f)
        raise mismatch()
    if not _ready(f, drive_file_id, conn.google_sub, meta):
        _trash_ours(access, drive_file_id, meta, f)  # another session's upload won meanwhile: this one is spare
        raise already_on_drive()
    return f


def _ready(f: Any, drive_file_id: str, sub: str, meta: dict[str, Any]) -> bool:
    """`ready` with this Drive file (+ G3). False when the row is already ready with ANOTHER Drive file."""
    from z_chat import files

    md5 = str(meta.get("md5Checksum") or "")
    md5 = md5 if re.fullmatch(r"[0-9a-fA-F]{32}", md5) else ""
    with transaction.atomic():
        row = type(f).objects.select_for_update().get(pk=f.pk)
        if files.is_drive_ready(row):
            f.refresh_from_db()
            return row.drive_file_id == drive_file_id
        _mark(f, files.DRIVE_READY, store=files.STORE_DRIVE, drive_file_id=drive_file_id, drive_sub=sub,
              drive_md5=md5, drive_uploaded_at=timezone.now(), expires_at=None)
    f.refresh_from_db()
    return True


def failed(f: Any, reason: Any) -> Any:
    """The uploader gave up (`network`, `quota`, `cancelled`, `other`): `failed` (+ G3). A PC still serves its copy."""
    from z_chat import files

    if reason not in FAILED_REASONS:
        raise _refused(400, "bad_reason", BAD_REASON)
    if files.is_drive_ready(f):
        raise already_on_drive()
    if f.drive_state not in (files.DRIVE_UPLOADING, files.DRIVE_REQUESTED, files.DRIVE_FAILED):
        raise _refused(409, "drive_not_ready", NOT_STARTED)
    with transaction.atomic():
        _mark(f, files.DRIVE_FAILED)
    logger.info("drive: an upload of owner %s failed (%s)", f.owner_id, reason)
    f.refresh_from_db()
    return f


# --- reconcile (run_jobs, hourly) -----------------------------------------------------------------------------------


@dataclass
class ReconcileResult:
    ready: int = 0
    failed: int = 0
    trashed: int = 0
    deleted: int = 0
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        return (f"{self.ready} upload(s) found ready, {self.failed} marked failed, {self.trashed} unsent Drive "
                f"file(s) trashed, {self.deleted} unsent registration(s) deleted, {len(self.errors)} error(s)")


def reconcile(now: datetime | None = None) -> ReconcileResult:
    from z_chat import files
    from z_chat.models import ChatFile

    from .config import drive_enabled
    from .tokens import access_token

    now = now or timezone.now()
    result = ReconcileResult()
    cut = now - STALE_UPLOAD
    # Judged by when the newest session opened (a retry or a move job of an old file is not stuck); a row from
    # before `drive_started_at` existed falls back to `created_at`.
    stuck = list(ChatFile.objects.filter(
        Q(drive_started_at__lt=cut) | Q(drive_started_at__isnull=True, created_at__lt=cut),
        store=files.STORE_DRIVE, drive_state=files.DRIVE_UPLOADING)[:500])
    unsent = list(ChatFile.objects.filter(holder="", attached_at__isnull=True,
                                          created_at__lt=now - files.DRIVE_UNATTACHED_LIFETIME)[:500])
    tokens: dict[int, str | None] = {}

    def token_for(owner_id: int) -> str | None:
        if owner_id not in tokens:
            tokens[owner_id] = None
            if drive_enabled():
                try:
                    tokens[owner_id] = access_token(owner_id)
                except DriveRefused:
                    tokens[owner_id] = None
        return tokens[owner_id]

    for f in stuck:
        try:
            access = token_for(f.owner_id)
            conn = DriveConnection.objects.filter(owner_id=f.owner_id).first()
            meta = client().find_upload(access, str(f.pk)) if access and conn is not None else None
            found_id = str((meta or {}).get("id") or "")
            if meta is not None and conn is not None and _valid(meta, f, conn) and DRIVE_ID.match(found_id):
                if _ready(f, found_id, conn.google_sub, meta):
                    result.ready += 1
                elif access:
                    _trash_ours(access, found_id, meta, f)
            elif access or not drive_enabled() or conn is None or conn.state != DriveConnection.State.CONNECTED:
                if meta is not None and access and DRIVE_ID.match(found_id):
                    _trash_ours(access, found_id, meta, f)  # found but not valid: nothing will ever point to it
                with transaction.atomic():
                    if _mark(f, files.DRIVE_FAILED):
                        result.failed += 1
        except (GoogleError, DriveRefused) as exc:
            result.errors.append(getattr(exc, "code", "google_error"))
        except Exception as exc:  # noqa: BLE001 -- reported; the other files carry on
            result.errors.append(repr(exc))
    for f in unsent:
        try:
            access = token_for(f.owner_id)
            if access:
                meta = client().find_upload(access, str(f.pk))
                if meta is not None and DRIVE_ID.match(str(meta.get("id") or "")):
                    client().trash_file(access, str(meta["id"]))
                    result.trashed += 1
            elif drive_enabled() and DriveConnection.objects.filter(
                    owner_id=f.owner_id, state=DriveConnection.State.CONNECTED).exists():
                continue  # Google is down for now: try again next hour, the row keeps the trail
            ChatFile.objects.filter(pk=f.pk, attached_at__isnull=True).delete()
            result.deleted += 1
        except (GoogleError, DriveRefused) as exc:
            result.errors.append(getattr(exc, "code", "google_error"))
        except Exception as exc:  # noqa: BLE001
            result.errors.append(repr(exc))
    return result
