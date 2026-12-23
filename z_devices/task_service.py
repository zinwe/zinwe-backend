"""
BE-02 (v1.7): the one task service. Contract _v2/contracts/tasks.md sections 2, 5-7, 9.2-9.3 (frozen v1).

Every task caller goes through here: the v1.7 `/api/tasks/` views (be-data D3), and the legacy views
(`/api/devices/tasks/...`, `members/<id>/tasks/`), which call it with `legacy=True` and keep their exact v1.6 shapes,
so Windows agents 1.3-1.5 and v1.6 web tabs keep working. The status machine stays in work_tasks.py (assigned tasks)
and task_undo.py (undo); this module adds who may do what, personal tasks (TASK-06), create idempotency (`client_id`),
`source`, `if_rev`, the canonical order (TD8) and `changed_since` syncs.

Who (contract 2): an `Actor` is the owner (Token) or one member (a PC's `Device` token, or later a `Member` session,
be-core K1). A member actor is never the owner.
- Owner: every assigned task of the account; a personal task only when `visibility = owner_can_read` (D3), read-only.
  Creates assigned tasks only; edits and acts on assigned tasks only.
- Member: assigned tasks they are on, and their own personal tasks. Creates personal tasks only (`who.me`; anyone else
  -> 403 assign_not_allowed, owner question Q2). Edits only their personal tasks.
Legacy (contract 9.3): the old paths see assigned tasks only, never a personal one, never `todo` / `done` statuses.

The v1.7 views are `views_tasks.py` (D3). The to-do move is `todo_move.py` (D4). Also here:
- attachments (D5, contract 6.6, R4, DECISIONS L38): `attach` / `detach` and `attachment_ids` on create;
- the day board (D6, contract 6.3, L37): `day_board` (`view=day`) and `place` (`PUT …/place/`, drag to Done = the
  matching action with undo);
- live events (D7, contract 8, R1, R6/L7): every write here runs in one transaction that also writes its
  `task.upsert` / `task.removed` / `task.placed` rows (`task_events`); the legacy paths call the same functions, so
  they emit too.
"""
from __future__ import annotations

import base64
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Case, DateTimeField, F, IntegerField, OuterRef, Q, QuerySet, Subquery, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone

from z_analytics.services import track
from z_auth.models import User

from . import task_due, task_events, task_gone, task_undo, work_tasks
from .models import Device, Member, Message, Task, TaskActivity, TaskPerson, TaskPlacement, TaskRemoval, TaskStep
from .work_tasks import TaskRefused

logger = logging.getLogger(__name__)

S = Task.Status
K = Task.Kind
V = Task.Visibility
BY_OWNER = Task.By.OWNER
BY_MEMBER = Task.By.MEMBER

TITLE_MAX = 200
NOTE_MAX = 1000
CHECKLIST_MAX = 50
LIST_LIMIT_DEFAULT = 100
LIST_LIMIT_MAX = 300
CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
ORDERS = ("newest", "due", "updated")
SCOPES = ("all", "assigned", "personal")
STATUSES = ("open", "done", "all")
SOURCE_KINDS = ("chat_line", "admin_line", "page", "voice", "share", "note")  # `note`: v1.9 BD9
SHARE_APPS = ("", "whatsapp", "gallery", "files", "other")  # v2.0 V8: `source.app` of a share ("" = not said)
# Done for the viewer (contract 6.1 rule 1). A member also counts their own `done_at` on a team task.
OWNER_DONE = (S.APPROVED, S.CANCELLED, S.DONE)
MEMBER_DONE = (S.REVIEW, S.APPROVED, S.CANCELLED, S.DONE)
PERSONAL_ACTIONS = ("tick", "untick", "done", "reopen", "note", "undo")


class TaskForbidden(Exception):
    """A 403 {detail} (+ `code` when the contract names one, e.g. assign_not_allowed)."""

    def __init__(self, detail: str, code: str = "") -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code


class TaskNotFound(Exception):
    """A 404: the task doesn't exist for this caller (same answer as a wrong id, so nothing leaks)."""


class TaskConflict(Exception):
    """A 409 {code, detail, task}: `if_rev` didn't match the task's `rev` (code `conflict`)."""

    def __init__(self, detail: str, code: str = "conflict") -> None:
        super().__init__(detail)
        self.detail = detail
        self.code = code


# --- Who --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Actor:
    """
    Who is calling. `kind` is "owner" or "member"; a member actor carries the member (None only for a PC that isn't
    linked to a member yet, which sees nothing) and, for a PC, its device.
    """

    kind: str
    owner: User
    member: Member | None = None
    device: Device | None = None
    via: str | None = None

    @classmethod
    def for_owner(cls, user: User) -> "Actor":
        return cls("owner", user)

    @classmethod
    def for_device(cls, device: Device) -> "Actor":
        return cls("member", device.owner, device.member if device.member_id else None, device)

    @classmethod
    def for_member(cls, member: Member, via: str | None = None) -> "Actor":
        """
        A member signed in on a phone or the member web (be-core K1 `MemberPrincipal` resolves to this). `via`: the
        `created_via` a create without one records; the D3 view takes it from the session's app (DECISIONS L19).
        """
        return cls("member", member.owner, member, via=via)

    @property
    def is_owner(self) -> bool:
        return self.kind == "owner"

    @property
    def by(self) -> str:
        return BY_OWNER if self.is_owner else BY_MEMBER

    @property
    def member_id(self) -> int | None:
        return None if self.is_owner or self.member is None else self.member.pk

    def default_via(self) -> str:
        if self.via:
            return self.via
        if self.is_owner:
            return Task.Via.DASHBOARD
        return Task.Via.WINDOWS if self.device is not None else Task.Via.LEGACY


# --- Reading ----------------------------------------------------------------------------------------------------


def owner_visible(owner: User) -> QuerySet:
    """Every task the owner may see: assigned, or personal with `owner_can_read` (D3). Deleted personal ones left out."""
    return Task.objects.filter(owner=owner).filter(
        Q(kind=K.ASSIGNED) | Q(kind=K.PERSONAL, visibility=V.OWNER_CAN_READ, deleted_at__isnull=True)
    )


def member_visible(member: Member) -> QuerySet:
    """Assigned tasks the member is on, and their own personal tasks (not deleted)."""
    return Task.objects.filter(owner_id=member.owner_id).filter(
        (Q(kind=K.ASSIGNED) & work_tasks._for_member(member.pk))
        | Q(kind=K.PERSONAL, member_id=member.pk, deleted_at__isnull=True)
    )


def visible(actor: Actor, tombstones: bool = False) -> QuerySet:
    """The caller's visible set. `tombstones`: + their own deleted personal tasks (the owner's readable ones too)."""
    if actor.is_owner:
        qs = owner_visible(actor.owner)
        if tombstones:
            qs = qs | Task.objects.filter(owner=actor.owner, kind=K.PERSONAL, visibility=V.OWNER_CAN_READ,
                                          deleted_at__isnull=False)
        return qs
    if actor.member is None:
        return Task.objects.none()
    qs = member_visible(actor.member)
    if tombstones:
        qs = qs | Task.objects.filter(owner_id=actor.member.owner_id, kind=K.PERSONAL, member_id=actor.member.pk,
                                      deleted_at__isnull=False)
    return qs


def _legacy_task(actor: Actor, task_id: int) -> Task | None:
    if actor.is_owner:
        return work_tasks.task_for_owner(actor.owner, task_id)
    if actor.device is None:
        return None
    return work_tasks.task_for_device(actor.device, task_id)


def get_task(actor: Actor, task_id: int, legacy: bool = False) -> Task | None:
    """One task for this caller, with everything the Task JSON needs (None = not found for them)."""
    if legacy:
        return _legacy_task(actor, task_id)
    return work_tasks.with_details(visible(actor).filter(pk=task_id)).first()


def _require(actor: Actor, task_id: int, legacy: bool) -> Task:
    task = get_task(actor, task_id, legacy)
    if task is None:
        raise TaskNotFound()
    return task


# --- Listing: order (6.1 + L17), keyset cursor and changed_since (L22) ------------------------------------------
#
# Every order keeps open before done for the viewer (DECISIONS L17), then:
#   newest : open by created_at desc / done by the time it became done desc (TD8), then id desc
#   due    : due_at asc, no due last, then created_at desc, then id desc
#   updated: updated_at desc, then id desc
# The cursor is a keyset (sort key values + id of the last row, L22 c): an insert or a move between two page loads
# can't make a client skip or repeat rows, as an offset could. With `changed_since`, after the tasks come the removal
# tombstones (task_gone, L22 b), in their own keyset phase ordered by (at, id).

# (field, descending, nulls_last)
_KEYS: dict[str, list[tuple[str, bool, bool]]] = {
    "newest": [("_done", False, False), ("_sort", True, False)],
    "due": [("_done", False, False), ("due_at", False, True), ("created_at", True, False)],
    "updated": [("_done", False, False), ("updated_at", True, False)],
}
_DATETIME_KEYS = {"_sort", "due_at", "created_at", "updated_at"}
# L22 a: `server_time` is the query time minus this overlap, so a write saved before the query but committed after it
# is still inside the client's next `changed_since` window. Clients dedupe by `rev`.
SYNC_OVERLAP = timedelta(seconds=10)


def _encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, separators=(",", ":"), default=str).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _bad_cursor() -> TaskRefused:
    return TaskRefused("That cursor isn't valid.", field="cursor")


def _decode_cursor(cursor: str | None, order: str) -> dict[str, Any] | None:
    """
    None (first page), {"phase": "tasks", "values": [...], "id": n, "server_time": dt} or
    {"phase": "gone", "at": dt|None, "id": n|None, "server_time": dt}. `server_time` is page 1's (the "s" key): every
    page of one walk answers the same `server_time`, so a row that changes after page 1 sent it is still inside the
    client's next `changed_since` window however long the paging takes (L22 a).
    """
    if not cursor:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode())
    except (ValueError, UnicodeDecodeError):
        raise _bad_cursor() from None
    if not isinstance(data, dict) or data.get("o") != order:
        raise _bad_cursor()  # a cursor only continues the order it was made for
    server_time = _parse_key_time(data.get("s"))
    last_id = data.get("i")
    if last_id is not None and (not isinstance(last_id, int) or isinstance(last_id, bool)):
        raise _bad_cursor()
    if data.get("p") == "g":
        if data.get("a") is None:
            if last_id is not None:
                raise _bad_cursor()
            return {"phase": "gone", "at": None, "id": None, "server_time": server_time}
        if last_id is None:  # a keyset position needs both the time and the id of the last row
            raise _bad_cursor()
        return {"phase": "gone", "at": _parse_key_time(data["a"]), "id": last_id, "server_time": server_time}
    keys = _KEYS[order]
    values = data.get("k")
    if data.get("p") != "t" or not isinstance(values, list) or len(values) != len(keys) or last_id is None:
        raise _bad_cursor()
    out: list[Any] = []
    for (name, _desc, nullable), value in zip(keys, values):
        if value is None:
            if not nullable:
                raise _bad_cursor()
            out.append(None)
        elif name in _DATETIME_KEYS:
            out.append(_parse_key_time(value))
        elif isinstance(value, int) and not isinstance(value, bool):
            out.append(value)
        else:
            raise _bad_cursor()
    return {"phase": "tasks", "values": out, "id": last_id, "server_time": server_time}


def _parse_key_time(value: Any) -> datetime:
    from django.utils.dateparse import parse_datetime

    try:  # a well-formed but impossible time ("2026-13-45T…") raises ValueError
        parsed = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None:
        raise _bad_cursor()
    return parsed if timezone.is_aware(parsed) else parsed.replace(tzinfo=dt_timezone.utc)


def _ordered(actor: Actor, qs: QuerySet, status: str, order: str) -> QuerySet:
    """Filter by open / done for the viewer and sort (contract 6.1, L17). Annotations: `_done` 0/1, `_sort` time."""
    if actor.is_owner:
        qs = qs.annotate(_done=Case(When(status__in=OWNER_DONE, then=Value(1)), default=Value(0),
                                    output_field=IntegerField()))
        done_time: Any = F("status_changed_at")
    else:
        mine = TaskPerson.objects.filter(task=OuterRef("pk"), member_id=actor.member_id).values("done_at")[:1]
        qs = qs.alias(_my_done=Subquery(mine, output_field=DateTimeField())).annotate(
            _done=Case(When(Q(status__in=MEMBER_DONE) | Q(_my_done__isnull=False), then=Value(1)), default=Value(0),
                       output_field=IntegerField())
        )
        done_time = Coalesce(F("_my_done"), F("status_changed_at"))
    # A tombstone (only present with `changed_since`) is returned whatever its status: a client that held the task
    # as done must still learn it was deleted.
    gone = Q(deleted_at__isnull=False)
    if status == "open":
        qs = qs.filter(Q(_done=0) | gone)
    elif status == "done":
        qs = qs.filter(Q(_done=1) | gone)
    if order == "updated":
        return qs.order_by("_done", "-updated_at", "-id")
    if order == "due":
        return qs.order_by("_done", F("due_at").asc(nulls_last=True), "-created_at", "-id")
    qs = qs.annotate(_sort=Case(When(_done=1, then=done_time), default=F("created_at"),
                                output_field=DateTimeField()))
    return qs.order_by("_done", "-_sort", "-id")


def _after(order: str, values: list[Any], last_id: int) -> Q:
    """Rows strictly after the cursor row in `order` (the keyset condition)."""
    keys = _KEYS[order]
    condition = Q(pk__in=[])
    equal = Q()
    for (name, desc, nullable), value in zip(keys, values):
        if value is None:  # only a nulls-last key: nothing sorts after a null inside this key
            beyond, same = Q(pk__in=[]), Q(**{f"{name}__isnull": True})
        else:
            beyond = Q(**{f"{name}__lt" if desc else f"{name}__gt": value})
            if nullable:
                beyond |= Q(**{f"{name}__isnull": True})
            same = Q(**{name: value})
        condition |= equal & beyond
        equal &= same
    return condition | (equal & Q(pk__lt=last_id))


def _key_values(order: str, row: dict[str, Any]) -> list[Any]:
    out = []
    for name, _desc, _nullable in _KEYS[order]:
        value = row[name]
        out.append(value.isoformat() if isinstance(value, datetime) else value)
    return out


def _removal_qs(actor: Actor, since: datetime, scope: str) -> QuerySet:
    """This caller's removal tombstones (L22 b) since `since`: the owner's rows have no member."""
    if not actor.is_owner and actor.member is None:
        return TaskRemoval.objects.none()
    qs = TaskRemoval.objects.filter(owner=actor.owner, at__gte=since)
    qs = qs.filter(member__isnull=True) if actor.is_owner else qs.filter(member=actor.member)
    return qs.filter(kind=scope) if scope != "all" else qs


def list_tasks(
    actor: Actor,
    *,
    legacy: bool = False,
    scope: str = "all",
    status: str = "open",
    member_id: int | None = None,
    group_id: int | None = None,
    order: str = "newest",
    changed_since: datetime | None = None,
    cursor: str | None = None,
    limit: int = LIST_LIMIT_DEFAULT,
) -> dict[str, Any]:
    """
    GET tasks. Legacy: the v1.6 lists as they were (owner `status` + `member`, newest activity first, max 300; device:
    open + approved 7 days) -> {"results": [Task]}. v1.7: {"results", "removed", "next_cursor", "server_time"}
    (contract 7, C31): `scope` all / assigned / personal, `status` open / done / all for the viewer, `order` newest /
    due / updated (done always after open, L17), `changed_since` (updated at or after it, whatever `status` says;
    adds tombstones: deleted personal tasks in `results`, removal tombstones in `removed`, L22 b; older than
    task_gone.KEEP -> 400 on `changed_since`, the client loads the full list), keyset `cursor`, `limit` <= 300 (tasks
    and removal tombstones together). `server_time` = page 1's query time minus SYNC_OVERLAP (L22 a), the same on
    every page of one cursor walk: the value a client sends back as its next `changed_since`.
    """
    if legacy:
        if actor.is_owner:
            return {"results": list(work_tasks.tasks_for_owner(actor.owner, status, member_id))}
        if actor.device is None:
            return {"results": []}
        return {"results": list(work_tasks.tasks_for_device(actor.device))}
    if scope not in SCOPES:
        raise TaskRefused("Pick all, assigned or personal.", field="scope")
    if status not in STATUSES:
        raise TaskRefused("Pick open, done or all.", field="status")
    if order not in ORDERS:
        raise TaskRefused("Pick newest, due or updated.", field="order")
    limit = max(1, min(int(limit or LIST_LIMIT_DEFAULT), LIST_LIMIT_MAX))
    position = _decode_cursor(cursor, order)
    # Page 1 sets the walk's server_time; later pages answer the same one (from the cursor), never their own.
    server_time = position["server_time"] if position is not None else timezone.now() - SYNC_OVERLAP
    stamp = server_time.isoformat()
    if changed_since is not None:
        if changed_since < server_time - task_gone.KEEP:
            # Removal tombstones older than task_gone.KEEP are pruned, so a sync from before then could miss one.
            raise TaskRefused(f"That sync is older than {task_gone.KEEP.days} days. Load the full list again.",
                              field="changed_since")
        # A delta sync returns every task that changed, whatever its status: a client that holds a task as open must
        # learn it became done for the viewer (it places the task by its status); `status` only filters full loads.
        status = "all"

    tasks: list[Task] = []
    next_cursor: str | None = None
    if position is None or position["phase"] == "tasks":
        qs = visible(actor, tombstones=changed_since is not None)
        if scope != "all":
            qs = qs.filter(kind=scope)
        if member_id is not None:
            qs = qs.filter(work_tasks._for_member(member_id))
        if group_id is not None:
            qs = qs.filter(group_id=group_id)
        if changed_since is not None:
            qs = qs.filter(updated_at__gte=changed_since)
        qs = _ordered(actor, qs, status, order)
        if position is not None:
            qs = qs.filter(_after(order, position["values"], position["id"]))
        names = [name for name, _d, _n in _KEYS[order]]
        rows = list(qs.values("pk", *names)[:limit + 1])
        if len(rows) > limit:
            rows = rows[:limit]
            last = rows[-1]
            next_cursor = _encode_cursor({"o": order, "s": stamp, "p": "t", "k": _key_values(order, last),
                                          "i": last["pk"]})
        found = {t.pk: t for t in work_tasks.with_details(Task.objects.filter(pk__in=[r["pk"] for r in rows]))}
        tasks = [found[r["pk"]] for r in rows if r["pk"] in found]
        if next_cursor is not None or changed_since is None:
            return {"results": tasks, "removed": [], "next_cursor": next_cursor, "server_time": server_time}
        position = {"phase": "gone", "at": None, "id": None}
        room = limit - len(rows)
    else:
        if changed_since is None:
            raise _bad_cursor()
        room = limit

    gone: list[TaskRemoval] = []
    if changed_since is not None:
        if room <= 0:  # the tasks filled this page exactly: the tombstones start on the next one
            if _removal_qs(actor, changed_since, scope).exists():
                next_cursor = _encode_cursor({"o": order, "s": stamp, "p": "g", "a": None, "i": None})
        else:
            # One row more than fits tells whether another page follows. A row left out because its task is visible
            # again (an undone take) still moves the keyset on, so paging never stalls on it.
            qs = _removal_qs(actor, changed_since, scope)
            if position.get("at") is not None:
                qs = qs.filter(Q(at__gt=position["at"]) | Q(at=position["at"], pk__gt=position["id"]))
            raw = list(qs.order_by("at", "id")[:room + 1])
            more = len(raw) > room
            raw = raw[:room]
            back = set(visible(actor).filter(pk__in={r.task_id for r in raw}).values_list("pk", flat=True))
            gone = [r for r in raw if r.task_id not in back]
            if more:
                last_row = raw[-1]
                next_cursor = _encode_cursor({"o": order, "s": stamp, "p": "g", "a": last_row.at.isoformat(),
                                              "i": last_row.pk})
    return {"results": tasks, "removed": gone, "next_cursor": next_cursor, "server_time": server_time}


# --- Creating ---------------------------------------------------------------------------------------------------


def _clean_title(value: Any, limit: int = TITLE_MAX) -> str:
    title = " ".join(str(value or "").split())
    if not title:
        raise TaskRefused("Give the task a title.", field="title")
    if len(title) > limit:
        raise TaskRefused(f"Keep the title to {limit} characters.", field="title")
    return title


def _clean_note(value: Any) -> str:
    note = str(value or "").strip()
    if len(note) > NOTE_MAX:
        raise TaskRefused(f"Keep the details to {NOTE_MAX} characters.", field="note")
    return note


def _clean_due(value: Any) -> tuple[date | None, time | None]:
    """`due` = None or {"date": date, "time": time | None} (already parsed by the view's serializer)."""
    if not value:
        return None, None
    day = value.get("date") if isinstance(value, dict) else None
    at = value.get("time") if isinstance(value, dict) else None
    if not isinstance(day, date) or isinstance(day, datetime):
        raise TaskRefused("Pick a due date.", field="due")
    if at is not None and not isinstance(at, time):
        raise TaskRefused("Pick a due time, or none.", field="due")
    return day, at


def _clean_checklist(items: Any, personal: bool) -> list[Any]:
    """
    `checklist` = [{"title", "id"?, "done"?, "owner_id"?}] (a plain string is a title). The shape is checked here as
    well as by the D3 serializer, so no caller can hand the step writers something they can't read.
    """
    if items is None:
        return []
    if not isinstance(items, (list, tuple)):
        raise TaskRefused("Send the steps as a list.", field="checklist")
    items = list(items)
    if len(items) > CHECKLIST_MAX:
        raise TaskRefused(f"A task has at most {CHECKLIST_MAX} steps.", field="checklist")
    for item in items:
        if isinstance(item, str):
            continue
        if not isinstance(item, dict) or not isinstance(item.get("title"), str):
            raise TaskRefused("Each step needs a title.", field="checklist")
        for key in ("id", "owner_id"):
            value = item.get(key)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
                raise TaskRefused("That step isn't valid.", field="checklist")
        if item.get("done") is not None and not isinstance(item["done"], bool):
            raise TaskRefused("That step isn't valid.", field="checklist")
        if personal and item.get("owner_id") is not None:
            raise TaskRefused("Steps of your own task have no person.", field="checklist")
    return items


def _check_source(actor: Actor, source: Any) -> dict[str, Any]:
    """`source` = {kind, id?, url?}: Make task from a line checks the caller can see that line (400 otherwise); from a
    note (v1.9 BD9, specs/v19.md §3.4) that the caller is in the note's audience, and never a Secret card (400)."""
    if not source:
        return {}
    kind = str(source.get("kind") or "")
    if kind not in SOURCE_KINDS:
        raise TaskRefused("Pick what the task was made from.", field="source")
    line_id = source.get("id")
    url = str(source.get("url") or "")
    if len(url) > 2000:
        raise TaskRefused("That link is too long.", field="source")
    if kind in ("chat_line", "admin_line"):
        if not isinstance(line_id, int) or isinstance(line_id, bool) or not _can_see_line(actor, kind, line_id):
            raise TaskRefused("That message wasn't found.", field="source")
    elif kind == "note":
        if not isinstance(line_id, int) or isinstance(line_id, bool) or not _can_see_note(actor, line_id):
            raise TaskRefused("That note wasn't found.", field="source")
    elif kind == "page" and not url:
        raise TaskRefused("Give the page's link.", field="source")
    app = ""
    if kind == "share":
        # v2.0 WA-01 (specs/v20.md V8, tasks §6.5): which app shared it, a label only (never the sender or the chat).
        app = str(source.get("app") or "")
        if app not in SHARE_APPS:
            raise TaskRefused("Pick whatsapp, gallery, files or other.", field="source")
    return {"source_kind": kind, "source_id": line_id if isinstance(line_id, int) else None, "source_url": url,
            "source_app": app}


def _can_see_note(actor: Actor, note_id: int) -> bool:
    """BD9: the note is live and in the caller's audience (z_notes.access, the one audience rule), and not a Secret
    card (its value is never copied anywhere, §3.4). A PC without a member sees no note."""
    from z_notes.access import note_for_task
    from z_notes.models import Note
    from z_notes.viewer import Viewer

    if actor.is_owner:
        viewer = Viewer("owner", actor.owner)
    elif actor.member is not None:
        viewer = Viewer("member", actor.owner, actor.member, "device" if actor.device is not None else "member")
    else:
        return False
    note = note_for_task(viewer, note_id)
    return note is not None and note.kind != Note.Kind.SECRET


def _can_see_line(actor: Actor, kind: str, line_id: int) -> bool:
    if kind == "admin_line":
        qs = Message.objects.filter(pk=line_id, owner=actor.owner)
        if not actor.is_owner:
            if actor.member is None:
                return False
            qs = qs.filter(member=actor.member)
        return qs.exists()
    from z_chat import services as chat
    from z_chat.models import ChatMessage

    line = ChatMessage.objects.filter(pk=line_id, deleted_at__isnull=True).select_related("conversation").first()
    if line is None or line.conversation.owner_id != actor.owner.pk:
        return False
    if actor.is_owner:  # groups only: the owner never reaches a direct chat
        conv = chat.group_for_owner(actor.owner, line.conversation_id)
        row = None
    else:
        if actor.member is None:
            return False
        found = chat.conversation_for_member(actor.member, line.conversation_id)
        if found is None:
            return False
        conv, row = found
    return conv is not None and chat.visible_lines(conv, row).filter(pk=line_id).exists()


# The apps a member (a PC or a member session) can make a task from. The owner's apps (dashboard, business) and the
# server's own labels (repeat, legacy) are refused, so a member's task never claims an app they can't use.
MEMBER_VIAS = frozenset({
    Task.Via.MEMBER_APP, Task.Via.MEMBER_WEB, Task.Via.WINDOWS, Task.Via.EXTENSION, Task.Via.ANDROID, Task.Via.VOICE,
    Task.Via.CHAT,
})


def _clean_via(actor: Actor, via: Any) -> str:
    if not via:
        return actor.default_via()
    if via not in Task.Via.values or via in (Task.Via.REPEAT, Task.Via.LEGACY):
        raise TaskRefused("Say which app made the task.", field="created_via")
    if not actor.is_owner and via not in MEMBER_VIAS:
        raise TaskRefused("Say which app made the task.", field="created_via")
    return str(via)


def _clean_client_id(client_id: Any) -> str | None:
    if client_id in (None, ""):
        return None
    if not isinstance(client_id, str) or not CLIENT_ID.fullmatch(client_id):
        raise TaskRefused("Not a task id.", field="client_id")
    return client_id


def _same_create(actor: Actor, client_id: str | None) -> Task | None:
    """The task this creator already made with this `client_id` (a retry), if any."""
    if client_id is None:
        return None
    if actor.is_owner:
        qs = Task.objects.filter(owner=actor.owner, created_by=BY_OWNER, client_id=client_id)
    else:
        qs = Task.objects.filter(owner=actor.owner, member=actor.member, created_by=BY_MEMBER,
                                 created_by_member=actor.member, client_id=client_id)
    return qs.order_by("id").first()


def _existing(actor: Actor, task: Task) -> Task:
    """
    A `client_id` retry's answer: the task as this caller sees it, loaded with its details. A personal task deleted
    since comes back as its tombstone (`deleted_at` set) so the view can answer it as gone, not as a live create.
    """
    return work_tasks.with_details(visible(actor, tombstones=True).filter(pk=task.pk)).first() or task


def _resolve_people(actor: Actor, who: Any) -> tuple[list[Member], Any]:
    """Owner `who`: {member_ids, group_id}: the people (group's current people when no ids) and the group."""
    from z_chat.models import Conversation

    who = who or {}
    if who.get("me"):
        raise TaskRefused("Pick people from your team.", field="member_ids")
    group = None
    if who.get("group_id"):
        group = Conversation.objects.filter(owner=actor.owner, kind="group", pk=who["group_id"]).first()
        if group is None:
            raise TaskRefused("That group wasn't found.", field="group_id")
    ids = list(dict.fromkeys(who.get("member_ids") or []))
    if not ids and group is not None:
        ids = list(group.people.filter(left_at__isnull=True, member__is_active=True)
                   .order_by("joined_at", "id").values_list("member_id", flat=True))
    found = {m.pk: m for m in Member.objects.filter(owner=actor.owner, pk__in=ids)}
    if len(found) != len(ids) or not ids:
        raise TaskRefused("Pick people from your team.", field="member_ids")
    return [found[i] for i in ids], group


def create(actor: Actor, *, legacy: bool = False, attachment_ids: Any = None, attachment_refs: Any = None,
           **fields: Any) -> tuple[Task, bool]:
    """
    POST tasks (contract 6.5); `_create` below has the rules. One transaction holds the task, its files
    (`attachment_ids`, D5: each claimed from the caller's own unattached registrations; any refusal leaves no task) and
    its `task.upsert` (reason `created`, D7). A `client_id` retry claims nothing and emits nothing. v1.8
    `attachment_refs` (spec v18 §3.8, tasks C36): ready Drive files the caller may already open, each attached as a
    copy row (same all-or-nothing rule, same 20-file cap).
    """
    ids = list(attachment_ids or [])
    refs = list(attachment_refs or [])
    with transaction.atomic():
        if ids or refs:
            _files_allowed(actor)  # R4: a member session gets 403 files_need_pc before anything is made
        task, created = _create(actor, legacy=legacy, **fields)
        if not created:
            return task, False
        stamp = lww_stamp(actor, fields.get("client_updated_at"))  # tasks C37: the files keep the PC's clock too
        for file_id in ids:
            _attach(actor, task, file_id, new=True, stamp=stamp)
        for file_ref in refs:
            _attach(actor, task, file_ref, new=True, ref=True, stamp=stamp)
        task_events.upsert(task.pk, "created", actor)
    if ids or refs:
        task = get_task(actor, task.pk, legacy) or task
    return task, True


def _create(
    actor: Actor,
    *,
    legacy: bool = False,
    title: Any,
    who: dict[str, Any] | None = None,
    note: Any = "",
    due: Any = None,
    due_at: datetime | None = None,
    priority: str = Task.Priority.NORMAL,
    checklist: Any = None,
    mode: str | None = None,
    in_order: bool = False,
    repeat: str | None = None,
    post_in_group: bool = True,
    source: Any = None,
    created_via: Any = None,
    client_id: Any = None,
    client_updated_at: datetime | None = None,
) -> tuple[Task, bool]:
    """
    POST tasks (contract 6.5). Returns (task, created); a repeated `client_id` from the same creator returns the task
    it already made, created = False, nothing new. Owner: an assigned task to `who.member_ids` and/or `who.group_id`.
    Member: `who.me` only -> a personal task (`private`, D3). Legacy (owner, the v1.4 / FR-20 POSTs): `due_at`, the
    legacy limits checked by their serializers, created_via "legacy", no client_id or source. `client_updated_at`
    (tasks C37): read for a PC only (`lww_stamp`), ignored for the owner and member sessions.
    """
    if not actor.is_owner:
        if legacy:
            raise TaskForbidden("Only the owner sends tasks.")
        return _create_personal(actor, title=title, who=who, note=note, due=due, priority=priority,
                                checklist=checklist, mode=mode, in_order=in_order, repeat=repeat, source=source,
                                created_via=created_via, client_id=client_id,
                                client_updated_at=lww_stamp(actor, client_updated_at))
    if legacy:
        members, group = _resolve_people(actor, who)
        task = work_tasks.create_team_task(
            actor.owner, members, title, note, due_at, priority, checklist or [], mode=mode or Task.Mode.ALL,
            in_order=in_order, repeat=repeat or "", group=group, post_in_group=post_in_group,
        )
        return task, True

    client_id = _clean_client_id(client_id)
    again = _same_create(actor, client_id)
    if again is not None:
        return _existing(actor, again), False
    title = _clean_title(title)
    note = _clean_note(note)
    day, at = _clean_due(due)
    steps = _clean_checklist(checklist, personal=False)
    fields = {**_check_source(actor, source), "created_via": _clean_via(actor, created_via), "client_id": client_id}
    members, group = _resolve_people(actor, who)
    if priority not in Task.Priority.values:
        raise TaskRefused("Pick normal or high.", field="priority")
    if mode is not None and mode not in Task.Mode.values:
        raise TaskRefused("Pick everyone or any one of them.", field="mode")
    if repeat and repeat not in Task.Repeat.values:
        raise TaskRefused("Pick how it repeats.", field="repeat")
    if client_id is not None and Task.objects.filter(member=members[0], client_id=client_id).exists():
        raise TaskRefused("That task id is already used.", field="client_id")
    probe = Task(owner=actor.owner)
    task_due.set_pair(probe, day, at)
    fields.update(due_date=probe.due_date, due_time=probe.due_time)
    try:
        with transaction.atomic():
            task = work_tasks.create_team_task(
                actor.owner, members, title, note, probe.due_at, priority, steps, mode=mode or Task.Mode.ALL,
                in_order=bool(in_order), repeat=repeat or "", group=group, post_in_group=post_in_group, fields=fields,
            )
    except IntegrityError:
        again = _same_create(actor, client_id)  # two retries raced: the other one made it
        if again is None:
            raise
        return _existing(actor, again), False
    return get_task(actor, task.pk) or task, True


def lww_stamp(actor: Actor, client_updated_at: datetime | None, now: datetime | None = None) -> datetime | None:
    """
    tasks C37 (DECISIONS L74(2)): the PC's own clock for a write of its member's personal task, or None (server time,
    as before). Only a Device caller's stamp counts: owner and member-session callers are unchanged. A stamp beyond
    FUTURE_SLACK counts as now (`todo_move.when`, the legacy PUT's rule), so a PC whose clock runs far ahead can't win
    for ever.
    """
    if client_updated_at is None or actor.is_owner or actor.device is None:
        return None
    from . import todo_move

    return todo_move.when(client_updated_at, now)


def pc_clock(stored: datetime | None, stamp: datetime | None, now: datetime) -> datetime:
    """
    The `client_updated_at` a write leaves on a personal task (tasks C37, wave 9 findings 1/8). Without a PC stamp:
    server time, as before. With one (a Device's action, file or delete): the PC's own clock, never moved back, so the
    PC's later PATCH (its clock again) is compared on one clock with its own tick, done, file or delete. A server-time
    write from another device can still sit ahead of a slow PC clock (L16, accepted).
    """
    if stamp is None:
        return now
    return stamp if stored is None or stamp > stored else stored


def far_ahead(actor: Actor, client_updated_at: datetime | None, now: datetime | None = None) -> bool:
    """A Device PATCH whose clock is beyond FUTURE_SLACK (wave 9 finding 10): refused with 400 `clock_skew`, because
    counting it as "now" would let every replay of the same queued edit win again (each replay gets a later now)."""
    from . import todo_move

    if client_updated_at is None or actor.is_owner or actor.device is None:
        return False
    return client_updated_at > (now or timezone.now()) + todo_move.FUTURE_SLACK


class ClockSkew(TaskRefused):
    """400 `clock_skew` on `client_updated_at` (+ `server_time`): the PC's clock runs more than a day ahead."""

    def __init__(self) -> None:
        super().__init__("This PC's clock is more than a day ahead. Fix the clock, or send the edit without "
                         "client_updated_at.", field="client_updated_at")


def _create_personal(actor: Actor, *, title: Any, who: Any, note: Any, due: Any, priority: str, checklist: Any,
                     mode: Any, in_order: Any, repeat: Any, source: Any, created_via: Any,
                     client_id: Any, client_updated_at: datetime | None = None) -> tuple[Task, bool]:
    member = actor.member
    if member is None:
        raise TaskForbidden("This PC isn't linked to a member.")
    who = who or {}
    others = [i for i in (who.get("member_ids") or []) if i != member.pk]
    if others or who.get("group_id"):
        raise TaskForbidden("You can add tasks for yourself only.", code="assign_not_allowed")
    if not who.get("me") and not who.get("member_ids"):
        raise TaskRefused("Say who the task is for.", field="who")
    if mode not in (None, "", Task.Mode.ALL):
        raise TaskRefused("Your own task has no team mode.", field="mode")
    if repeat:
        raise TaskRefused("Your own task doesn't repeat.", field="repeat")
    client_id = _clean_client_id(client_id)
    again = _same_create(actor, client_id)
    if again is not None:
        return _existing(actor, again), False
    title = _clean_title(title)
    note = _clean_note(note)
    day, at = _clean_due(due)
    steps = _clean_checklist(checklist, personal=True)
    if priority not in Task.Priority.values:
        raise TaskRefused("Pick normal or high.", field="priority")
    fields = {**_check_source(actor, source), "created_via": _clean_via(actor, created_via)}
    if client_id is not None and Task.objects.filter(member=member, client_id=client_id).exists():
        raise TaskRefused("That task id is already used.", field="client_id")
    if client_id is None:
        # TASK-06 (contract 9.2): old agents know a to-do by its client id only (they drop one without), so a personal
        # task made without one gets a server id, `s` + 31 hex characters, kept for good.
        from .member_todos import server_client_id

        client_id = server_client_id()
    now = timezone.now()
    try:
        with transaction.atomic():
            task = Task(
                owner=actor.owner, member=member, title=title, note=note, priority=priority, status=S.TODO,
                status_changed_at=now, status_changed_by=BY_MEMBER, in_order=bool(in_order),
                kind=K.PERSONAL, visibility=V.PRIVATE, created_by=BY_MEMBER, created_by_member=member,
                client_id=client_id, client_updated_at=client_updated_at or now, **fields,
            )
            task_due.set_pair(task, day, at)
            task.save()
            TaskPerson.objects.create(task=task, member=member, position=0, seen_at=now)
            rows = []
            for item in steps:
                step_title = work_tasks._clean_title(item.get("title") if isinstance(item, dict) else item)
                if step_title:
                    rows.append(TaskStep(task=task, title=step_title, position=len(rows)))
            TaskStep.objects.bulk_create(rows)
            work_tasks._log(task, BY_MEMBER, "created", at=now, member=member)
    except IntegrityError:
        again = _same_create(actor, client_id)
        if again is None:
            raise
        return _existing(actor, again), False
    email = member.email
    transaction.on_commit(lambda: track("task.created", {"kind": "personal", "steps": len(rows),
                                                         "via": task.created_via}, actor_email=email, ref=task))
    return get_task(actor, task.pk) or task, True


# --- Editing ----------------------------------------------------------------------------------------------------


def _check_rev(task_id: int, if_rev: int | None) -> Task:
    """The task, locked; `if_rev` given and not the task's rev -> 409 conflict."""
    locked = Task.objects.select_for_update().get(pk=task_id)
    if if_rev is not None and locked.rev != if_rev:
        raise TaskConflict("Someone changed this task. Here it is now.")
    return locked


def edit(actor: Actor, task_id: int, data: dict[str, Any], *, if_rev: int | None = None,
         legacy: bool = False, client_updated_at: datetime | None = None) -> Task:
    """PATCH; `_edit` has the rules. D7: `task.upsert` (reason `edited`) in the same transaction when it changed. An
    edit that changes the task's people sends `people_changed` with the added ids instead (DECISIONS L67), so only the
    added people get "New task". `client_updated_at`: tasks C37, a PC's clock (`lww_stamp`)."""
    if far_ahead(actor, client_updated_at):
        raise ClockSkew()
    with transaction.atomic():
        before = task_events.rev_of(task_id)
        people_before = task_events.people_ids(task_id)
        task = _edit(actor, task_id, data, if_rev=if_rev, legacy=legacy,
                     stamp=lww_stamp(actor, client_updated_at))
        people_after = task_events.people_ids(task_id)
        if people_after != people_before:
            added = sorted(people_after - people_before)
            task_events.upsert(task_id, "people_changed", actor, rev_before=before, added=added)
        else:
            task_events.upsert(task_id, "edited", actor, rev_before=before)
    return task


def _edit(actor: Actor, task_id: int, data: dict[str, Any], *, if_rev: int | None = None,
          legacy: bool = False, stamp: datetime | None = None) -> Task:
    """
    PATCH a task (contract 7). Owner: assigned tasks, not when cancelled (as v1.6). Member: their own personal task.
    v1.7 fields: title, note, due ({date, time} | None), priority, checklist, repeat, in_order, mode (P2), `if_rev`.
    Legacy (owner only, v1.6 shape): title, note, due_at, priority, repeat, in_order, steps; `mode` is not read there.
    """
    task = _require(actor, task_id, legacy)
    if legacy:
        if not actor.is_owner:
            raise TaskForbidden("Only the owner edits a task.")
        work_tasks.edit_task(actor.owner, task, data)
        return _require(actor, task_id, legacy)
    if task.kind == K.ASSIGNED and not actor.is_owner:
        raise TaskForbidden("Only the owner edits a task.")
    if task.kind == K.PERSONAL and actor.is_owner:
        raise TaskForbidden(f"Only {work_tasks.first_name(task.member.name)} edits their own task.")
    changes: dict[str, Any] = {}
    if "title" in data:
        changes["title"] = _clean_title(data["title"])
    if "note" in data:
        changes["note"] = _clean_note(data["note"])
    if "due" in data:
        changes["due"] = _clean_due(data["due"]) if data["due"] else None
    if "priority" in data:
        if data["priority"] not in Task.Priority.values:
            raise TaskRefused("Pick normal or high.", field="priority")
        changes["priority"] = data["priority"]
    if "in_order" in data:
        changes["in_order"] = bool(data["in_order"])
    if "checklist" in data:
        changes["steps"] = _clean_checklist(data["checklist"], personal=task.kind == K.PERSONAL)
    if task.kind == K.PERSONAL:
        if data.get("mode") not in (None, Task.Mode.ALL):
            raise TaskRefused("Your own task has no team mode.", field="mode")
        if data.get("repeat"):
            raise TaskRefused("Your own task doesn't repeat.", field="repeat")
        with transaction.atomic():
            if stamp is not None:
                # tasks C37: last write wins by the PC's clock, checked under the task's lock before `if_rev` (an
                # older edit lost to a newer one, so its rev is no conflict to show). Older or the same: 200 with the
                # task as it stands, nothing written, no event (its rev doesn't move).
                last = Task.objects.select_for_update().values_list("client_updated_at", flat=True).get(pk=task.pk)
                if last is not None and stamp <= last:
                    return _require(actor, task_id, legacy)
            _check_rev(task.pk, if_rev)
            _edit_personal(actor, task.pk, changes, stamp=stamp)
        return _require(actor, task_id, legacy)
    if "repeat" in data:
        if (data["repeat"] or "") not in Task.Repeat.values:
            raise TaskRefused("Pick how it repeats.", field="repeat")
        changes["repeat"] = data["repeat"] or ""
    if "mode" in data:
        if data["mode"] not in Task.Mode.values:
            raise TaskRefused("Pick everyone or any one of them.", field="mode")
        changes["mode"] = data["mode"]
    with transaction.atomic():
        _check_rev(task.pk, if_rev)
        work_tasks.edit_task(actor.owner, task, changes)
    return _require(actor, task_id, legacy)


def _edit_personal(actor: Actor, task_id: int, changes: dict[str, Any], stamp: datetime | None = None) -> None:
    task = Task.objects.select_for_update().get(pk=task_id)
    fields: list[str] = []
    for name in ("title", "note", "priority", "in_order"):
        if name in changes and getattr(task, name) != changes[name]:
            setattr(task, name, changes[name])
            fields.append(name)
    if "due" in changes:
        day, at = changes["due"] or (None, None)
        old = (task.due_at, task.due_date, task.due_time)
        task_due.set_pair(task, day, at)
        if (task.due_at, task.due_date, task.due_time) != old:
            fields.append("due_at")
    if "steps" in changes:
        before = [(s.title, s.done) for s in task.steps.all()]
        work_tasks._replace_steps(task, changes["steps"], {task.member_id})
        steps = list(task.steps.all())
        if [(s.title, s.done) for s in steps] != before:
            fields.append("steps")
            if task.status != S.DONE:  # a checklist edit never finishes it; done is its own action
                moved = S.PROGRESS if any(s.done for s in steps) else S.TODO
                if task.status != moved:
                    work_tasks._move(task, moved, BY_MEMBER, timezone.now())
    if not fields:
        if stamp is not None:
            # tasks C37: a newer PC edit that changes nothing still moves the clock (as the legacy PUT), so an older
            # edit arriving after it can't win. No rev, no event: the task's JSON is the same.
            Task.objects.filter(pk=task_id).update(client_updated_at=stamp)
        return
    # X-18: an old agent sees the change at its next to-do sync; a PC's own clock when it sent one (tasks C37).
    task.client_updated_at = stamp or timezone.now()
    task.save()
    work_tasks._log(task, BY_MEMBER, "edited", ", ".join(fields), member=actor.member)


# --- Actions ----------------------------------------------------------------------------------------------------


def act(actor: Actor, task_id: int, action: str, *, legacy: bool = False,
        client_updated_at: datetime | None = None, **options: Any) -> Task:
    """
    POST tasks/<id>/action/; `_act` has the rules. D7, in the same transaction: `task.upsert` when the Task JSON changed
    (reason `action:<word>`, `undone`, `due_moved`, `reassigned`, contract 8), `task.upsert` (reason `created`) for a
    repeat copy an approve made; `task.removed` for people an any-mode take or a reassign took off, and for the repeat
    copy an undone approve deleted, comes from `task_gone.record`. (An approve makes a copy only when the task has none
    yet, `work_tasks.owner_action`, so no older copy changes with it.) `client_updated_at`: a PC's clock for its
    personal task (tasks C37, `pc_clock`); it never refuses the action, it only dates it.
    """
    with transaction.atomic():
        before = task_events.rev_of(task_id)
        since = TaskActivity.objects.filter(task_id=task_id).order_by("-id").values_list("id", flat=True).first() or 0
        copies = set(Task.objects.filter(repeat_of_id=task_id).values_list("pk", flat=True))
        task = _act(actor, task_id, action, legacy=legacy, stamp=lww_stamp(actor, client_updated_at), **options)
        words = TaskActivity.objects.filter(task_id=task_id, pk__gt=since).order_by("id").values_list("action",
                                                                                                         flat=True)
        task_events.upsert(task_id, task_events.reason_for(action, list(words)), actor, rev_before=before)
        for copy_id in sorted(set(Task.objects.filter(repeat_of_id=task_id).values_list("pk", flat=True)) - copies):
            task_events.upsert(copy_id, "created", actor)
    return task


def _act(
    actor: Actor,
    task_id: int,
    action: str,
    *,
    legacy: bool = False,
    note: str = "",
    step_id: int | None = None,
    step_done: bool | None = None,
    member_id: int | None = None,
    from_member_id: int | None = None,
    due_at: datetime | None = None,
    undo_of: int | None = None,
    stamp: datetime | None = None,
) -> Task:
    """
    POST tasks/<id>/action/. Owner: approve, reopen, cancel, restore, nudge, reply, reassign, move_due, undo (assigned
    tasks). Member on an assigned task: seen, accept, start, tick, untick, help, cantdo, finish, done, note, undo. Member
    on their personal task: tick, untick, done, reopen, note, undo. Raises TaskRefused (400), UndoRefused (409),
    TaskForbidden (403), TaskNotFound (404). Returns the task as the caller sees it now.
    """
    task = _require(actor, task_id, legacy)
    if actor.is_owner:
        if task.kind == K.PERSONAL:
            raise TaskForbidden(f"Only {work_tasks.first_name(task.member.name)} works on their own task.")
        if action not in work_tasks.OWNER_ACTIONS:
            raise TaskRefused("That isn't something you can do to a task.")
        work_tasks.owner_action(actor.owner, task, action, note, member_id=member_id, due_at=due_at,
                                from_member_id=from_member_id, undo_of=undo_of)
    elif actor.member is None:
        raise TaskNotFound()
    elif task.kind == K.PERSONAL:
        _personal_action(actor.member, task, action, note, step_id, step_done, undo_of, stamp)
    else:
        if action not in work_tasks.MEMBER_ACTIONS:
            raise TaskRefused("That isn't something you can do to a task.")
        work_tasks.act_as_member(actor.member, task, action, note, step_id, step_done, undo_of)
    return _require(actor, task_id, legacy)


@transaction.atomic
def _personal_action(member: Member, task: Task, action: str, note: str, step_id: int | None,
                     step_done: bool | None, undo_of: int | None, stamp: datetime | None = None) -> None:
    """
    A personal task (contract 6.4): todo -> (progress when a step is ticked) -> done. Done (and the tick of the last
    step) is undoable for 5 minutes by the member; after that it is locked for good (D1, "own to-dos included").
    """
    if action not in PERSONAL_ACTIONS:
        raise TaskRefused("That isn't something you can do to your own task.")
    task = Task.objects.select_for_update().get(pk=task.pk)
    now = timezone.now()
    note = (note or "").strip()
    email = member.email
    # X-18 (saved with the task by every write below); a PC's own clock when it sent one (tasks C37).
    task.client_updated_at = pc_clock(task.client_updated_at, stamp, now)
    if action == "undo":
        undone = task_undo.undo(task, BY_MEMBER, member, undo_of, now)
        transaction.on_commit(lambda: track("task.undone", {"by": "member", "action": undone.action, "kind": "personal"},
                                            actor_email=email, ref=task))
        return
    people = work_tasks._ensure_people(task)
    steps = list(task.steps.select_for_update().order_by("position", "id"))
    if action == "reopen":
        if task.status != S.DONE:
            return  # before done: nothing to reopen
        row = task_undo.open_finish(task, member, now)
        if row is None:
            raise TaskRefused("This task is done and locked.")
        task_undo.undo(task, BY_MEMBER, member, row.pk, now)
        return
    if action == "note" and step_id is None:
        if not note:
            raise TaskRefused("Write a note or pick a step.", field="note")
        work_tasks._log(task, BY_MEMBER, "note", note, at=now, member=member)
        task.save()
        return
    since_id = task_undo.last_activity_id(task)
    before = task_undo.snapshot(task, people, steps)
    if action == "done":
        if task.status == S.DONE:
            return
        _personal_done(task, people, member, note, now)
    else:  # tick / untick / note on a step
        step = next((s for s in steps if s.pk == step_id), None)
        if step is None:
            raise TaskRefused("That step isn't on this task." if step_id is not None else "Pick a step.",
                              field="step_id")
        done = {"tick": True, "untick": False}.get(action, (not step.done) if step_done is None else bool(step_done))
        if step.done == done and not (action == "note" and note):
            return  # asking for what the step already is: a no-op (an outbox may send it twice)
        if task.status == S.DONE and task_undo.open_finish(task, member, now) is None:
            raise TaskRefused("This task is done and locked.")  # D1: own tasks are locked for good after 5 min
        if step.done != done:
            _personal_tick(task, people, steps, step, done, member, now)
        if action == "note" and note:
            work_tasks._log(task, BY_MEMBER, "note", note, at=now, member=member)
    task.save()
    if task_undo.mark_undoable(task, since_id, BY_MEMBER, member, before, now) is not None:
        transaction.on_commit(lambda: track("task.done", {"by": "member", "kind": "personal"}, actor_email=email,
                                            ref=task))


def _personal_done(task: Task, people: list[TaskPerson], member: Member, note: str, now: datetime) -> None:
    work_tasks._move(task, S.DONE, BY_MEMBER, now)
    for p in people:
        p.seen_at = p.seen_at or now
        p.done_at = now
        p.save(update_fields=["seen_at", "done_at"])
    # No owner feed row and no push for a personal task (X-20): `_announce` is never called here.
    work_tasks._log(task, BY_MEMBER, "done", note, at=now, member=member)


def _personal_tick(task: Task, people: list[TaskPerson], steps: list[TaskStep], step: TaskStep, done: bool,
                   member: Member, now: datetime) -> None:
    index = steps.index(step)
    if done:
        if task.in_order:
            first_open = next((i for i, s in enumerate(steps[:index]) if not s.done), None)
            if first_open is not None:
                raise TaskRefused(f"Step {first_open + 1} comes first.", field="step_id")
        step.done, step.done_by, step.done_at = True, member, now
    else:
        if task.in_order and any(s.done for s in steps[index + 1:]):
            raise TaskRefused("Untick the later steps first.", field="step_id")
        if task.status == S.DONE:  # back from done: only inside the 5-min window of its done
            row = task_undo.open_finish(task, member, now)
            if row is None:
                raise TaskRefused("This task is done and locked.")
            row.undone_at = now
            row.save(update_fields=["undone_at"])
            for p in people:
                p.done_at = None
                p.save(update_fields=["done_at"])
        step.done, step.done_by, step.done_at = False, None, None
    step.save(update_fields=["done", "done_by", "done_at"])
    work_tasks._log(task, BY_MEMBER, "step_done" if done else "step_undone", step.title, at=now, member=member)
    if done and all(s.done for s in steps) and task.status != S.DONE:
        _personal_done(task, people, member, "", now)
    elif task.status != S.DONE or not done:
        status = S.PROGRESS if any(s.done for s in steps) else S.TODO
        if task.status != status:
            work_tasks._move(task, status, BY_MEMBER, now)


# --- Deleting ---------------------------------------------------------------------------------------------------


@transaction.atomic
def delete(actor: Actor, task_id: int, client_updated_at: datetime | None = None) -> None:
    """
    DELETE a task (contract 7): a member's own personal task only (soft delete, the tombstone stays for syncs). Its words
    go, as a to-do's do (member_todos.py): title, note, due and steps are erased. Assigned tasks: cancel instead (403).
    """
    task = _require(actor, task_id, legacy=False)
    if task.kind == K.ASSIGNED:
        raise TaskForbidden("Cancel it instead." if actor.is_owner else "Only the owner can remove this task.")
    if actor.is_owner:
        raise TaskForbidden(f"Only {work_tasks.first_name(task.member.name)} removes their own task.")
    task = Task.objects.select_for_update().get(pk=task.pk)
    now = timezone.now()
    task.deleted_at = now
    task.client_updated_at = pc_clock(task.client_updated_at, lww_stamp(actor, client_updated_at), now)
    task.title, task.note = "", ""
    task_due.set_pair(task, None, None)
    task.save()
    TaskStep.objects.filter(task=task).delete()
    _stop_files(task, task.deleted_at)
    work_tasks._log(task, BY_MEMBER, "deleted", at=now, member=actor.member)
    # D7: the member (+ the owner when it could read the task) drop it; the tombstone stays for syncs.
    task_events.removed(task, [task.member_id], "deleted", rev=task.rev, owner_too=True)


# --- Attachments (D5: contract 6.6, R4, DECISIONS L38) -----------------------------------------------------------
#
# A file stays on the sender's device (v1.5 round 2): the server keeps the record (`z_chat.ChatFile`, attach target
# `task`) and the relay streams it while the holder is online ("Opens while {name}'s PC is on", L38). v1.7: only a PC
# (`Device`) or the owner's browser can hold one, so a `Member` session gets 403 files_need_pc on attach (R4); it may
# still remove a file it added and download through the member file routes (member-api F3-F5).

FILES_PER_TASK = 20  # L38: files that can still be opened (stopped, lost or too old ones don't count)
FILES_NEED_PC = "Add files from the Zinwe app on your PC."
FILE_KINDS = ("image", "document", "file")  # L38: no video on tasks in v1.7 (and no audio: voice notes are chat)
FILE_TYPE_REFUSED = "This type of file can't go on a task."


def _files_allowed(actor: Actor) -> None:
    """R4: a member session (a phone, the member web) can't hold a file. v1.8 (core C47 A4, tasks C36): with the
    company's Google Drive connected it may attach files it registered for Drive (z_chat.files.bind checks each one);
    without Drive it gets 403 files_need_pc as in v1.7."""
    if not actor.is_owner and actor.device is None:
        from z_drive.status import is_connected

        if not is_connected(actor.owner.pk):
            raise TaskForbidden(FILES_NEED_PC, code="files_need_pc")


def _file_task(actor: Actor, task_id: int) -> Task:
    """The task, for adding a file: the owner's assigned tasks, a member's assigned tasks they are on or their own
    personal task (contract 2: the owner has no file rights on a personal task)."""
    task = _require(actor, task_id, legacy=False)
    if actor.is_owner and task.kind == K.PERSONAL:
        raise TaskForbidden(f"Only {work_tasks.first_name(task.member.name)} adds files to their own task.")
    return task


def _usable_files(qs: QuerySet, now: datetime) -> QuerySet:
    """The files whose `state` is `ok` (z_chat.files.state): not stopped, not gone, not too old. Only these count
    towards FILES_PER_TASK (L38): a task whose files ran out after 30 days takes new ones (review finding 4)."""
    from z_chat import files

    ready = Q(store=files.STORE_DRIVE, drive_state=files.DRIVE_READY)  # v1.8: ready in Drive, no end date
    return qs.filter(stopped_at__isnull=True, deleted_at__isnull=True).exclude(drive_state=files.DRIVE_MISSING).filter(
        Q(gone_at__isnull=True) | ready).filter(
        Q(expires_at__gt=now)
        | Q(expires_at__isnull=True, created_at__gt=now - timedelta(days=files.FILE_KEEP_DAYS))
        | ready
    )


def _copy_ref(actor: Actor, task: Task, file_ref: Any, *, new: bool) -> Any:
    """v1.8 (spec v18 §3.8, tasks C36): a copy row of a ready Drive file the caller may already open, made for this
    task (or the task being created). Same refusals as a chat line's `file_ref` (z_chat.files.copy_ref)."""
    from z_chat import files

    if actor.is_owner:
        def may_open(f: Any) -> bool:
            return files.owner_may_get(actor.owner, f)
    else:
        def may_open(f: Any) -> bool:
            return files.member_may_get(actor.member, f)
    personal = task.kind == K.PERSONAL
    try:
        return files.copy_ref(file_ref, owner_id=actor.owner.pk, by_member=actor.member_id, may_open=may_open,
                              target_kind="new_task" if new else "task", target_id=None if new else task.pk,
                              target_personal=personal if new else None)
    except files.FileRefused as exc:
        if exc.code:
            raise files.FileBindError(exc.message, field="file_ref", code=exc.code, status=exc.status) from None
        raise TaskRefused(exc.message, field="file_ref") from None


def _attach(actor: Actor, task: Task, file_id: Any, *, new: bool = False, ref: bool = False,
            stamp: datetime | None = None) -> Any:
    """Claim the caller's own unattached registration and put it on the task (inside the caller's transaction).
    v1.8 (tasks C36): the file must have been registered for this task (`task`), or for a new task of this kind
    (`new_task`, `new` = the create call); a holder-less file must be ready in Drive. `files.FileBindError` goes up
    untouched (400 wrong_target / 409 upload_not_done). `ref` (v18 §3.8): `file_id` is a `file_ref` -> a copy row of
    that Drive file is made for this task first (same 20-file cap, no video). `stamp` (tasks C37): a PC's own clock
    for a personal task's `client_updated_at`."""
    from z_chat import files

    field = "file_ref" if ref else "file_id"
    if ref:
        file_id = _copy_ref(actor, task, file_id, new=new).pk
    try:
        f = files.claim(actor.owner.pk, actor.member_id, file_id)
    except files.FileRefused as exc:
        raise TaskRefused(exc.message, field=field) from None
    if new:
        files.bind(f, "new_task", personal=task.kind == K.PERSONAL)
    else:
        files.bind(f, "task", task.pk)
    if files.is_risky(f.name) or f.kind not in FILE_KINDS:
        raise TaskRefused(FILE_TYPE_REFUSED, field=field)
    locked = Task.objects.select_for_update().get(pk=task.pk)
    if not ref and not new and f.store == files.STORE_DRIVE and locked.kind == K.PERSONAL \
            and locked.visibility == V.PRIVATE:
        # DECISIONS L85(4) (as z_notes.media._still_drive_ok): registration chose Drive while the owner could read the
        # task; it went private before the attach, so a new Drive upload must not land on it. Registering again now
        # answers `files_need_pc`; a `file_ref` copy is the allowed way onto a private task (L69(a)).
        raise files.FileBindError(files.WRONG_TARGET, field="file_id", code="wrong_target", status=400)
    from z_chat.models import ChatFile

    now = timezone.now()
    if _usable_files(ChatFile.objects.filter(task=locked), now).count() >= FILES_PER_TASK:
        raise TaskRefused(f"A task holds at most {FILES_PER_TASK} files.", field=field)
    updated = ChatFile.objects.filter(pk=f.pk, attached_at__isnull=True).update(
        task=locked, task_added_by=actor.by, attached_at=now,
        expires_at=files.keep_until(f),  # v1.8: none for a file that is ready in Drive (tasks C36)
    )
    if updated != 1:  # a second attach of the same file (a race the row lock doesn't cover on SQLite)
        raise TaskRefused(files.NOT_FOUND, field=field)
    work_tasks._log(locked, actor.by, "file_added", f.name, at=now, member=actor.member)
    if locked.kind == K.PERSONAL:
        # X-18: an old agent sees the change at its next to-do sync; a PC's own clock when it sent one (C37).
        locked.client_updated_at = pc_clock(locked.client_updated_at, stamp, now)
    locked.save()  # rev + 1: `attachments` is in the Task JSON
    return f


def attach(actor: Actor, task_id: int, file_id: Any = None, *, file_ref: Any = None,
           client_updated_at: datetime | None = None) -> Task:
    """POST tasks/<id>/attachments/ {file_id} | {file_ref} -> the task (D7: `task.upsert` reason `file_added`).
    v1.8 `file_ref` (spec v18 §3.8): a copy of a ready Drive file the caller may already open. tasks C37: a PC's
    `client_updated_at` dates the change on the PC's own clock."""
    _files_allowed(actor)
    with transaction.atomic():
        task = _file_task(actor, task_id)
        stamp = lww_stamp(actor, client_updated_at)
        if file_ref is not None:
            _attach(actor, task, file_ref, ref=True, stamp=stamp)
        else:
            _attach(actor, task, file_id, stamp=stamp)
        task_events.upsert(task.pk, "file_added", actor)
    return _require(actor, task_id, legacy=False)


def detach(actor: Actor, task_id: int, file_id: Any, client_updated_at: datetime | None = None) -> Task:
    """
    DELETE tasks/<id>/attachments/<file_id>/: the owner any file on their tasks, a member the files they added (a
    member session too, R4). The file leaves the task and stops being shared (`files.stop`); `file_removed` is logged.
    A file that isn't on this task, or that the caller may not remove: 404 (nothing leaks).
    """
    import uuid

    from z_chat import files
    from z_chat.models import ChatFile

    try:
        pk = file_id if isinstance(file_id, uuid.UUID) else uuid.UUID(str(file_id))
    except (TypeError, ValueError):
        raise TaskNotFound() from None
    with transaction.atomic():
        task = _require(actor, task_id, legacy=False)
        f = ChatFile.objects.select_for_update().filter(pk=pk, task_id=task.pk).first()
        if f is None:
            raise TaskNotFound()
        if actor.is_owner:
            if task.kind == K.PERSONAL:
                raise TaskNotFound()
        elif actor.member is None or f.by_member_id != actor.member.pk:
            raise TaskForbidden("You can remove the files you added.")
        locked = Task.objects.select_for_update().get(pk=task.pk)
        ChatFile.objects.filter(pk=f.pk).update(task=None)
        f.task_id = None
        # Nobody downloads it any more (no task left on it: no second event). v1.8 `stopped_by`: "owner" when the
        # owner removed someone else's file, else "sender".
        files.stop(f, by=files.STOPPED_BY_OWNER if actor.is_owner and f.by_member_id is not None
                   else files.STOPPED_BY_SENDER)
        now = timezone.now()
        work_tasks._log(locked, actor.by, "file_removed", f.name, at=now, member=actor.member)
        if locked.kind == K.PERSONAL:
            locked.client_updated_at = pc_clock(locked.client_updated_at, lww_stamp(actor, client_updated_at), now)
        locked.save()
        task_events.upsert(task.pk, "file_removed", actor)
    return _require(actor, task_id, legacy=False)


def _stop_files(task: Task, deleted_at: datetime) -> None:
    """A deleted personal task's files stop being shared (no event: the task itself is removed). Stamped with the
    task's `deleted_at`, so an old agent's Undo (a newer legacy PUT) brings them back with the task
    (`todo_move.apply_save`, review finding 10)."""
    from z_chat.models import ChatFile

    ChatFile.objects.filter(task=task, stopped_at__isnull=True).update(stopped_at=deleted_at, thumb=None,
                                                                       state_at=deleted_at, stopped_by="sender")


# --- Day board (D6: contract 6.3, TD6, DECISIONS L37) ------------------------------------------------------------
#
# Lanes are per viewer and for one day (`TaskPlacement`, `viewer_member` null = the owner). A placement from another
# day is ignored: the board starts fresh each day from the due dates. Moving Today <-> Next only places the tile; the
# due date never changes (L37). Dragging to Done is the matching action, with its 5-minute undo; dragging out of Done
# is that undo (after it: a member 409 undo_locked, the owner reopens or restores).
#
# The owner's board holds assigned tasks only: the owner has no action on a personal task (contract 2), so a personal
# tile could never be dropped on Done (review finding 3). Board writes of one viewer are serialized
# (`_lock_board`), so two drops at once never get the same rank (review findings 5, 9).

LANES = ("today", "next", "done")
DAY_BOARD_MAX = 500  # open tiles in one answer (newest first); past it the oldest open tiles are left out (logged)
DAY_BOARD_DONE_MAX = 100  # Done tiles, counted apart, so a full board never pushes the Done lane out (finding 6)
BOARD_LOCK_OWNER, BOARD_LOCK_MEMBER = 0x7A42, 0x7A43  # pg_advisory_xact_lock(kind, viewer id) namespaces
RANK_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
RANK_MAX = 32  # TaskPlacement.rank


def rank_between(low: str | None, high: str | None) -> str:
    """
    A fractional index strictly between `low` and `high` (None = open end), from [0-9a-z] only, so the database's
    collation and Python sort it the same (9.4 T1). It never ends in "0", so a key is never the prefix of a smaller one.
    """
    low = low or ""
    out: list[str] = []
    i = 0
    while True:
        a = RANK_DIGITS.index(low[i]) if i < len(low) else 0
        b = RANK_DIGITS.index(high[i]) if high is not None and i < len(high) else len(RANK_DIGITS)
        if b - a > 1:
            out.append(RANK_DIGITS[(a + b) // 2])
            return "".join(out)
        out.append(RANK_DIGITS[a])
        if b > a:  # the prefix is below `high` already: only `low` bounds the rest
            high = None
        i += 1


def spread_ranks(n: int) -> list[str]:
    """n keys spread evenly (a lane whose keys grew too long gets fresh ones, order kept)."""
    width = 1
    while len(RANK_DIGITS) ** width < 2 * (n + 1):
        width += 1
    top = len(RANK_DIGITS) ** width
    out = []
    for k in range(n):
        value = (k + 1) * top // (n + 1)
        digits = ""
        for _ in range(width):
            value, d = divmod(value, len(RANK_DIGITS))
            digits = RANK_DIGITS[d] + digits
        out.append(digits.rstrip("0"))
    return out


def board_day(owner: User, now: datetime | None = None) -> date:
    """Today in the work zone (contract 6.3: "done today", placements are for one day)."""
    from .work_time import work_zone

    return timezone.localtime(now or timezone.now(), work_zone(owner)).date()


def _due_day(task: Task) -> date | None:
    due = task_due.due_of(task)
    return date.fromisoformat(due["date"]) if due else None


def _is_done_for(actor: Actor, task: Task) -> bool:
    """Done for this viewer (contract 6.1 rule 1)."""
    if actor.is_owner:
        return task.status in OWNER_DONE
    if task.status in MEMBER_DONE:
        return True
    return any(p.member_id == actor.member_id and p.done_at for p in work_tasks.people_of(task))


def _computed_lane(actor: Actor, task: Task, today: date, start: datetime) -> str:
    """The lane with no placement for today (contract 6.3)."""
    due = _due_day(task)
    if due is not None and due <= today:
        return "today"
    if actor.is_owner:
        return "today" if task.status in (S.REVIEW, S.HELP, S.CANTDO) else "next"
    me = next((p for p in work_tasks.people_of(task) if p.member_id == actor.member_id), None)
    if due is None and (task.status in (S.PROGRESS, S.HELP, S.CANTDO) or (me is not None and me.started_at)):
        return "today"
    if task.status == S.SENT and task.created_at >= start and (me is None or me.seen_at is None):
        return "today"  # new today, not seen yet
    return "next"


def _placements(actor: Actor, task_ids: list[int], today: date) -> dict[int, TaskPlacement]:
    qs = TaskPlacement.objects.filter(task_id__in=task_ids, day=today)
    qs = qs.filter(viewer_member__isnull=True) if actor.is_owner else qs.filter(viewer_member=actor.member)
    return {p.task_id: p for p in qs}


def board_of(actor: Actor, task: Task, today: date | None = None) -> dict[str, Any]:
    """The caller's `board` for one task: {lane, rank, placed}."""
    today = today or board_day(actor.owner)
    if _is_done_for(actor, task):
        return {"lane": "done", "rank": None, "placed": False}
    row = _placements(actor, [task.pk], today).get(task.pk)
    if row is not None:
        return {"lane": row.lane, "rank": row.rank, "placed": True}
    from .work_time import day_start, work_zone

    return {"lane": _computed_lane(actor, task, today, day_start(today, work_zone(actor.owner))), "rank": None,
            "placed": False}


def day_board(actor: Actor, *, scope: str = "all", member_id: int | None = None,
              group_id: int | None = None) -> dict[str, Any]:
    """
    GET tasks/?view=day (contract 6.3): open tasks + tasks done today for the viewer, each with `board`. Order: Today,
    Next, Done; inside Today and Next the tiles without a placement first, newest first (6.1), then placed tiles by
    `rank`; Done by the time it became done, newest first. The whole board in one answer (no cursor). Returns {"results", "boards": {task_id: board}, "server_time", "truncated"}.

    Caps (review finding 6): at most DAY_BOARD_MAX open tiles (the newest) and, apart from them, at most
    DAY_BOARD_DONE_MAX tiles done today (the latest), so the Done lane always shows. `truncated` (tasks C34) is True
    and a warning is logged when either cap left tiles out (finding be-int17 #4).
    The owner's board has assigned tasks only (finding 3).
    """
    from .work_time import day_start, work_zone

    if scope not in SCOPES:
        raise TaskRefused("Pick all, assigned or personal.", field="scope")
    now = timezone.now()
    today = board_day(actor.owner, now)
    start = day_start(today, work_zone(actor.owner))
    qs = visible(actor)
    if actor.is_owner:
        qs = qs.filter(kind=K.ASSIGNED)
    if scope != "all":
        qs = qs.filter(kind=scope)
    if member_id is not None:
        qs = qs.filter(work_tasks._for_member(member_id))
    if group_id is not None:
        qs = qs.filter(group_id=group_id)
    qs = _ordered(actor, qs, "all", "newest")
    open_ids = list(qs.filter(_done=0).values_list("pk", flat=True)[:DAY_BOARD_MAX + 1])
    truncated = len(open_ids) > DAY_BOARD_MAX
    if truncated:
        open_ids = open_ids[:DAY_BOARD_MAX]
        logger.warning("day board of %s %s holds more than %s open tasks: the oldest are left out",
                       "owner" if actor.is_owner else "member", actor.member_id or actor.owner.pk, DAY_BOARD_MAX)
    done_ids = list(qs.filter(_done=1, _sort__gte=start).values_list("pk", flat=True)[:DAY_BOARD_DONE_MAX + 1])
    if len(done_ids) > DAY_BOARD_DONE_MAX:
        done_ids = done_ids[:DAY_BOARD_DONE_MAX]
        truncated = True
        logger.warning("day board of %s %s holds more than %s tasks done today: the earliest are left out",
                       "owner" if actor.is_owner else "member", actor.member_id or actor.owner.pk, DAY_BOARD_DONE_MAX)
    ids = open_ids + done_ids
    found = {t.pk: t for t in work_tasks.with_details(Task.objects.filter(pk__in=ids))}
    tasks = [found[i] for i in ids if i in found]  # newest first inside open, latest done first inside done
    placed = _placements(actor, ids, today)
    boards: dict[int, dict[str, Any]] = {}
    lanes: dict[str, list[Task]] = {"today": [], "next": [], "done": []}
    for task in tasks:
        if _is_done_for(actor, task):
            board = {"lane": "done", "rank": None, "placed": False}
        elif task.pk in placed:
            row = placed[task.pk]
            board = {"lane": row.lane, "rank": row.rank, "placed": True}
        else:
            board = {"lane": _computed_lane(actor, task, today, start), "rank": None, "placed": False}
        boards[task.pk] = board
        lanes[board["lane"]].append(task)
    out: list[Task] = []
    for lane in ("today", "next"):
        loose = [t for t in lanes[lane] if not boards[t.pk]["placed"]]
        ranked = sorted((t for t in lanes[lane] if boards[t.pk]["placed"]), key=lambda t: (boards[t.pk]["rank"], t.pk))
        out += loose + ranked  # Python's string order (never the database collation, 9.4 T1)
    out += lanes["done"]
    return {"results": out, "boards": boards, "server_time": now - SYNC_OVERLAP, "truncated": truncated}


def _lock_board(actor: Actor) -> None:
    """
    Serialize the board writes of one viewer, inside the caller's transaction (review findings 5, 9). Without it two
    drops at once (a double drag, a phone and a PC) read the same lane, compute the same rank and both write it, or
    both insert the same placement (IntegrityError -> 500). PostgreSQL: a transaction-scoped advisory lock on (owner |
    member, viewer id), so nothing else waits on it. SQLite (tests, local) already lets one writer in at a time;
    `_save_placement` still copes with an insert race there.
    """
    from django.db import connection

    if connection.vendor != "postgresql":
        return
    kind, viewer = (BOARD_LOCK_OWNER, actor.owner.pk) if actor.is_owner else (BOARD_LOCK_MEMBER, actor.member_id)
    with connection.cursor() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(CAST(%s AS integer), CAST(%s AS integer))", [kind, viewer])


def _lane_rows(actor: Actor, task: Task, lane: str, today: date) -> list[TaskPlacement]:
    """This viewer's other placed tiles of `lane` for today, in board order (rank, then id: Python's string order)."""
    rows = TaskPlacement.objects.select_for_update().filter(day=today, lane=lane).exclude(task_id=task.pk)
    rows = rows.filter(viewer_member__isnull=True) if actor.is_owner else rows.filter(viewer_member=actor.member)
    return sorted(rows, key=lambda r: (r.rank, r.task_id))


def _rank_after(ordered: list[TaskPlacement], index: int | None) -> str | None:
    """A key right after `ordered[index]` (first when None), or None when the neighbours hold the same key (a tie left
    by an older race: no key fits between them, finding 9) or the key grew too long."""
    low = ordered[index].rank if index is not None else None
    nxt = ordered[index + 1] if index is not None and index + 1 < len(ordered) else (
        ordered[0] if index is None and ordered else None)
    high = nxt.rank if nxt is not None else None
    if low is not None and high is not None and low >= high:
        return None
    rank = rank_between(low, high)
    return rank if len(rank) <= RANK_MAX - 2 else None


def _respread(actor: Actor, lane: str, ordered: list[TaskPlacement]) -> None:
    """Fresh, evenly spread keys for the lane (order kept). Each re-ranked tile moves its `updated_at` and sends
    `task.placed` to the viewer's own sessions, so they don't keep the old keys (review finding 11)."""
    now = timezone.now()
    viewer = None if actor.is_owner else actor.member
    for row, key in zip(ordered, spread_ranks(len(ordered))):
        TaskPlacement.objects.filter(pk=row.pk).update(rank=key, updated_at=now)
        row.rank, row.updated_at = key, now
    tasks = Task.objects.in_bulk([row.task_id for row in ordered])
    for row in ordered:
        if row.task_id in tasks:
            task_events.placed(tasks[row.task_id], viewer, {"lane": lane, "rank": row.rank, "placed": True}, now)


def _new_rank(actor: Actor, task: Task, lane: str, after_id: int | None, today: date) -> str:
    """The rank that puts `task` right after `after_id` among this viewer's placed tiles of `lane` (first when
    `after_id` is None or a tile without a placement). Keys grown too long, or two neighbours with the same key, make
    the lane spread again first (order kept). The caller holds `_lock_board`."""
    ordered = _lane_rows(actor, task, lane, today)
    index = next((i for i, r in enumerate(ordered) if r.task_id == after_id), None) if after_id is not None else None
    rank = _rank_after(ordered, index)
    if rank is not None:
        return rank
    _respread(actor, lane, ordered)
    rank = _rank_after(ordered, index)
    if rank is None:  # fresh keys are distinct and at most a few characters: never reached
        raise RuntimeError("day board: no rank after a respread")
    return rank


def _save_placement(task: Task, viewer: Member | None, values: dict[str, Any]) -> TaskPlacement:
    """Insert or update this viewer's placement. An insert that lost a race (the same task and viewer inserted at
    once, a database without `_lock_board`) updates the row the other request made, never a 500 (finding 5)."""
    try:
        with transaction.atomic():
            row, _ = TaskPlacement.objects.update_or_create(task=task, viewer_member=viewer, defaults=values)
            return row
    except IntegrityError:
        row = TaskPlacement.objects.select_for_update().get(task=task, viewer_member=viewer)
        for name, value in values.items():
            setattr(row, name, value)
        row.save()
        return row


def place(actor: Actor, task_id: int, lane: Any, after_id: Any = None,
          client_updated_at: datetime | None = None) -> dict[str, Any]:
    """
    PUT tasks/<id>/place/ {lane, after_id} (contract 6.3, 7). Today / Next: this viewer's placement for today only,
    never the due date (L37); `task.placed` to the viewer's own subject. Done: the matching action with undo (member
    `done`, owner `approve`, personal `done`). Out of Done: `undo` inside the window; after it, or when the tile was
    closed by someone else, a member gets 409 undo_locked (UndoRefused), the owner reopens (restores a cancelled
    one). The owner's board has no personal tasks: placing one is 403 (finding 3). Answer {task_id, board,
    updated_at} (+ `task` when an action ran). `client_updated_at` (tasks C38, L79): a PC's clock for the done / undo
    a drag runs on its member's personal task, as on `/action/` (`pc_clock`: dates it, never refuses it); a Today /
    Next move changes no task, so it dates nothing.
    """
    if lane not in LANES:
        raise TaskRefused("Pick today, next or done.", field="lane")
    if after_id is not None and (not isinstance(after_id, int) or isinstance(after_id, bool)):
        raise TaskRefused("Pick the task to put it after.", field="after_id")
    task = _require(actor, task_id, legacy=False)
    if not actor.is_owner and actor.member is None:
        raise TaskNotFound()
    if actor.is_owner and task.kind == K.PERSONAL:
        raise TaskForbidden(f"Only {work_tasks.first_name(task.member.name)} works on their own task.")
    acted = False
    with transaction.atomic():
        _lock_board(actor)
        if lane == "done":
            if not _is_done_for(actor, task):
                act(actor, task.pk, "approve" if actor.is_owner else "done", client_updated_at=client_updated_at)
                acted = True
            task = _require(actor, task_id, legacy=False)
            return {"task_id": task.pk, "board": board_of(actor, task), "updated_at": None, "task": task}
        if _is_done_for(actor, task):
            _drag_back(actor, task, client_updated_at)
            acted = True
            task = _require(actor, task_id, legacy=False)
            if _is_done_for(actor, task):
                return {"task_id": task.pk, "board": board_of(actor, task), "updated_at": None, "task": task}
        if after_id is not None and (after_id == task.pk or not visible(actor).filter(pk=after_id).exists()):
            raise TaskRefused("That task isn't on your board.", field="after_id")
        today = board_day(actor.owner)
        rank = _new_rank(actor, task, lane, after_id, today)
        viewer = None if actor.is_owner else actor.member
        row = _save_placement(task, viewer, {"lane": lane, "rank": rank, "day": today})
        board = {"lane": row.lane, "rank": row.rank, "placed": True}
        task_events.placed(task, viewer, board, row.updated_at)
    answer: dict[str, Any] = {"task_id": task.pk, "board": board, "updated_at": row.updated_at}
    if acted:
        answer["task"] = task
    return answer


def _locked_tile(task: Task) -> task_undo.UndoRefused:
    """409 undo_locked for a member's drag out of Done that has no undo of theirs to run (the same words as
    `task_undo.undo` after the 5 minutes)."""
    if task.kind == K.PERSONAL:
        return task_undo.UndoRefused("undo_locked", "This task is done and locked.")
    return task_undo.UndoRefused(
        "undo_locked", f"This task is locked. Ask {work_tasks.owner_first_name(task.owner)} to reopen it.")


def _drag_back(actor: Actor, task: Task, client_updated_at: datetime | None = None) -> None:
    """
    Out of Done (contract 6.3). A member: their own undo inside its window; any other refusal goes to the caller
    (undo_locked, undo_conflict...). A tile someone else closed (the owner approved or cancelled, a teammate settled
    an any/all task) leaves the member nothing to undo: that is 409 undo_locked too, the code 6.3 names for "no way
    back but asking the owner" (review finding 2). The owner: their undo inside the window, else reopen, or restore
    for a cancelled task (reopen refuses a cancelled one, finding 12).
    """
    if not actor.is_owner:
        try:
            act(actor, task.pk, "undo", client_updated_at=client_updated_at)
        except task_undo.UndoRefused as exc:
            if exc.code != "nothing_to_undo":
                raise
            raise _locked_tile(task) from None
        if _is_done_for(actor, _require(actor, task.pk, legacy=False)):
            raise _locked_tile(task)  # their undo was used already (a repeat): still done, nothing to run
        return
    try:
        act(actor, task.pk, "undo")
    except task_undo.UndoRefused:
        pass
    fresh = _require(actor, task.pk, legacy=False)
    if _is_done_for(actor, fresh):
        act(actor, task.pk, "restore" if fresh.status == S.CANCELLED else "reopen")


# --- Task JSON helpers (v2 fields; the serializer of D3 reads these) -------------------------------------------


def due_json(task: Task) -> dict[str, str | None] | None:
    return task_due.due_of(task)


def source_json(task: Task) -> dict[str, Any] | None:
    if not task.source_kind:
        return None
    out = {"kind": task.source_kind, "id": task.source_id, "url": task.source_url}
    if task.source_kind == "share":
        out["app"] = task.source_app or ""  # v2.0 V8 (additive, share only)
    return out



def due_at_for(owner: User, due: Any) -> datetime | None:
    """`due` ({date, time} | None, as the v1.7 serializers parse it) -> the `due_at` an owner `move_due` writes."""
    day, at = _clean_due(due)
    probe = Task(owner=owner)
    task_due.set_pair(probe, day, at)
    return probe.due_at
