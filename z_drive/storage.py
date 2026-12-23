"""
The owner's Storage page (FILE-03, spec v18 §3.9; DECISIONS L6: an owner page, never staff) and the move jobs for
holders (§3.9.5). Items Z7a (list, summary), Z7b (move to Drive, drive jobs, owner stop, trash in Drive) and Z9
(import from the Google Picker).

What the owner sees (§2 rule 2, §3.9.3): attached files the owner may open, one row per ORIGINAL (`reuse_of` null),
newest first. Never a direct chat's file, never a file on a `private` personal task, never an admin chat line about
one, never an unattached registration. `also_in` lists the places of an original's copies under the same rules.
A copy whose original the owner can't see (it sits in a direct chat, on a deleted or private task, or before the
plan's chat history) is listed as its own row, so every Drive file the owner's search shows is on this page too; the
owner's Stop on such a row stops only that copy (never the hidden original).
`owner_files(owner)` is that set as one queryset (it matches `z_chat.files.owner_may_get` for attached files, plus
the admin-line rule; a test holds both to the same fixtures).

Nothing here sends a Google token anywhere: `trash_in_drive`, `import_drive` and the quota read call Google with the
company's own token from `tokens.access_token`, always BEFORE any atomic block (it commits a broken connection on its
own and refuses to run nested).
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import re
import uuid
from datetime import date, datetime, time, timedelta
from typing import Any

from django.core.cache import cache
from django.db import transaction
from django.db.models import Count, Q, QuerySet, Sum
from django.utils import timezone

from .config import DriveRefused, require_enabled
from .google import DRIVE_ID, FOLDER_MIME, GoogleError, client

logger = logging.getLogger("zinwe.drive")

LIST_DEFAULT = 50
LIST_MAX = 100
ALSO_IN_MAX = 3
BULK_MAX = 200
JOBS_MAX = 20
IMPORT_MAX = 20
QUOTA_TTL = 10 * 60  # v18 §3.9.2: about.get cached 10 minutes
DRIVE_URL = "https://drive.google.com/file/d/{id}/view"
MOVE_STATES = ("requested", "uploading", "failed")
STATES = ("ok", "stopped", "gone", "old")
STORES = ("drive", "pc")
KINDS = ("image", "video", "audio", "document", "file")
WINDOWS_MOVES_FROM = (1, 8, 0, 0)  # a Windows app older than 1.8 can't move files to Drive

NOT_MOVABLE = "This file can't be moved to Google Drive."
NOT_PICKED = "Zinwe can't open that file. Pick it in Google Drive again."
NOT_ON_DRIVE = "This file isn't in Google Drive."
BAD_CURSOR = "Start the list again."
NEVER_DRIVE_TARGET = "Files from Google Drive can't go there."
NOT_OURS = "Zinwe didn't put this file in your Google Drive, so it stays there. Stop sharing it instead."
DRIVE_FILE_SHARED = "Another file in Zinwe uses this Google Drive file. Stop sharing it instead."


class StorageRefused(Exception):
    """400 `{field: [msg]}` (a bad filter)."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message

    def body(self) -> dict[str, Any]:
        return {self.field: [self.message]}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


# --- what the owner may see -----------------------------------------------------------------------------------------


def owner_files(owner: Any) -> QuerySet:
    """Attached files the owner may open, as one queryset: group lines (the plan's chat history, not deleted), the
    owner's admin chats (never a line about a `private` personal task, guard (c)), and tasks the owner may see
    (`owner_visible`: assigned, or personal with `owner_can_read`). Direct chats never."""
    from z_chat.models import ChatFile
    from z_chat.services import GROUP, chat_floor
    from z_devices.models import Task
    from z_devices.task_service import owner_visible

    group = Q(task__isnull=True, chat_line__isnull=False, chat_line__conversation__kind=GROUP,
              chat_line__conversation__owner=owner, chat_line__deleted_at__isnull=True)
    floor = chat_floor(owner)
    if floor is not None:
        group &= Q(chat_line__created_at__gte=floor)
    private_line = Q(member_message__about_task__kind=Task.Kind.PERSONAL,
                     member_message__about_task__visibility=Task.Visibility.PRIVATE)
    admin = Q(task__isnull=True, chat_line__isnull=True, member_message__isnull=False,
              member_message__owner=owner) & ~private_line
    on_task = Q(task__in=owner_visible(owner).values("pk"))
    return ChatFile.objects.filter(owner=owner, attached_at__isnull=False).filter(group | admin | on_task)


def listed_files(owner: Any) -> QuerySet:
    """The Storage rows: owner-visible originals, plus owner-visible copies whose original is NOT owner-visible."""
    visible = owner_files(owner)
    roots = visible.filter(reuse_of__isnull=True).values("pk")
    return visible.filter(Q(reuse_of__isnull=True) | ~Q(reuse_of_id__in=roots))


def state_q(word: str, now: datetime | None = None) -> Q:
    """`files.state` as a filter (ok | stopped | gone | old), so the list can page by keyset."""
    from z_chat import files

    now = now or timezone.now()
    ready = Q(store=files.STORE_DRIVE, drive_state=files.DRIVE_READY)
    stopped = Q(stopped_at__isnull=False)
    gone = ~stopped & (Q(drive_state=files.DRIVE_MISSING) | (Q(gone_at__isnull=False) & ~ready))
    old = ~stopped & ~gone & (Q(deleted_at__isnull=False) | (~ready & (
        Q(expires_at__lte=now) | Q(expires_at__isnull=True, created_at__lte=now - timedelta(days=files.FILE_KEEP_DAYS)))))
    if word == "stopped":
        return stopped
    if word == "gone":
        return gone
    if word == "old":
        return old
    return ~stopped & ~gone & ~old


# --- JSON pieces ----------------------------------------------------------------------------------------------------


def drive_url(f: Any) -> str | None:
    """Owner answers on `/api/storage/*` only (v18 §3.7.4): the Drive page of a file in the company's Drive."""
    from z_chat import files

    if files.is_drive_ready(f) and DRIVE_ID.match(f.drive_file_id or ""):
        return DRIVE_URL.format(id=f.drive_file_id)
    return None


def storage_file_json(f: Any, request: Any) -> dict[str, Any]:
    from z_chat import files

    body = files.file_json(f, request, route="owner")
    body["drive_url"] = drive_url(f)
    return body


def sender_json(f: Any) -> dict[str, Any]:
    from z_chat.services import owner_name

    if f.by_member_id is None:
        return {"kind": "owner", "member_id": None, "name": owner_name(f.owner)}
    return {"kind": "member", "member_id": f.by_member_id, "name": f.by_member.name if f.by_member else ""}


def place_json(f: Any) -> dict[str, Any] | None:
    """Where an owner-visible file sits: a group, the admin chat with one member, or a task."""
    if f.task_id:
        task = f.task
        return {"kind": "task", "id": f.task_id, "title": task.title if task is not None else ""}
    if f.chat_line_id:
        conv = f.chat_line.conversation
        return {"kind": "group", "id": conv.pk, "name": conv.name}
    if f.member_message_id:
        msg = f.member_message
        return {"kind": "admin", "member_id": msg.member_id, "name": msg.member.name if msg.member else ""}
    return None


def _version(value: str) -> tuple[int, ...]:
    from z_apps.versions import parse_version

    return parse_version(value) or (0, 0, 0, 0)


def _holders(rows: list[Any]) -> dict[str, tuple[str, bool]]:
    """holder -> (name shown, needs an update to move files) for the PCs and browsers holding these rows."""
    from z_devices.models import Device

    ids = {int(r.holder[1:]) for r in rows if r.holder.startswith("d") and r.holder[1:].isdigit()}
    out: dict[str, tuple[str, bool]] = {}
    for device in Device.objects.filter(pk__in=ids).only("pk", "hostname", "agent_version"):
        out[f"d{device.pk}"] = (device.hostname, _version(device.agent_version) < WINDOWS_MOVES_FROM)
    return out


def move_json(f: Any, holders: dict[str, tuple[str, bool]]) -> dict[str, Any] | None:
    """`move` (v18 §3.9.3): a file a holder keeps whose move to Drive was asked for (or is on its way, or failed)."""
    from z_chat import files

    if not f.holder or files.is_drive_ready(f) or f.drive_state not in MOVE_STATES:
        return None
    name, needs_update = holders.get(f.holder, ("Browser" if f.holder.startswith("b") else "", False))
    return {"state": f.drive_state, "holder": name, "needs_update": needs_update}


# --- list -------------------------------------------------------------------------------------------------------------


def _cursor(raw: str | None) -> tuple[datetime, str] | None:
    if not raw:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        at = datetime.fromisoformat(str(data["t"]).replace("Z", "+00:00"))
        key = str(uuid.UUID(str(data["i"])))
    except (ValueError, KeyError, TypeError, binascii.Error, json.JSONDecodeError):
        raise StorageRefused("cursor", BAD_CURSOR) from None
    if timezone.is_naive(at):
        raise StorageRefused("cursor", BAD_CURSOR)
    return at, key


def _make_cursor(f: Any) -> str:
    raw = json.dumps({"t": _iso(f.attached_at), "i": str(f.pk)}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _day(raw: str, field: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise StorageRefused(field, "A date like 2026-12-09.") from None


def _int(raw: str, field: str, low: int = 1, high: int = 2 ** 62) -> int:
    if not re.fullmatch(r"\d{1,18}", raw or ""):
        raise StorageRefused(field, "A number.")
    value = int(raw)
    if not low <= value <= high:
        raise StorageRefused(field, f"From {low} to {high}.")
    return value


def filtered(owner: Any, params: Any) -> QuerySet:
    """The list's rows (`listed_files`), every filter of v18 §3.9.3 applied (400 on a bad one)."""
    qs = listed_files(owner)
    q = (params.get("q") or "").strip()
    if q:
        qs = qs.filter(name__icontains=q[:200])
    person = params.get("person")
    if person:
        if person == "owner":
            qs = qs.filter(by_member__isnull=True)
        elif person.startswith("m"):
            qs = qs.filter(by_member_id=_int(person[1:], "person"))
        else:
            raise StorageRefused("person", "owner, or m<member id>.")
    chat = params.get("chat")
    if chat:
        if chat.startswith("g"):
            qs = qs.filter(chat_line__conversation_id=_int(chat[1:], "chat"))
        elif chat.startswith("a"):
            qs = qs.filter(member_message__member_id=_int(chat[1:], "chat"))
        else:
            raise StorageRefused("chat", "g<group id>, or a<member id> for the chat with one person.")
    task = params.get("task")
    if task:
        qs = qs.filter(task_id=_int(task, "task"))
    kind = params.get("kind")
    if kind:
        if kind not in KINDS:
            raise StorageRefused("kind", "image, video, audio, document or file.")
        qs = qs.filter(kind=kind)
    store = params.get("store")
    if store:
        if store not in STORES:
            raise StorageRefused("store", "drive or pc.")
        ready = Q(store="drive", drive_state="ready")
        qs = qs.filter(ready) if store == "drive" else qs.exclude(ready)
    st = params.get("state")
    if st:
        if st not in STATES:
            raise StorageRefused("state", "ok, stopped, gone or old.")
        qs = qs.filter(state_q(st))
    zone = timezone.get_current_timezone()
    if params.get("from"):
        start = datetime.combine(_day(params["from"], "from"), time.min, tzinfo=zone)
        qs = qs.filter(attached_at__gte=start)
    if params.get("to"):
        end = datetime.combine(_day(params["to"], "to") + timedelta(days=1), time.min, tzinfo=zone)
        qs = qs.filter(attached_at__lt=end)
    return qs


def _also_in(owner: Any, page: list[Any]) -> dict[Any, tuple[list[dict[str, Any]], int]]:
    """Per original of the page: the owner-visible places of its copies (newest first, at most 3) + how many more."""
    if not page:
        return {}
    rows = list(owner_files(owner).filter(reuse_of_id__in=[f.pk for f in page], stopped_at__isnull=True)
                .select_related("task", "chat_line__conversation", "member_message__member")
                .order_by("-attached_at", "-id"))
    out: dict[Any, tuple[list[dict[str, Any]], int]] = {}
    for copy in rows:
        places, more = out.get(copy.reuse_of_id, ([], 0))
        place = place_json(copy)
        if place is None:
            continue
        if place in places:
            out[copy.reuse_of_id] = (places, more)
        elif len(places) < ALSO_IN_MAX:
            out[copy.reuse_of_id] = (places + [place], more)
        else:
            out[copy.reuse_of_id] = (places, more + 1)
    return out


def row_json(f: Any, request: Any, also: dict[Any, tuple[list[dict[str, Any]], int]],
             holders: dict[str, tuple[str, bool]]) -> dict[str, Any]:
    places, more = also.get(f.pk, ([], 0))
    return {"file": storage_file_json(f, request), "sender": sender_json(f), "place": place_json(f),
            "also_in": places, "also_in_more": more, "move": move_json(f, holders)}


def _related(qs: QuerySet) -> QuerySet:
    return qs.select_related("owner", "by_member", "task", "chat_line__conversation", "member_message__member")


def list_files(owner: Any, params: Any, request: Any) -> dict[str, Any]:
    """GET /api/storage/files/ (v18 §3.9.3): keyset paging on (attached_at, id), newest first, never an offset."""
    limit = _int(params.get("limit"), "limit", 1, LIST_MAX) if params.get("limit") else LIST_DEFAULT
    qs = filtered(owner, params)
    after = _cursor(params.get("cursor"))
    if after is not None:
        at, key = after
        qs = qs.filter(Q(attached_at__lt=at) | Q(attached_at=at, id__lt=key))
    from z_drive.status import memo

    with memo():
        page = list(_related(qs).order_by("-attached_at", "-id")[: limit + 1])
        more = len(page) > limit
        page = page[:limit]
        also = _also_in(owner, page)
        holders = _holders(page)
        results = [row_json(f, request, also, holders) for f in page]
    return {"results": results, "next_cursor": _make_cursor(page[-1]) if more and page else None}


def find_listed(owner: Any, file_id: Any) -> Any:
    """One row of the list (an owner-visible original), locked-free; None when the owner can't act on it (404)."""
    try:
        pk = file_id if isinstance(file_id, uuid.UUID) else uuid.UUID(str(file_id))
    except (TypeError, ValueError):
        return None
    return _related(listed_files(owner).filter(pk=pk)).first()


def one_row(owner: Any, f: Any, request: Any) -> dict[str, Any]:
    from z_drive.status import memo

    with memo():
        return row_json(f, request, _also_in(owner, [f]), _holders([f]))


# --- summary ----------------------------------------------------------------------------------------------------------


def _numbers(qs: QuerySet) -> dict[str, int]:
    agg = qs.aggregate(files=Count("pk"), bytes=Sum("size"))
    return {"files": int(agg["files"] or 0), "bytes": int(agg["bytes"] or 0)}


def google_quota(owner_id: int) -> dict[str, int | None] | None:
    """`about.get(fields=storageQuota)`, cached 10 minutes per company; None when Drive isn't connected or Google
    won't say (not cached, so the next view asks again)."""
    from .status import is_connected
    from .tokens import access_token

    if not is_connected(owner_id):
        return None
    key = f"zinwe:drive:quota:{owner_id}"
    found = cache.get(key)
    if found is not None:
        return found
    try:
        body = client().about(access_token(owner_id))  # outside any transaction
    except (DriveRefused, GoogleError) as exc:
        logger.info("drive: quota of owner %s not read (%s)", owner_id, getattr(exc, "code", ""))
        return None
    raw = body.get("storageQuota") if isinstance(body.get("storageQuota"), dict) else {}

    def number(value: Any) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    usage = number(raw.get("usage"))
    if usage is None:
        return None
    value = {"limit": number(raw.get("limit")), "usage": usage}  # no limit = an unlimited (Workspace) account
    cache.set(key, value, QUOTA_TTL)
    return value


def summary(owner: Any) -> dict[str, Any]:
    """GET /api/storage/summary/ (v18 §3.9.2): the listed rows that still open (`state` ok)."""
    from z_chat import files

    live = listed_files(owner).filter(state_q("ok"))
    ready = Q(store=files.STORE_DRIVE, drive_state=files.DRIVE_READY)
    on_pcs = live.exclude(ready)
    pcs = _numbers(on_pcs)
    pcs["moving"] = on_pcs.filter(drive_state__in=(files.DRIVE_REQUESTED, files.DRIVE_UPLOADING)).count()
    by_kind = [{"kind": row["kind"], "files": int(row["files"]), "bytes": int(row["bytes"] or 0)}
               for row in live.values("kind").annotate(files=Count("pk"), bytes=Sum("size")).order_by("-bytes",
                                                                                                    "kind")]
    return {"totals": _numbers(live), "on_drive": _numbers(live.filter(ready)), "on_pcs": pcs, "by_kind": by_kind,
            "google_quota": google_quota(owner.pk)}


# --- move to Drive (v18 §3.9.4, §3.9.5) -----------------------------------------------------------------------------


def _refused(status: int, code: str, detail: str) -> DriveRefused:
    return DriveRefused(status, code, detail)


def _require_connected(owner_id: int) -> None:
    from .status import is_connected
    from .tokens import not_connected

    require_enabled()
    if not is_connected(owner_id):
        raise not_connected()


def holder_subject(holder: str) -> str | None:
    """Whose live subject hears a move job: the member of the holding PC (`d…`), or the owner (`b…`)."""
    from z_devices.models import Device
    from z_live.render import member_subject, owner_subject

    if holder.startswith("d") and holder[1:].isdigit():
        member_id = Device.objects.filter(pk=int(holder[1:])).values_list("member_id", flat=True).first()
        return member_subject(member_id) if member_id else None
    match = re.match(r"^b([1-9][0-9]{0,18})\.", holder)
    return owner_subject(int(match.group(1))) if match else None


def announce_job(f: Any) -> int:
    """`file.drive_job` (v18 §3.10) to the holder's subject, inside the saving transaction. Act only if `holder` is
    yourself; dedupe by `file_id`. A PC also finds the job in its heartbeat answer."""
    from z_live.publish import emit

    subject = holder_subject(f.holder)
    if subject is None:
        return 0
    data = {"file_id": str(f.pk), "holder": f.holder}
    return emit(f.owner_id, "file.drive_job", [subject], lambda _s: dict(data), ref=f"file:{f.pk}")


def _movable(f: Any) -> str:
    """"" when the owner may ask this file's holder to move it to Drive, else the refusal code."""
    from z_chat import files

    if files.is_drive_ready(f) or (f.store == files.STORE_DRIVE and f.drive_state == files.DRIVE_READY):
        return "already_on_drive"
    if files.state(f) != files.STATE_OK or not f.holder or f.gone_at is not None or f.reuse_of_id is not None:
        return "not_movable"
    return ""


def _request_move(f: Any) -> bool:
    """`requested` + a fresh session budget + G3 + `file.drive_job`, in one transaction. False when it already
    waits for its holder or is being sent (nothing new is announced)."""
    from z_chat import files
    from z_chat.models import ChatFile

    from .uploads import _mark

    with transaction.atomic():
        row = ChatFile.objects.select_for_update().get(pk=f.pk)
        if row.drive_state in (files.DRIVE_REQUESTED, files.DRIVE_UPLOADING):
            return False
        _mark(row, files.DRIVE_REQUESTED, drive_sessions=0)
        announce_job(row)
    f.refresh_from_db()
    return True


def move_one(owner: Any, file_id: Any) -> Any:
    """POST /api/storage/files/<uuid>/move-to-drive/ -> the row (202). 404 when it isn't listed (a direct chat's or a
    private task's file never is); 409 drive_not_connected / already_on_drive / not_movable."""
    _require_connected(owner.pk)
    f = find_listed(owner, file_id)
    if f is None:
        return None
    code = _movable(f)
    if code == "already_on_drive":
        from .uploads import already_on_drive

        raise already_on_drive()
    if code:
        raise _refused(409, "not_movable", NOT_MOVABLE)
    _request_move(f)
    return f


def move_many(owner: Any, ids: Any) -> dict[str, Any]:
    """POST /api/storage/move-to-drive/ {"ids": [≤ 200]} -> {requested, skipped: [{id, code}]}."""
    _require_connected(owner.pk)
    if not isinstance(ids, list) or not ids or len(ids) > BULK_MAX:
        raise StorageRefused("ids", f"Send 1 to {BULK_MAX} file ids.")
    requested, skipped = 0, []
    for raw in dict.fromkeys(str(i) for i in ids):
        f = find_listed(owner, raw)
        if f is None:
            skipped.append({"id": raw, "code": "not_found"})
            continue
        code = _movable(f)
        if code:
            skipped.append({"id": str(f.pk), "code": code})
            continue
        if _request_move(f):  # already waiting for its holder or being sent: nothing new, not counted
            requested += 1
    return {"requested": requested, "skipped": skipped}


def jobs_for(owner_id: int, holder: str) -> list[str]:
    """The move jobs of one holder (≤ 20, oldest ask first): files it holds that the owner asked to move."""
    from z_chat import files
    from z_chat.models import ChatFile

    if not holder:
        return []
    rows = (ChatFile.objects.filter(owner_id=owner_id, holder=holder, drive_state=files.DRIVE_REQUESTED,
                                    stopped_at__isnull=True, gone_at__isnull=True, deleted_at__isnull=True)
            .order_by("state_at", "created_at").values_list("pk", flat=True)[:JOBS_MAX])
    return [str(pk) for pk in rows]


# --- owner stop, trash in Drive ---------------------------------------------------------------------------------------


def stop(owner: Any, f: Any) -> Any:
    """POST /api/storage/files/<uuid>/stop/: the original and every copy, `stopped_by = owner` (G3 per line). A
    listed COPY (its original is hidden from the owner) stops alone."""
    from z_chat import files

    if f.reuse_of_id is None:
        files.stop_family(f, by=files.STOPPED_BY_OWNER)
    else:
        files.stop(f, by=files.STOPPED_BY_OWNER)
    f.refresh_from_db()
    return f


def _family_root(f: Any) -> Any:
    from z_chat.models import ChatFile

    return f if f.reuse_of_id is None else ChatFile.objects.filter(pk=f.reuse_of_id).first()


def _zinwe_upload_of(meta: dict[str, Any], root: Any) -> bool:
    """Did Zinwe upload this Drive file for this family? `appProperties` name this company AND either the family's
    original or a row that no longer exists (an original whose line was deleted: `files.drop` removes the row and
    its copies become originals, the Drive file still names the old id). Never a live row of another family."""
    from z_chat.models import ChatFile

    props = meta.get("appProperties") if isinstance(meta.get("appProperties"), dict) else {}
    if props.get("zinwe_owner") != str(root.owner_id):
        return False
    named = str(props.get("zinwe_file") or "")
    if named == str(root.pk):
        return True
    try:
        named_pk = uuid.UUID(named)
    except ValueError:
        return False
    return not ChatFile.objects.filter(pk=named_pk).exists()


def trash_in_drive(owner: Any, f: Any) -> Any:
    """POST /api/storage/files/<uuid>/trash-in-drive/: trash it in the company's Drive (Google keeps it in the bin 30
    days), then stop its original and every copy (they share the Drive file). Google is asked first, so a Google
    failure changes nothing (503 drive_unreachable; the owner tries again).

    Narrow trash (wave-7 rule, as `uploads._trash_ours`): only a Drive file Zinwe itself uploaded for THIS family
    (`appProperties` name this company and its original, or a deleted original: `_zinwe_upload_of`) is ever
    trashed. A file the owner imported from the Picker (their own Drive file, often outside the Zinwe folder) -> 409
    `not_ours`; a Drive file another family in Zinwe still uses (an import of a Zinwe upload) -> 409
    `drive_file_shared`. Both: nothing changes, Stop is the way."""
    from z_chat import files
    from z_chat.models import ChatFile

    from .models import DriveConnection
    from .tokens import access_token, google_down

    _require_connected(owner.pk)
    if not files.is_drive_ready(f):
        raise _refused(409, "drive_not_ready", NOT_ON_DRIVE)
    conn = DriveConnection.objects.filter(owner_id=owner.pk).values_list("google_sub", flat=True).first()
    if not f.drive_sub or f.drive_sub != conn:
        raise _refused(409, "drive_disconnected", files.DRIVE_DISCONNECTED)
    root = _family_root(f)
    if root is None:
        raise _refused(409, "not_ours", NOT_OURS)
    shared = (ChatFile.objects.filter(owner_id=owner.pk, drive_file_id=f.drive_file_id, stopped_at__isnull=True)
              .exclude(pk=root.pk).exclude(reuse_of_id=root.pk).exists())
    if shared:
        raise _refused(409, "drive_file_shared", DRIVE_FILE_SHARED)
    access = access_token(owner.pk)  # outside any transaction
    meta: dict[str, Any] | None = None
    for attempt in (1, 2):
        try:
            meta = client().get_file(access, f.drive_file_id, "id,trashed,appProperties")
            break
        except GoogleError as exc:
            if exc.code == "not_found":
                break  # already gone from the Drive: stopping is all that is left
            if exc.code == "unauthorized" and attempt == 1:
                access = access_token(owner.pk, force_refresh=True)
                continue
            logger.warning("drive: a file of owner %s was not checked before trash (%s)", owner.pk, exc.code)
            raise google_down() from None
    if meta is not None and not meta.get("trashed"):
        if not _zinwe_upload_of(meta, root):
            raise _refused(409, "not_ours", NOT_OURS)
        for attempt in (1, 2):
            try:
                client().trash_file(access, f.drive_file_id)
                break
            except GoogleError as exc:
                if exc.code == "not_found":
                    break  # gone meanwhile: stopping is all that is left
                if exc.code == "unauthorized" and attempt == 1:
                    access = access_token(owner.pk, force_refresh=True)
                    continue
                logger.warning("drive: trash of a file of owner %s failed (%s)", owner.pk, exc.code)
                raise google_down() from None
    files.stop_family(root, by=files.STOPPED_BY_OWNER)
    f.refresh_from_db()
    return f


# --- import from the Google Picker (Z9, v18 §3.9.4) ---------------------------------------------------------------

PICK_FIELDS = "id,name,mimeType,size,trashed,md5Checksum,sha256Checksum"


def _picked(access: str, drive_file_id: str, owner_id: int) -> tuple[dict[str, Any] | None, str]:
    """(metadata, access) when our token can read this file (under drive.file: only a file the owner picked with our
    app id, or one Zinwe made), else (None, access)."""
    from .tokens import access_token, google_down

    for attempt in (1, 2):
        try:
            meta = client().get_file(access, drive_file_id, PICK_FIELDS)
            break
        except GoogleError as exc:
            if exc.code in ("not_found", "forbidden"):
                return None, access
            if exc.code == "unauthorized" and attempt == 1:
                access = access_token(owner_id, force_refresh=True)
                continue
            logger.warning("drive: a picked file of owner %s was not checked (%s)", owner_id, exc.code)
            raise google_down() from None
    if not isinstance(meta, dict) or meta.get("trashed") or str(meta.get("id") or "") != drive_file_id:
        return None, access
    mime = str(meta.get("mimeType") or "")
    if mime == FOLDER_MIME or mime.startswith("application/vnd.google-apps."):
        return None, access  # a folder, or a Google Doc / Sheet (no bytes to download)
    try:
        if int(meta.get("size")) < 0:
            return None, access
    except (TypeError, ValueError):
        return None, access
    return meta, access


def import_drive(owner: Any, data: Any, request: Any) -> list[dict[str, Any]]:
    """POST /api/storage/import-drive/ {"drive_file_ids": [...], "target": {...}} -> 201 [FileJSON]: holder-less
    `ready` rows for files the owner picked in Google's Picker (they stay where they are in Drive), to attach with
    `file_id`. Our server never makes a Picker token: the browser got one from Google itself (DR8). The server checks
    with ITS OWN token that it can `files.get` each id (400 `not_picked` otherwise). Never for a direct chat or a
    private task (DR7); all or nothing."""
    from z_auth import entitlements as plan
    from z_chat import files, targets
    from z_chat.models import ChatFile
    from z_devices.task_service import FILE_KINDS, FILE_TYPE_REFUSED, Actor

    from .models import DriveConnection
    from .tokens import access_token

    _require_connected(owner.pk)
    data = data if isinstance(data, dict) else {}
    ids = data.get("drive_file_ids")
    if not isinstance(ids, list) or not ids or len(ids) > IMPORT_MAX:
        raise StorageRefused("drive_file_ids", f"Send 1 to {IMPORT_MAX} Google Drive file ids.")
    ids = list(dict.fromkeys(ids))
    if not all(isinstance(i, str) and DRIVE_ID.match(i) for i in ids):
        raise StorageRefused("drive_file_ids", "That isn't a Google Drive file id.")
    if data.get("target") is None:
        raise StorageRefused("target", "Say where the files go.")
    try:
        resolved = targets.resolve(data.get("target"), Actor.for_owner(owner))
    except targets.TargetRefused as exc:
        raise _TargetError(exc) from None
    if resolved.target.is_direct() or resolved.target.is_private_task() or resolved.target.is_private_note():
        raise StorageRefused("target", NEVER_DRIVE_TARGET)  # DR7 (the owner can't reach either anyway)
    max_mb = plan.entitlements_for(owner).file_max_mb
    if files.waiting(owner.pk, None) + len(ids) > files.MAX_WAITING:
        raise StorageRefused("drive_file_ids", files.TOO_MANY)

    access = access_token(owner.pk)  # outside any transaction
    picked, missing = [], []
    for drive_file_id in ids:
        meta, access = _picked(access, drive_file_id, owner.pk)
        if meta is None:
            missing.append(drive_file_id)
        else:
            picked.append(meta)
    if missing:
        raise DriveRefused(400, "not_picked", NOT_PICKED, ids=missing)
    sub = DriveConnection.objects.filter(owner_id=owner.pk).values_list("google_sub", flat=True).first() or ""
    rows = []
    with transaction.atomic():
        now = timezone.now()
        for meta in picked:
            size = int(meta["size"])
            if size <= 0:
                raise StorageRefused("drive_file_ids", files.EMPTY)
            if size > max_mb * 1024 * 1024:
                raise StorageRefused("drive_file_ids", files.TOO_BIG.format(limit=files.limit_text(max_mb)))
            name = files.safe_name(str(meta.get("name") or "file"))
            mime = str(meta.get("mimeType") or "")[:100]
            kind = files.kind_for(name, mime)
            if resolved.is_task and (files.is_risky(name) or kind not in FILE_KINDS):
                raise StorageRefused("drive_file_ids", FILE_TYPE_REFUSED)
            sha = str(meta.get("sha256Checksum") or "").lower()
            md5 = str(meta.get("md5Checksum") or "")
            rows.append(ChatFile.objects.create(
                id=uuid.uuid4(), owner=owner, by_member=None, name=name, mime=mime, size=size,
                sha256=sha if re.fullmatch(r"[0-9a-f]{64}", sha) else "", kind=kind, holder="", local_ref="",
                created_at=now, expires_at=None, store=files.STORE_DRIVE, drive_state=files.DRIVE_READY,
                drive_file_id=str(meta["id"]), drive_sub=sub, drive_md5=md5 if re.fullmatch(r"[0-9a-fA-F]{32}", md5)
                else "", drive_uploaded_at=None, state_at=now, **resolved.fields,
            ))
    from z_drive.status import memo

    with memo():
        return [storage_file_json(f, request) for f in rows]


class _TargetError(Exception):
    """A `target` the owner can't post to (404) or a malformed one (400), as z_chat.targets answers it."""

    def __init__(self, exc: Any) -> None:
        super().__init__(exc.message)
        self.status = exc.status
        self.payload = exc.body()


TargetError = _TargetError
