"""
v2.0 APP-09 / WA-01 (specs/v20.md V9, §4 step 4): where a share from another app (WhatsApp, Gallery, Files) can go.

Two routes, one shape (a single `/api/share/targets/` would open a new prefix to `Member` tokens, core §4.2):
- `GET /api/member/share/targets/` (M: a member session, `member_session` 120/min, consent gate);
- `GET /api/devices/share/targets/` (O: the owner's `Token` only, never a cookie, a PC, a member or staff).

Query: `q` (optional; 2+ characters, matched in titles, case-insensitive; shorter is ignored), `kinds` (comma list of
`chat`, `task`, `note`; default all; anything else -> 400 `{"kinds": [...]}`), `limit` (1..50, default 20).

Rows (newest `last_at` first, then key):
| Actor | Chats | Tasks | Notes |
| member | groups and direct chats with an active row the member can post in (`z_chat` C1 rules: not left, not an
  announce group, a direct chat that can go on), plus their admin chat with the owner (`key: "admin"`) | open tasks
  they are on, plus their own open personal tasks | notes they may edit (BE-08 `may_edit`) |
| owner | groups (never direct chats), plus one admin chat per active member (`key: "a<member id>"`) | open
  **assigned** tasks (never personal ones, of any visibility) | their own notes and notes they may edit |

- A Secret card note shows its title and who it is shared with only: no value is ever read here.
- A plan without `team_chat`: no chat or task rows (V9), `can.new_task: false`.
- `can.files`: the member's `me.files_send`; the owner's `"drive"` once the company connected Drive, else `"none"`
  (the same rule, `z_apps.services.files_send`).
Every list is read with the same visibility functions REST uses for that caller, so nothing appears here that the
caller's own lists don't show.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from django.db.models import Count, Max, Q

KINDS = ("chat", "task", "note")
LIMIT_DEFAULT = 20
LIMIT_MAX = 50
Q_MIN = 2
Q_MAX = 100
NOTE_SCAN = 300  # notes looked at before `may_edit` (newest first); a company has far fewer editable notes


class BadQuery(Exception):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field, self.message = field, message

    def body(self) -> dict[str, list[str]]:
        return {self.field: [self.message]}


@dataclass(frozen=True)
class Query:
    q: str
    kinds: tuple[str, ...]
    limit: int


def parse(params: Any) -> Query:
    q = (params.get("q") or "").strip()[:Q_MAX]
    if len(q) < Q_MIN:
        q = ""
    raw_kinds = (params.get("kinds") or "").strip()
    if raw_kinds:
        kinds = tuple(dict.fromkeys(k.strip() for k in raw_kinds.split(",") if k.strip()))
        if not kinds or any(k not in KINDS for k in kinds):
            raise BadQuery("kinds", "Use chat, task or note, separated by commas.")
    else:
        kinds = KINDS
    raw_limit = params.get("limit")
    limit = LIMIT_DEFAULT
    if raw_limit not in (None, ""):
        try:
            limit = int(raw_limit)
        except (TypeError, ValueError):
            limit = 0
        if not 1 <= limit <= LIMIT_MAX:
            raise BadQuery("limit", f"Use a number from 1 to {LIMIT_MAX}.")
    return Query(q, kinds, limit)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


def _picture_url(member: Any, request: Any) -> str | None:
    from z_devices.models import Member
    from z_devices.pictures import picture_url

    if member is not None and member.picture_kind == Member.PictureKind.PHOTO and member.picture_file:
        return picture_url(member, request)
    return None


def _people(n: int) -> str:
    return "1 person" if n == 1 else f"{n} people"


def _matches(title: str, q: str) -> bool:
    return not q or q.casefold() in (title or "").casefold()


# --- chats ---------------------------------------------------------------------------------------------------------


def _group_mates(pairs: list[tuple[Any, Any]], member: Any) -> set[int]:
    """Who shares a live group with `member` (`z_chat.shares_group`), from the conversations already loaded: groups the
    member is still in, people still in them. No query (the people are prefetched by `conversations_for_member`)."""
    from z_chat.models import Conversation

    mates: set[int] = set()
    for conv, row in pairs:
        if conv.kind == Conversation.Kind.GROUP and row.left_at is None:
            mates.update(p.member_id for p in conv.people.all() if p.left_at is None and p.member_id != member.pk)
    return mates


def _can_post(conv: Any, row: Any, member: Any, allow_dm: bool, mates: set[int]) -> bool:
    """`z_chat.services.can_post` with the company's direct-chat switch and the member's group mates read once for
    the whole list (wave 17 findings 6/16: it read both per direct chat, about 2 queries each). Groups go to
    `can_post` itself (no query for a group); `test_share` pins that both agree for every chat."""
    from z_chat.models import Conversation
    from z_chat.services import _other, can_post

    if conv.kind == Conversation.Kind.GROUP or row is None or row.left_at is not None or not member.is_active:
        return can_post(conv, row, member)
    other = _other(conv, member)
    return bool(other is not None and other.left_at is None and other.member.is_active and allow_dm
                and other.member_id in mates)


def _member_chats(member: Any, query: Query, request: Any) -> list[dict[str, Any]]:
    from z_chat.models import Conversation
    from z_chat.services import _other, conversations_for_member, settings_for
    from z_devices.models import Message

    from .services import owner_first_name

    out: list[dict[str, Any]] = []
    pairs = conversations_for_member(member)
    allow_dm = settings_for(member.owner).allow_member_dm
    mates = _group_mates(pairs, member)
    for conv, row in pairs:
        if row.left_at is not None or not _can_post(conv, row, member, allow_dm, mates):
            continue
        if conv.kind == Conversation.Kind.GROUP:
            people = sum(1 for p in conv.people.all() if p.left_at is None)
            entry = {"kind": "chat", "key": f"g{conv.pk}", "id": conv.pk, "chat_kind": "group", "title": conv.name,
                     "subtitle": _people(people), "picture_url": None}
        else:
            other = _other(conv, member)
            entry = {"kind": "chat", "key": f"d{conv.pk}", "id": conv.pk, "chat_kind": "direct",
                     "title": other.member.name if other else "", "subtitle": "Direct chat",
                     "picture_url": _picture_url(other.member if other else None, request)}
        if _matches(entry["title"], query.q):
            entry["last_at"] = _iso(conv.last_message_at or conv.created_at)
            out.append(entry)
    owner = member.owner
    title = owner_first_name(owner) or "Admin"
    if _matches(title, query.q):
        last = Message.objects.filter(owner=owner, member=member).aggregate(at=Max("created_at"))["at"]
        out.append({"kind": "chat", "key": "admin", "id": None, "chat_kind": "admin", "title": title,
                    "subtitle": "Your manager", "picture_url": None, "last_at": _iso(last)})
    return out


def _owner_chats(owner: Any, query: Query, request: Any) -> list[dict[str, Any]]:
    from z_chat.services import groups_for_owner
    from z_devices.models import Member, Message

    out: list[dict[str, Any]] = []
    for conv in groups_for_owner(owner):
        if not _matches(conv.name, query.q):
            continue
        people = sum(1 for p in conv.people.all() if p.left_at is None)
        out.append({"kind": "chat", "key": f"g{conv.pk}", "id": conv.pk, "chat_kind": "group", "title": conv.name,
                    "subtitle": _people(people), "picture_url": None,
                    "last_at": _iso(conv.last_message_at or conv.created_at)})
    members = Member.objects.filter(owner=owner, is_active=True).order_by("name", "pk")
    if query.q:
        members = members.filter(name__icontains=query.q)
    members = list(members)
    lasts = dict(Message.objects.filter(owner=owner, member_id__in=[m.pk for m in members])
                 .values("member_id").annotate(at=Max("created_at")).values_list("member_id", "at"))
    for m in members:
        out.append({"kind": "chat", "key": f"a{m.pk}", "id": m.pk, "chat_kind": "admin", "title": m.name,
                    "subtitle": "Admin chat", "picture_url": _picture_url(m, request),
                    "last_at": _iso(lasts.get(m.pk))})
    return out


# --- tasks ---------------------------------------------------------------------------------------------------------


def _due_text(task: Any, today: date) -> str:
    from datetime import timedelta

    if task.due_date is None:
        return ""
    if task.due_date == today:
        day = "today"
    elif task.due_date == today + timedelta(days=1):
        day = "tomorrow"
    else:
        day = f"{task.due_date.day} {task.due_date:%b}"
    return f"Due {day}" + (f" {task.due_time:%H:%M}" if task.due_time else "")


def _tasks(owner: Any, member: Any, query: Query) -> list[dict[str, Any]]:
    from z_devices import task_service as ts
    from z_devices.models import Task, TaskPerson

    if member is None:
        qs = ts.owner_visible(owner).filter(kind=Task.Kind.ASSIGNED).exclude(status__in=ts.OWNER_DONE)
    else:
        mine_done = TaskPerson.objects.filter(member_id=member.pk, done_at__isnull=False).values("task_id")
        qs = ts.member_visible(member).exclude(status__in=ts.MEMBER_DONE).exclude(pk__in=mine_done)
    qs = qs.filter(deleted_at__isnull=True)
    if query.q:
        qs = qs.filter(title__icontains=query.q)
    today = ts.board_day(owner)
    return [{"kind": "task", "key": f"t{t.pk}", "id": t.pk, "title": t.title, "subtitle": _due_text(t, today),
             "status": t.status, "last_at": _iso(t.updated_at)}
            for t in qs.order_by("-updated_at", "-id")[:query.limit]]


# --- notes ---------------------------------------------------------------------------------------------------------


def _share_text(note: Any) -> str:
    from z_notes.models import Note

    if note.share_mode == Note.Share.TEAM:
        return "Shared with the team"
    if note.share_mode == Note.Share.PEOPLE:
        return f"Shared with {_people(note.n_shares)}"
    return "Only you"


def _notes(viewer: Any, query: Query) -> list[dict[str, Any]]:
    from z_notes import access

    # People still on the team only, as `access.audience` counts them (wave 17 finding 15).
    qs = access.visible(viewer).select_related("created_by_member").annotate(
        n_shares=Count("shares", filter=Q(shares__member__is_active=True)))
    if query.q:
        qs = qs.filter(title__icontains=query.q)
    out: list[dict[str, Any]] = []
    for note in qs.order_by("-updated_at", "-id")[:NOTE_SCAN]:
        if not access.may_edit(viewer, note):
            continue
        # Title and sharing only: a Secret card's value (or any note body) is never read here.
        out.append({"kind": "note", "key": f"n{note.pk}", "id": note.pk, "title": note.title or "Untitled note",
                    "subtitle": _share_text(note), "last_at": _iso(note.updated_at)})
        if len(out) >= query.limit:
            break
    return out


# --- the answer ----------------------------------------------------------------------------------------------------


def _order(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    rows.sort(key=lambda r: r["key"])
    rows.sort(key=lambda r: r["last_at"] or "", reverse=True)  # newest first; no time last (ISO strings sort)
    return rows[:limit]


def for_member(session: Any, query: Query, request: Any = None) -> dict[str, Any]:
    from z_auth import entitlements as plan
    from z_notes.viewer import Viewer

    from .services import files_send

    member, owner = session.member, session.owner
    team = plan.entitlements_for(owner).has(plan.TEAM_CHAT)
    rows: list[dict[str, Any]] = []
    if team and "chat" in query.kinds:
        rows += _member_chats(member, query, request)
    if team and "task" in query.kinds:
        rows += _tasks(owner, member, query)
    if "note" in query.kinds:
        rows += _notes(Viewer("member", owner, member, "member"), query)
    return {"results": _order(rows, query.limit),
            "can": {"new_task": team, "new_note": True, "files": files_send(owner)}}


def for_owner(owner: Any, query: Query, request: Any = None) -> dict[str, Any]:
    from z_auth import entitlements as plan
    from z_notes.viewer import Viewer

    from .services import files_send

    team = plan.entitlements_for(owner).has(plan.TEAM_CHAT)
    rows: list[dict[str, Any]] = []
    if team and "chat" in query.kinds:
        rows += _owner_chats(owner, query, request)
    if team and "task" in query.kinds:
        rows += _tasks(owner, None, query)
    if "note" in query.kinds:
        rows += _notes(Viewer("owner", owner), query)
    return {"results": _order(rows, query.limit),
            "can": {"new_task": team, "new_note": True, "files": files_send(owner)}}
