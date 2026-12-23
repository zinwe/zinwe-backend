"""
BE-06 (v1.8): one Home summary call each (specs/v18.md §3.11, member-api H1, core C47 A10).

- `member_today(session)`: `GET /api/member/today/` for a signed-in member (the Zinwe app's Home and the member web).
  Only the member's own data: their day, their PC, their open tasks, their unread chats.
- `owner_today(owner)`: `GET /api/owner/today/` for the owner's `Token` (the Business app's Home, BIZ-03): the team's
  day, the asks waiting for the owner, today's alerts and a few counts. Never a direct chat, a private personal task or
  a file name.

Rules for both (§3.11):
- `live_head` is read FIRST, before any other read, and is the value the live ticket answers as `head` (core §3.3):
  a client loads the summary and then connects with `cursor = live_head`, so nothing written between the two is lost.
  It is `null` when the live ticket would answer `enabled: false` for this company (server off, company off, the 60 s
  switch-on wait, a plan without team chat).
- A fixed number of queries whatever the size of the company (tested with `assertNumQueries` for 50 members, 200 tasks
  and 30 chats): every list is read with one query for all rows, never one per member, task or chat.
- A module the plan lacks: work hours (`work_time`) off makes H1 `day` and H2's work fields `null`; no alert module
  makes H2 `alerts` / `alerts_today` `null`; team chat off gives H1 zero task counts with `top: []` (member-api
  §2.5) and only the admin chat in `chats`, and H2 `tasks_to_check` / `tasks_late` `null` (groups not counted).

Choices made here where the spec leaves room (written into the lane report):
- A PC that has not been heard from since before today counts as a day not started (0 seconds), so yesterday's
  "working" never shows as today's (the agent reports a fresh day on its first heartbeat).
- A chat's `last` (H1) is its newest unread line, the one the Home row is about.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from datetime import timezone as dt_timezone
from types import SimpleNamespace
from typing import Any, Iterable

from django.db.models import Count, DateTimeField, Exists, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from z_auth import entitlements as plan
from z_auth.entitlements import Entitlements, entitlements_for
from z_auth.models import User
from z_devices.models import (Device, DeviceEvent, Holiday, Leave, Member, Message, Task, TaskChatRead, WorkLog,
                               WorkSchedule)

TOP_TASKS = 3
TOP_CHATS = 2
TEXT_MAX = 120
NEEDS_YOU_MAX = 20
TOP_ALERTS = 3
TEAM_MAX = 200
VOICE_NOTE = "Voice note"

# The modules whose PC events are owner alerts (z_auth.entitlements `_EXACT` / `_PREFIXES`): with none of them on the
# plan there are no alerts to show, so `alerts` is null.
ALERT_MODULES = frozenset({plan.USB_ALERTS, plan.USB_CONTROL, plan.DATA_TRANSFER, plan.REMOTE_ACCESS,
                           plan.SOFTWARE_INSTALLS, plan.WEB})

W = Device.WorkState

# Stand-ins for "no limit" when a chat row's `left_at` / `last_read_at` is empty (read inside one SQL statement).
_EPOCH = Value(datetime(1970, 1, 1, tzinfo=dt_timezone.utc), output_field=DateTimeField())
_NEVER = Value(datetime(9999, 12, 31, tzinfo=dt_timezone.utc), output_field=DateTimeField())


def _count_of(qs: Any, group: str = "owner", field: str = "pk", distinct: bool = False) -> Coalesce:
    """A COUNT over `qs` as a scalar subquery (0 when nothing matches), so several counts share one statement.
    `group` is a column every row of `qs` has the same value in (the company's owner)."""
    return Coalesce(Subquery(qs.order_by().values(group).annotate(c=Count(field, distinct=distinct)).values("c")[:1]),
                    0)


# --- small helpers -------------------------------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


def _first(name: str) -> str:
    return (name or "").split(" ")[0] or name or ""


def _short(text: str, limit: int = TEXT_MAX) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _clock(owner: User) -> tuple[datetime, Any, date, datetime]:
    """(now, work zone, today in that zone, local midnight that started today)."""
    from z_devices.work_time import day_start, work_zone

    now = timezone.now()
    tz = work_zone(owner)
    today = timezone.localdate(now, tz)
    return now, tz, today, day_start(today, tz)


def live_head(owner: User, ent: Entitlements) -> str | None:
    """core §3.3 `head` when the live ticket would let this company in, else None. Read before anything else."""
    from z_live import switch
    from z_live.views import head_id

    return head_id() if switch.state_for(owner, ent=ent).enabled else None


def _pick_pc(devices: Iterable[Device]) -> Device | None:
    """The PC that owns the member's day (`z_devices.services.current_device_for`'s rule: a PC the day moved away from
    comes last, then the most recently seen), among PCs that are still enrolled (member-api §4.1: "not revoked")."""
    live = [d for d in devices if not d.is_revoked]
    if not live:
        return None
    return max(live, key=lambda d: (d.work_moved_to_id is None, d.last_seen_at or d.enrolled_at, d.id))


def _pc_work(device: Device | None, start: datetime, now: datetime) -> tuple[str, datetime | None, int, int]:
    """(work state, since, worked seconds, break seconds) for today: the dashboard's numbers (`live_work_seconds`), and
    a PC last heard from before today has not started today."""
    if device is None or device.work_updated_at is None or device.work_updated_at < start:
        return str(W.NOT_STARTED), None, 0, 0
    worked, on_break = device.live_work_seconds(now)
    state = str(device.work_state) if device.work_state in W.values else str(W.NOT_STARTED)
    return state, (device.work_since if state != W.NOT_STARTED else None), worked, on_break


def _file_text(f: Any, fallback: str) -> str:
    """A file line shows the file's name; a voice note (CHAT-04: audio with a length) shows "Voice note"."""
    if f is None:
        return fallback
    from z_chat.models import ChatFile

    if f.kind == ChatFile.Kind.AUDIO and f.duration_s is not None:
        return VOICE_NOTE
    return f.name or fallback


def _line_kind(f: Any, task: bool = False, system: bool = False) -> str:
    """v2.0 V1 `last.kind`: `text`, `file`, `voice`, `task` or `system` (no Secret card lines exist on chat routes in
    this release; a Secret card lives in notes, core C29)."""
    from z_chat.models import ChatFile

    if system:
        return "system"
    if task:
        return "task"
    if f is not None:
        return "voice" if f.kind == ChatFile.Kind.AUDIO and f.duration_s is not None else "file"
    return "text"


def _admin_text(msg: Message) -> str:
    """An admin chat line in one line: "Task: <title>" for a task card, else the first line said (or its title)."""
    if msg.kind == Message.Kind.TASK:
        return f"Task: {msg.title}"
    return next((line.strip() for line in (msg.body or "").splitlines() if line.strip()), msg.title or "")


def _related(obj: Any, name: str) -> Any:
    """A reverse one-to-one loaded by select_related, or None (never a query, never DoesNotExist)."""
    try:
        return getattr(obj, name)
    except Exception:  # noqa: BLE001 -- RelatedObjectDoesNotExist
        return None


def _member_json(member: Member | None, request: Any) -> dict[str, Any] | None:
    from z_devices.pictures import picture_payload

    if member is None:
        return None
    return {"id": member.pk, "name": member.name, "first_name": _first(member.name),
            "picture": picture_payload(member, request)}


# --- H1 · GET /api/member/today/ -------------------------------------------------------------------------------------


def member_today(session: Any, request: Any = None) -> dict[str, Any]:
    from z_chat.services import owner_name
    from z_devices.pictures import picture_payload

    from . import services

    member: Member = session.member
    owner: User = session.owner
    ent = entitlements_for(owner)
    head = live_head(owner, ent)  # before every other read (§3.11)
    if member.owner_id == owner.pk:
        member.owner = owner  # the session read both: never a second read of the owner
    now, tz, today, start = _clock(owner)
    device = _pick_pc(Device.objects.filter(owner=owner, member=member, is_revoked=False))
    one = _member_scalars(owner, member, ent, today, start, now)
    return {
        "date": today.isoformat(),
        "server_time": _iso(now),
        "live_head": head,
        "me": {"member_id": member.pk, "name": member.name, "first_name": _first(member.name),
               "picture": picture_payload(member, request)},
        "company": {"name": _company_name(owner, one["company_name"]), "owner_name": owner_name(owner),
                    "owner_first_name": services.owner_first_name(owner)},
        "day": _member_day(owner, member, device, ent, now, today, start, one),
        "pc": None if device is None else {"name": device.hostname, "online": device.is_online,
                                           "last_seen_at": _iso(device.last_seen_at)},
        "tasks": _member_tasks(member, ent, now, today),
        "chats": _member_chats(member, owner, ent, now),
        "files_send": services.files_send(owner, one["drive_state"]),
        "work": _member_work(device, ent, now, start),
    }


def _member_work(device: Device | None, ent: Entitlements, now: datetime, start: datetime) -> dict[str, Any] | None:
    """v2.0 V1 `work` (specs/v20.md §2 V1): the Work tab's headline from the same numbers as W1 (`live_work_seconds`
    on the PC that owns today, never a revoked one); null without the work hours module. No query of its own."""
    if not ent.has(plan.WORK_TIME):
        return None
    if device is None:
        return {"pc_linked": False, "pc_online": None, "state": None, "since": None, "worked_seconds": None,
                "break_seconds": None}
    state, since, worked, on_break = _pc_work(device, start, now)
    return {"pc_linked": True, "pc_online": device.is_online, "state": state, "since": _iso(since),
            "worked_seconds": worked, "break_seconds": on_break}


def _company_name(owner: User, name: str | None) -> str:
    """`z_apps.services.company_name` with the company's name already read."""
    return ((name or owner.company or "").strip() or (owner.full_name or "").strip() or "Your company")


def _member_scalars(owner: User, member: Member, ent: Entitlements, today: date, start: datetime,
                    now: datetime) -> dict[str, Any]:
    """The one-value reads of H1 in a single query: the company's name and, with the work hours module, today's
    holiday, the member's approved leave, their first start today and their breaks today (WorkLog rows)."""
    from z_auth.models import Company
    from z_drive.models import DriveConnection

    ann: dict[str, Any] = {
        "company_name": Subquery(Company.objects.filter(owner_id=owner.pk).values("name")[:1]),
        # v1.8 `files_send` (z_apps.services.files_send): the Drive connection's state, inside this one statement.
        "drive_state": Subquery(DriveConnection.objects.filter(owner_id=owner.pk).values("state")[:1]),
    }
    if ent.has(plan.WORK_TIME):
        logs = WorkLog.objects.filter(member=OuterRef("pk"), at__gte=start, at__lte=now)
        ann.update(
            holiday=Subquery(Holiday.objects.filter(owner_id=owner.pk, date=today).order_by("id").values("name")[:1]),
            leave_half=Subquery(Leave.objects.filter(member=OuterRef("pk"), date=today, status=Leave.Status.APPROVED)
                                .order_by("-id").values("half")[:1]),
            started_at=Subquery(logs.filter(state=WorkLog.State.WORKING).order_by("at", "id").values("at")[:1]),
            breaks=Subquery(logs.filter(state=WorkLog.State.ON_BREAK).order_by().values("member")
                            .annotate(c=Count("id")).values("c")),
        )
    return Member.objects.filter(pk=member.pk).annotate(**ann).values(*ann).get()


def _member_day(owner: User, member: Member, device: Device | None, ent: Entitlements, now: datetime, today: date,
                start: datetime, one: dict[str, Any]) -> dict[str, Any] | None:
    """member-api §4.1 `day` + `started_at` (the first start today); null without the work hours module."""
    from z_devices import work_rules

    if not ent.has(plan.WORK_TIME):
        return None
    state, since, worked, on_break = _pc_work(device, start, now)
    # The work-hours rules (company <- department <- PC), read with one query; no row = the defaults.
    rows = {(r.scope_kind, r.scope_key): r for r in WorkSchedule.objects.filter(owner=owner)}
    if device is not None:
        device.member = member  # the department comes from the member (no second read)
        rules = work_rules.effective_for_device(device, rows)
    else:
        chain = [(WorkSchedule.Scope.COMPANY, "")] + (
            [(WorkSchedule.Scope.DEPARTMENT, member.role)] if member.role else [])
        rules = work_rules._merge([rows.get(s) for s in chain])
    holiday = one["holiday"]
    leave = one["leave_half"]
    leave_today = None if leave is None else ("half" if leave else "full")
    return {
        "state": state, "since": _iso(since), "started_at": _iso(one["started_at"]),
        "worked_seconds": worked, "break_seconds": on_break,
        "breaks": one["breaks"] or 0,
        # Same rule as the PC's heartbeat `work_rules` (work_rules.work_rules_for_device).
        "working_today": rules["days"][today.weekday()] == "1" and holiday is None and leave_today != "full",
        "holiday_today": holiday, "leave_today": leave_today,
    }


def _member_tasks(member: Member, ent: Entitlements, now: datetime, today: date) -> dict[str, Any]:
    """Assigned tasks they are on + their own personal tasks (the member's `GET /api/tasks/` set). Counts cover open
    tasks; `waiting_ok` = their assigned tasks done and waiting for the owner's OK; `top` = the first 3 of
    `order=due` (L17). One query: the open rows and the ones waiting for an OK (a member's open tasks are few)."""
    from z_devices import task_service
    from z_devices.task_due import due_of

    empty = {"open": 0, "due_today": 0, "late": 0, "waiting_ok": 0, "personal_open": 0, "top": []}
    if not ent.has(plan.TEAM_CHAT):  # member-api §2.5: no team tasks on the plan -> nothing to list
        return empty
    actor = task_service.Actor.for_member(member)
    qs = task_service._ordered(actor, task_service.member_visible(member), "all", "due")  # L17 order, `_done` 0/1
    waiting = Q(kind=Task.Kind.ASSIGNED, status=Task.Status.REVIEW)
    rows = list(qs.filter(Q(_done=0) | waiting).values(
        "pk", "rev", "kind", "visibility", "title", "due_at", "due_date", "due_time", "priority", "status", "_done"))
    open_rows = [r for r in rows if r["_done"] == 0]
    # The `due` the client shows (`due_of`: `due_at` wins over a stale pair, X-19), so a task counts as due today on
    # the same day its `due` says. No query (the work zone is the server's).
    dues = [due_of(SimpleNamespace(due_at=r["due_at"], due_date=r["due_date"], due_time=r["due_time"],
                                   owner=member.owner)) for r in open_rows]
    shown = list(zip(open_rows, dues))[:TOP_TASKS]
    unread = _task_unread(member, [r["pk"] for r, _due in shown])
    top = []
    for r, due in shown:
        top.append({"id": r["pk"], "rev": r["rev"], "kind": r["kind"], "visibility": r["visibility"],
                    "title": r["title"], "due": due, "priority": r["priority"], "status": r["status"],
                    "from": "owner" if r["kind"] == Task.Kind.ASSIGNED else "self",
                    # v2.0 V1: open with its due time before now (the `late` count's rule).
                    "late": r["due_at"] is not None and r["due_at"] < now,
                    # v2.0 V1: the task thread's unread count for this member (T1 `chat.unread`'s rule).
                    "unread": unread.get(r["pk"], 0)})
    return {
        "open": len(open_rows),
        "due_today": sum(1 for due in dues if due is not None and due["date"] == today.isoformat()),
        "late": sum(1 for r in open_rows if r["due_at"] is not None and r["due_at"] < now),
        "waiting_ok": sum(1 for r in rows if r["kind"] == Task.Kind.ASSIGNED and r["status"] == Task.Status.REVIEW),
        # v2.0 V1: their own personal tasks that are open.
        "personal_open": sum(1 for r in open_rows if r["kind"] == Task.Kind.PERSONAL),
        "top": top,
    }


def _task_unread(member: Member, task_ids: list[int]) -> dict[int, int]:
    """Unread task-thread lines of the top tasks for this member, in ONE grouped query (none when no task is shown):
    `work_tasks.chat_summaries`' rule (every line about the task except the member's own, newer than their
    `TaskChatRead` mark). L76(2): H1's ceiling goes from 15 to 16 for it."""
    if not task_ids:
        return {}
    read = TaskChatRead.objects.filter(task_id=OuterRef("about_task_id"), member=member).values("last_read_at")[:1]
    rows = (Message.objects.filter(about_task_id__in=task_ids)
            .exclude(sender=Message.Sender.MEMBER, member_id=member.pk)
            .filter(created_at__gt=Coalesce(Subquery(read), _EPOCH))
            .order_by().values("about_task_id").annotate(n=Count("id")).values_list("about_task_id", "n"))
    return dict(rows)


def _member_chats(member: Member, owner: User, ent: Entitlements, now: datetime) -> dict[str, Any]:
    """Unread chats: the admin chat with the owner (always, as the PC shows it), and with team chat on the plan the
    member's groups and direct chats (`z_chat.services.conversations_for_member` + `unread_count` rules, counted for
    every chat with its row in one query). `top` = the 2 chats whose newest unread line is newest."""
    from z_chat.models import ChatMessage, Conversation, ConversationMember
    from z_chat.services import KEEP_READ_ONLY, owner_name

    owner_first = _first(owner_name(owner))
    found: list[dict[str, Any]] = []  # {"at", "unread", "entry", "line" (filled for the top only)}

    # The admin chat: the owner's lines the member hasn't read (never email-only ones, `messages_for_device`).
    # One query: the newest such line with the count of all of them.
    admin = Message.objects.filter(member=member, sender=Message.Sender.OWNER, read_by_member=False).exclude(
        channel=Message.Channel.EMAIL)
    count = Subquery(admin.order_by().values("member").annotate(c=Count("id")).values("c"))
    admin_last = admin.select_related("chat_file").annotate(n=count).order_by("-created_at", "-id").first()
    if admin_last is not None:
        found.append({"at": admin_last.created_at, "unread": admin_last.n, "kind": "admin", "id": None,
                      "name": owner_name(owner)})

    lines = ChatMessage.objects.filter(deleted_at__isnull=True, system=False).exclude(sender_member_id=member.pk)
    if ent.has(plan.TEAM_CHAT):
        keep = now - KEEP_READ_ONLY
        floor = ent.chat_since(now)
        if floor is not None:
            lines = lines.filter(created_at__gte=floor)
        other = ConversationMember.objects.filter(conversation=OuterRef("conversation")).exclude(member=member)
        # visible_lines + unread_count of each chat, read with the chat rows in one statement: lines from a second
        # before they joined, up to when they left, after their read mark, never their own, never a system line.
        unread = lines.filter(
            conversation_id=OuterRef("conversation_id"),
            created_at__gte=OuterRef("joined_at") - timedelta(seconds=1),
            created_at__lte=Coalesce(OuterRef("left_at"), _NEVER),
            created_at__gt=Coalesce(OuterRef("last_read_at"), _EPOCH),
        )
        rows = list(
            ConversationMember.objects.filter(member=member, conversation__owner_id=member.owner_id)
            .filter(Q(left_at__isnull=True) | Q(left_at__gt=keep))
            .select_related("conversation")
            .annotate(other_left=Subquery(other.values("left_at")[:1]),
                      other_name=Subquery(other.values("member__name")[:1]),
                      unread_n=_count_of(unread, group="conversation_id"),
                      unread_at=Subquery(unread.order_by("-created_at", "-id").values("created_at")[:1]))
        )
        for r in rows:
            conv = r.conversation
            # A direct chat whose other person left more than 30 days ago is gone from the list
            # (conversations_for_member).
            if conv.kind == Conversation.Kind.DIRECT and r.other_left is not None and r.other_left <= keep:
                continue
            if not r.unread_n:
                continue
            name = conv.name if conv.kind == Conversation.Kind.GROUP else (r.other_name or "")
            found.append({"at": r.unread_at, "unread": r.unread_n, "kind": conv.kind, "id": conv.pk, "name": name})

    found.sort(key=lambda e: (e["at"], e["id"] or 0), reverse=True)
    top = found[:TOP_CHATS]
    # The newest unread line of each top team chat, all in one query (the admin chat's was read with its count).
    team = [e for e in top if e["kind"] != "admin"]
    newest: dict[int, Any] = {}
    if team:
        pick = Q(pk__in=[])
        for e in team:
            pick |= Q(conversation_id=e["id"], created_at=e["at"])
        for line in (lines.filter(pick).select_related("sender_member", "chat_file")
                     .order_by("conversation_id", "-created_at", "-id")):
            newest.setdefault(line.conversation_id, line)
    out = []
    for e in top:
        if e["kind"] == "admin":
            msg = admin_last
            f = _related(msg, "chat_file") if msg else None
            last = None if msg is None else {
                "by": {"kind": "owner", "member_id": None, "first_name": owner_first},
                "text": _short(_file_text(f, _admin_text(msg))),
                "at": _iso(msg.created_at), "has_file": f is not None,
                "kind": _line_kind(f, task=msg.kind == Message.Kind.TASK),  # v2.0 V1
            }
        else:
            line = newest.get(e["id"])
            f = _related(line, "chat_file") if line else None
            last = None if line is None else {
                "by": ({"kind": "owner", "member_id": None, "first_name": owner_first} if line.sender_member_id is None
                       else {"kind": "member", "member_id": line.sender_member_id,
                             "first_name": _first(line.sender_member.name if line.sender_member else "")}),
                "text": _short(_file_text(f, line.body)),
                "at": _iso(line.created_at), "has_file": f is not None,
                "kind": _line_kind(f, task=line.task_id is not None, system=line.system),  # v2.0 V1
            }
        # v2.0 V1 `key`: "admin", "g<id>" (group) or "d<id>" (direct), the share-target / chat-list key.
        key = "admin" if e["kind"] == "admin" else f"{'g' if e['kind'] == 'group' else 'd'}{e['id']}"
        out.append({"key": key, "kind": e["kind"], "id": e["id"], "name": e["name"], "unread": e["unread"],
                    "last": last})
    return {"unread_chats": len(found), "unread_lines": sum(e["unread"] for e in found), "top": out}


# --- H2 · GET /api/owner/today/ --------------------------------------------------------------------------------------

# `team` order (§3.11.2): needs-you first, then working, on break, not started, logged out, on leave, offline.
STATE_ORDER = {"working": 0, "on_break": 1, "not_started": 2, "logged_out": 3, "on_leave": 4, "offline": 5}


def owner_today(owner: User, request: Any = None) -> dict[str, Any]:
    from django.conf import settings

    ent = entitlements_for(owner)
    head = live_head(owner, ent)  # before every other read (§3.11)
    now, tz, today, start = _clock(owner)
    work = ent.has(plan.WORK_TIME)
    team_chat = ent.has(plan.TEAM_CHAT)

    from .models import IDLE_DAYS, MemberAppAccess, MemberSession

    # v2.0 V2 (`on_app`, `app_adoption`): a live Android session (not revoked, not idle) and the owner's app access
    # switch, read with the members (no query of their own).
    members_qs = Member.objects.filter(owner=owner, is_active=True).order_by("name", "id").annotate(
        on_app=Exists(MemberSession.objects.filter(member=OuterRef("pk"), revoked_at__isnull=True, platform="android",
                                                   last_used_at__gte=now - timedelta(days=IDLE_DAYS))),
        app_off=Exists(MemberAppAccess.objects.filter(member=OuterRef("pk"), enabled=False)))
    if work:  # a full day's approved leave today, read with the member (one query)
        members_qs = members_qs.annotate(on_leave=Exists(Leave.objects.filter(
            member=OuterRef("pk"), date=today, status=Leave.Status.APPROVED, half=False)))
    members = list(members_qs)
    on_leave = {m.pk for m in members if getattr(m, "on_leave", False)}
    devices = list(Device.objects.filter(owner=owner, is_revoked=False))
    by_member: dict[int, list[Device]] = {}
    for d in devices:
        if d.member_id is not None:
            by_member.setdefault(d.member_id, []).append(d)

    pending, pending_count, waiting = _pending(owner) if work else ([], 0, set())

    team: list[tuple[tuple, dict[str, Any]]] = []
    counts = {"working": 0, "on_break": 0, "not_started": 0, "logged_out": 0, "on_leave": 0}
    for m in members:
        device = _pick_pc(by_member.get(m.pk, []))
        state, since, worked, _brk = _pc_work(device, start, now)
        online = bool(device and device.is_online)
        if work and m.pk in on_leave and not (online and state in (W.WORKING, W.ON_BREAK)):
            shown = "on_leave"
        elif not online:
            shown = "offline"
        else:
            shown = {W.WORKING: "working", W.ON_BREAK: "on_break", W.ENDED: "logged_out"}.get(state, "not_started")
        if shown in counts:
            counts[shown] += 1
        row = {
            "member": _member_json(m, request),
            "device": None if device is None else {"id": device.pk, "name": device.hostname, "online": online,
                                                   "last_seen_at": _iso(device.last_seen_at)},
            "state": shown,
            "since": _iso(since) if work and shown in ("working", "on_break", "logged_out") else None,
            "waiting_ok": (m.pk in waiting) if work else None,
            "worked_seconds": worked if work else None,
            "on_app": bool(m.on_app) and not m.app_off,  # v2.0 V2
        }
        team.append(((0 if m.pk in waiting else 1, STATE_ORDER[shown], m.name.lower(), m.pk), row))
    team.sort(key=lambda t: t[0])

    alerts, alerts_today = _alerts(owner, ent, start)
    numbers = _owner_counts(owner, ent, team_chat, now, alerts_today)
    return {
        "date": today.isoformat(),
        "server_time": _iso(now),
        "live_head": head,
        "offline_after_s": int(settings.ZINWE_DEVICE_OFFLINE_AFTER_SECONDS),
        "counts": {
            "members": len(members),
            **{k: (v if work else None) for k, v in counts.items()},
            "pcs": len(devices),
            "pcs_online": sum(1 for d in devices if d.is_online),
            "needs_you": pending_count if work else None,
            "alerts_today": numbers["alerts_today"],
            "tasks_to_check": numbers["tasks_to_check"],
            "tasks_late": numbers["tasks_late"],
            "unread_chats": numbers["unread_chats"],
        },
        "needs_you": _needs_you(owner, pending, tz, request) if work else None,
        "alerts": alerts,
        "team": [row for _key, row in team[:TEAM_MAX]],
        "team_more": max(0, len(team) - TEAM_MAX),
        # v2.0 V2 (PLAN-04 "4 of 9 members are on the app"): members with app access on, and how many are on the app.
        "app_adoption": {"on_app": sum(1 for m in members if m.on_app and not m.app_off),
                         "members": sum(1 for m in members if not m.app_off)},
    }


def _pending(owner: User) -> tuple[list[WorkLog], int, set[int]]:
    """The break / log-out asks waiting for the owner (`approval = pending`): the newest 20 rows, how many there are,
    and who is waiting. Asks are never pruned and an owner may leave them for months, so the rows are never all read:
    one query for the newest 21; only when there are more than 20 does a second (aggregate) query count them all."""
    qs = WorkLog.objects.filter(owner=owner, approval=WorkLog.Approval.PENDING)
    rows = list(qs.select_related("member").order_by("-at", "-id")[: NEEDS_YOU_MAX + 1])
    if len(rows) <= NEEDS_YOU_MAX:
        return rows, len(rows), {w.member_id for w in rows if w.member_id is not None}
    per_member = list(qs.order_by().values("member_id").annotate(n=Count("id")))
    return (rows[:NEEDS_YOU_MAX], sum(r["n"] for r in per_member),
            {r["member_id"] for r in per_member if r["member_id"] is not None})


def _needs_you(owner: User, pending: list[WorkLog], tz: Any, request: Any) -> list[dict[str, Any]]:
    """The break / log-out asks waiting for the owner's OK (the `approval-<id>` items of `owner_feed`), newest first,
    at most 20. `nth_today` = which break (or log-out) of that person's day it is; one query for all of them."""
    from z_devices.work_time import day_start, local_day

    shown = pending[:NEEDS_YOU_MAX]
    if not shown:
        return []
    first_day = min(local_day(w.at, tz) for w in shown)
    same_kind = list(WorkLog.objects.filter(owner=owner, member_id__in={w.member_id for w in shown if w.member_id},
                                            state__in=[WorkLog.State.ON_BREAK, WorkLog.State.ENDED],
                                            at__gte=day_start(first_day, tz))
                     .values_list("pk", "member_id", "state", "at"))
    out = []
    for w in shown:
        day = local_day(w.at, tz)
        nth = sum(1 for pk, mid, state, at in same_kind
                  if mid == w.member_id and state == w.state and local_day(at, tz) == day and (at, pk) <= (w.at, w.pk))
        out.append({
            "id": w.pk, "kind": "break" if w.state == WorkLog.State.ON_BREAK else "logout",
            "member": _member_json(w.member, request), "reason": w.reason, "note": w.note, "at": _iso(w.at),
            "nth_today": max(nth, 1) if w.member_id else 1, "approval": w.approval,
        })
    return out


def _alert_rows(owner: User, ent: Entitlements, start: datetime) -> Any:
    """Today's alerts as the dashboard counts them (`services.alert_counts`: the plan's kinds, no rule confirmations)."""
    from z_devices.services import confirmation_q

    return (DeviceEvent.objects.filter(device__owner=owner, occurred_at__gte=start)
            .exclude(plan.locked_kinds_q("type", ent)).exclude(confirmation_q()))


def _alerts(owner: User, ent: Entitlements, start: datetime) -> tuple[list[dict[str, Any]] | None, Any]:
    """Today's 3 newest alerts, and the query that counts them all (counted with the other numbers in
    `_owner_counts`, one statement), or (None, None) when no alert module is on the plan. `id` is the web push item id
    (`alert-<id>`, owner_feed)."""
    from z_devices.events import build_title

    if not ent.modules & ALERT_MODULES:
        return None, None
    qs = _alert_rows(owner, ent, start)
    from z_devices.services import is_before_member

    newest = list(qs.select_related("device__member").order_by("-occurred_at", "-id")[:TOP_ALERTS])
    return [{"id": f"alert-{e.pk}", "title": build_title(e.type, e.data, e.device.hostname),
             # An alert from before the PC joined its current member is not theirs (wave 17 finding 15).
             "member_name": e.device.member.name if e.device.member_id and not is_before_member(e) else None,
             "device_name": e.device.hostname, "at": _iso(e.occurred_at)} for e in newest], qs


def _owner_counts(owner: User, ent: Entitlements, team_chat: bool, now: datetime,
                  alert_rows: Any) -> dict[str, int | None]:
    """H2's counted numbers in ONE statement (scalar subqueries on the owner's row):
    - `alerts_today`: every alert of today (null without an alert module);
    - `tasks_to_check` / `tasks_late`: assigned tasks only, never a personal one: waiting for the owner's OK, and open
      past their due time (null without team chat);
    - `unread_chats`: chats with lines the owner hasn't read: admin chats (a member's lines, never one about a private
      personal task) and, with team chat on the plan, groups. Never a direct chat (the owner never reaches one). A group
      counts when one unread member line exists (EXISTS, so the database stops at the first one)."""
    from z_chat.models import ChatMessage, Conversation
    from z_devices.owner_feed import _private_task_lines

    ann: dict[str, Any] = {
        "admin_unread": _count_of(
            Message.objects.filter(owner=owner, sender=Message.Sender.MEMBER, read_by_owner=False)
            .exclude(_private_task_lines()), field="member_id", distinct=True),
    }
    if alert_rows is not None:
        ann["alerts_today"] = _count_of(alert_rows, group="device__owner")
    if team_chat:
        done = [Task.Status.APPROVED, Task.Status.CANCELLED, Task.Status.DONE, Task.Status.REVIEW]
        assigned = Task.objects.filter(owner=owner, kind=Task.Kind.ASSIGNED)
        ann["tasks_to_check"] = _count_of(assigned.filter(status=Task.Status.REVIEW))
        ann["tasks_late"] = _count_of(assigned.filter(due_at__lt=now).exclude(status__in=done))
        lines = ChatMessage.objects.filter(conversation=OuterRef("pk"), deleted_at__isnull=True, system=False,
                                           sender_member__isnull=False)
        floor = ent.chat_since(now)
        if floor is not None:
            lines = lines.filter(created_at__gte=floor)
        unread_groups = Conversation.objects.filter(owner=owner, kind=Conversation.Kind.GROUP).filter(
            Q(Exists(lines.filter(created_at__gt=OuterRef("owner_last_read_at"))))
            | Q(owner_last_read_at__isnull=True) & Q(Exists(lines)))
        ann["group_unread"] = _count_of(unread_groups)
    row = User.objects.filter(pk=owner.pk).annotate(**ann).values(*ann).get()
    return {
        "alerts_today": row.get("alerts_today"),
        "tasks_to_check": row.get("tasks_to_check"),
        "tasks_late": row.get("tasks_late"),
        "unread_chats": row["admin_unread"] + row.get("group_unread", 0),
    }
