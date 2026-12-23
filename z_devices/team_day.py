"""
v2.0 Business app owner reads (specs/v20.md V3, V4): the approvals list, one member's day, and the activity feed.

- `approvals(owner)`: V3 `GET /api/devices/approvals/`: every pending break / log-out inside the plan history (newest
  first, at most 100) and the ones answered today (at most 50). Decisions go through the existing
  `POST /api/devices/work-log/<id>/decision/` (core §5.5, `only_if_pending`).
- `member_day(owner, member, day)`: V4 `GET /api/devices/members/<id>/day/?date=`.
- `activity(owner, ...)`: V4 `GET /api/devices/activity/?member=&kinds=&before=&limit=`: work rows, decisions, assigned
  task activity (never an undone one, never a personal task) and alerts (the plan's modules, every severity),
  newest first on an opaque keyset cursor `(at, kind, id)`.

Privacy: the owner's own team only; no personal tasks, chat text, app or website usage or file names.
"""
from __future__ import annotations

import base64
import binascii
from datetime import date, datetime, timedelta
from typing import Any, Iterable

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from z_auth import entitlements as plan
from z_auth.entitlements import entitlements_for
from z_auth.models import User

from .models import Device, DeviceEvent, Member, Task, TaskActivity, WorkLog

PENDING_MAX = 100
ANSWERED_MAX = 50
ACTIVITY_DEFAULT = 50
ACTIVITY_MAX = 100
KINDS = ("work", "approval", "task", "alert")
# V4: the task activity the feed shows (assigned tasks only). An undone one is left out (D1).
TASK_FEED_ACTIONS = ("created", "finished", "done", "approved", "reopened", "help", "cantdo")
APPROVED_STATES = (WorkLog.State.ON_BREAK, WorkLog.State.ENDED)
SAME_WITHIN = timedelta(minutes=5)  # services.APPROVAL_SAME_WITHIN (F-02 `_same_request`)


class BadQuery(Exception):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message


def _iso(value: Any) -> str | None:
    return None if value is None else value.isoformat().replace("+00:00", "Z")


def _first(name: str) -> str:
    return (name or "").split(" ")[0] or name or ""


def _who(member: Member | None, device: Device | None, request: Any, picture: bool = True) -> dict[str, Any]:
    from .pictures import picture_payload, picture_url

    if member is None:
        out: dict[str, Any] = {"id": None, "name": device.hostname if device else ""}
        if picture:
            out["picture_url"] = None
        return out
    out = {"id": member.pk, "name": member.name}
    if picture:
        payload = picture_payload(member, request)
        out["picture_url"] = picture_url(member, request) if payload and payload["kind"] == "photo" else None
    return out


# --- V3 · approvals ------------------------------------------------------------------------------------------------


def approvals(owner: User, request: Any = None, now: datetime | None = None) -> dict[str, Any]:
    from .work_time import day_start, work_zone

    now = now or timezone.now()
    tz = work_zone(owner)
    start = day_start(timezone.localdate(now, tz), tz)
    ent = entitlements_for(owner)
    if not ent.has(plan.WORK_TIME):
        # The decision route answers 403 without work hours, so nothing is listed to approve (degrades like V2 and the
        # activity feed; wave 17 finding 21).
        return {"server_time": _iso(now), "pending": [], "answered_today": []}
    since = ent.history_since(now)
    base = WorkLog.objects.filter(owner=owner, state__in=APPROVED_STATES).select_related("member", "device")
    pending_qs = base.filter(approval=WorkLog.Approval.PENDING)
    if since is not None:
        pending_qs = pending_qs.filter(at__gte=since)
    pending = list(pending_qs.order_by("-at", "-id")[:PENDING_MAX])
    answered = list(base.filter(decided_at__gte=start, approval__in=[WorkLog.Approval.APPROVED,
                                                                      WorkLog.Approval.DENIED])
                    .filter(_one_per_decision()).order_by("-decided_at", "-id")[:ANSWERED_MAX])
    same = _same_requests(owner, pending + answered)
    return {
        "server_time": _iso(now),
        "pending": [_approval_json(w, same.get(w.pk, []), request) for w in pending],
        "answered_today": [_approval_json(w, same.get(w.pk, []), request) for w in answered],
    }


def _same_requests(owner: User, rows: list[WorkLog]) -> dict[int, list[int]]:
    """For each row, the other rows `decide_break` settles with it (F-02: same person, or this PC when no member; same
    state; within 5 minutes): still waiting ones for a pending row, the ones answered at the same moment for an
    answered row. One query for every shown row."""
    if not rows:
        return {}
    lo = min(w.at for w in rows) - SAME_WITHIN
    hi = max(w.at for w in rows) + SAME_WITHIN
    people = {w.member_id for w in rows if w.member_id}
    pcs = {w.device_id for w in rows if not w.member_id}
    near = list(WorkLog.objects.filter(owner=owner, state__in=APPROVED_STATES, at__range=(lo, hi))
                .filter(Q(member_id__in=people) | Q(member__isnull=True, device_id__in=pcs))
                .values_list("pk", "member_id", "device_id", "state", "at", "approval", "decided_at"))
    out: dict[int, list[int]] = {}
    for w in rows:
        ids = []
        for pk, mid, did, state, at, approval, decided_at in near:
            if pk == w.pk or state != w.state or abs(at - w.at) > SAME_WITHIN:
                continue
            if (mid != w.member_id) if w.member_id else (mid is not None or did != w.device_id):
                continue
            if w.approval == WorkLog.Approval.PENDING:
                if approval not in (WorkLog.Approval.PENDING, ""):
                    continue
            elif decided_at != w.decided_at:
                continue
            ids.append(pk)
        out[w.pk] = sorted(ids)
    return out


def _one_per_decision() -> Q:
    """One answered row per decision (wave 17 finding 8): `decide_break` stamps the rows of one request with the same
    `decided_at`, so only the lowest id of each such group is listed (the others are its `same_request_ids`). Done in
    SQL, so a group never splits across two pages of the activity feed."""
    sibling = WorkLog.objects.filter(owner_id=OuterRef("owner_id"), state=OuterRef("state"),
                                     decided_at=OuterRef("decided_at"), pk__lt=OuterRef("pk"))
    by_member = sibling.filter(member_id=OuterRef("member_id"))  # NULL never equals NULL: bare PCs are below
    by_pc = sibling.filter(member__isnull=True, device_id=OuterRef("device_id"))
    return ~Q(Exists(by_member)) & ~(Q(member__isnull=True) & Q(Exists(by_pc)))


def _approval_json(w: WorkLog, same: list[int], request: Any) -> dict[str, Any]:
    return {
        "id": w.pk, "type": "break" if w.state == WorkLog.State.ON_BREAK else "logout",
        "member": _who(w.member, w.device, request),
        "pc": {"id": w.device_id, "name": w.device.hostname} if w.device_id else None,
        "at": _iso(w.at), "reason": w.reason, "note": w.note, "state": w.approval,
        "decided_at": _iso(w.decided_at), "decision_note": w.decision_note, "same_request_ids": same,
    }


# --- V4 · activity feed --------------------------------------------------------------------------------------------


def encode_cursor(at: datetime, kind: str, pk: int) -> str:
    raw = f"{at.isoformat()}|{kind}|{pk}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(value: str) -> tuple[datetime, str, int]:
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)).decode()
        at_s, kind, pk_s = raw.split("|")
        at = parse_datetime(at_s)
        if at is None or kind not in KINDS:
            raise ValueError
        return at, kind, int(pk_s)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise BadQuery("before", "That page link is not valid any more. Load the list again.") from None


def _after_cursor(field: str, kind: str, cursor: tuple[datetime, str, int] | None) -> Q:
    """Rows strictly older than the cursor in (at, kind, id) order, for one source."""
    if cursor is None:
        return Q()
    at, c_kind, c_pk = cursor
    older = Q(**{f"{field}__lt": at})
    if kind < c_kind:
        return older | Q(**{field: at})
    if kind == c_kind:
        return older | Q(**{field: at, "pk__lt": c_pk})
    return older


def _work_title(w: WorkLog) -> str:
    who = _first(w.member.name) if w.member_id else (w.device.hostname if w.device_id else "Someone")
    if w.state == WorkLog.State.ON_BREAK:
        return f"{who} took a break"
    if w.state == WorkLog.State.ENDED:
        return f"{who} logged out"
    if w.moved_from:
        return f"{who} moved to {w.device.hostname}" if w.device_id else f"{who} moved to another PC"
    if w.previous_state == WorkLog.State.ON_BREAK:
        return f"{who} is back from a break"
    return f"{who} started work"


def _task_title(a: TaskActivity) -> str:
    person = a.member if a.member_id else a.task.member
    who = person.name if person else "Someone"
    first = _first(who)
    by_owner = a.by == Task.By.OWNER
    words = {
        "created": f"You gave {first} a task",
        "help": f"{who} needs help with a task",
        "cantdo": f"{who} can't do a task",
        "finished": f"{who} finished a task",
        "done": f"{who} finished a task",
        "approved": f"You approved {first}'s task" if by_owner else f"{who} approved a task",
        "reopened": f"You reopened {first}'s task" if by_owner else f"{who} reopened a task",
    }
    return words.get(a.action, f"{who} updated a task")


def _link(member_id: int | None) -> str:
    return f"/app/activity?member={member_id}" if member_id else "/app/activity"


def activity(owner: User, member_id: int | None = None, kinds: Iterable[str] | None = None,
             before: str | None = None, limit: int = ACTIVITY_DEFAULT, lo: datetime | None = None,
             hi: datetime | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Newest first. `lo` / `hi` bound the time (the day view); the plan's history always applies."""
    from .events import build_title
    from .services import confirmation_q, is_before_member, since_member_q

    now = now or timezone.now()
    ent = entitlements_for(owner)
    wanted = [k for k in KINDS if kinds is None or k in set(kinds)]
    cursor = decode_cursor(before) if before else None
    limit = max(1, min(int(limit or ACTIVITY_DEFAULT), ACTIVITY_MAX))
    since = ent.history_since(now)
    floor = max(x for x in (since, lo) if x is not None) if (since or lo) else None
    items: list[tuple[tuple[datetime, str, int], dict[str, Any]]] = []
    more = False

    def window(qs: Any, field: str) -> Any:
        if floor is not None:
            qs = qs.filter(**{f"{field}__gte": floor})
        if hi is not None:
            qs = qs.filter(**{f"{field}__lt": hi})
        return qs

    def take(qs: Any, field: str, kind: str) -> list[Any]:
        nonlocal more
        rows = list(window(qs, field).filter(_after_cursor(field, kind, cursor))
                    .order_by(f"-{field}", "-pk")[: limit + 1])
        if len(rows) > limit:
            more = True
        return rows[:limit]

    work_on = ent.has(plan.WORK_TIME)
    if "work" in wanted and work_on:
        qs = WorkLog.objects.filter(owner=owner).select_related("member", "device")
        if member_id is not None:
            qs = qs.filter(member_id=member_id)
        for w in take(qs, "at", "work"):
            items.append(((w.at, "work", w.pk), {
                "id": f"work-{w.pk}", "kind": "work", "at": _iso(w.at),
                "member": _who(w.member, w.device, None, picture=False), "title": _work_title(w),
                "body": w.reason or "", "link": _link(w.member_id)}))
    if "approval" in wanted and work_on:
        qs = (WorkLog.objects.filter(owner=owner, state__in=APPROVED_STATES, decided_at__isnull=False,
                                     approval__in=[WorkLog.Approval.APPROVED, WorkLog.Approval.DENIED])
              .filter(_one_per_decision()).select_related("member", "device"))
        if member_id is not None:
            qs = qs.filter(member_id=member_id)
        for w in take(qs, "decided_at", "approval"):
            who = _first(w.member.name) if w.member_id else (w.device.hostname if w.device_id else "")
            what = "break" if w.state == WorkLog.State.ON_BREAK else "log-out"
            verb = "approved" if w.approval == WorkLog.Approval.APPROVED else "didn't approve"
            items.append(((w.decided_at, "approval", w.pk), {
                "id": f"approval-{w.pk}", "kind": "approval", "at": _iso(w.decided_at),
                "member": _who(w.member, w.device, None, picture=False), "title": f"You {verb} {who}'s {what}",
                "body": w.decision_note or "", "link": _link(w.member_id)}))
    if "task" in wanted and ent.has(plan.TEAM_CHAT):
        qs = (TaskActivity.objects.filter(task__owner=owner, task__kind=Task.Kind.ASSIGNED,
                                          action__in=TASK_FEED_ACTIONS, undone_at__isnull=True)
              .select_related("task__member", "member"))
        if member_id is not None:
            qs = qs.filter(Q(member_id=member_id) | Q(member__isnull=True, task__member_id=member_id))
        for a in take(qs, "at", "task"):
            person = a.member if a.member_id else a.task.member
            items.append(((a.at, "task", a.pk), {
                "id": f"task-{a.pk}", "kind": "task", "at": _iso(a.at),
                "member": _who(person, None, None, picture=False), "title": _task_title(a),
                "body": a.task.title, "link": f"/app/tasks?task={a.task_id}"}))
    if "alert" in wanted:
        qs = (DeviceEvent.objects.filter(device__owner=owner).exclude(plan.locked_kinds_q("type", ent))
              .exclude(confirmation_q()).select_related("device__member"))
        if member_id is not None:
            # Only from when the PC became theirs (finding 15): a re-enrolled PC's older alerts are not this member's.
            qs = qs.filter(device__member_id=member_id).filter(since_member_q())
        for e in take(qs, "occurred_at", "alert"):
            owned = e.device.member if e.device.member_id and not is_before_member(e) else None
            items.append(((e.occurred_at, "alert", e.pk), {
                "id": f"alert-{e.pk}", "kind": "alert", "at": _iso(e.occurred_at),
                "member": _who(owned, e.device, None, picture=False),
                "title": build_title(e.type, e.data, e.device.hostname), "body": "", "link": "/app/alerts",
                "severity": e.severity}))

    items.sort(key=lambda t: t[0], reverse=True)
    if len(items) > limit:
        more = True
    page = items[:limit]
    next_before = encode_cursor(*page[-1][0]) if more and page else None
    return {"results": [item for _key, item in page], "next_before": next_before, "server_time": _iso(now)}


# --- V4 · one member's day -----------------------------------------------------------------------------------------


def member_day(owner: User, member: Member, day: date | None = None, request: Any = None,
               now: datetime | None = None) -> dict[str, Any]:
    from .pictures import picture_payload, picture_url
    from .services import confirmation_q, since_member_q, work_day_totals
    from .work_phone import pc_day
    from .work_time import day_bounds, day_start, work_zone

    now = now or timezone.now()
    ent = entitlements_for(owner)
    tz = work_zone(owner)
    today = timezone.localdate(now, tz)
    day = day or today
    since = ent.history_since(now)
    if day > today:
        raise BadQuery("date", "That day hasn't happened yet.")
    if since is not None and day < timezone.localtime(since, tz).date():
        raise BadQuery("date", "That day is older than your plan keeps.")
    lo, hi = day_bounds(day, day, tz)
    work_on = ent.has(plan.WORK_TIME)

    devices = list(Device.objects.filter(owner=owner, member=member, is_revoked=False))
    device = (max(devices, key=lambda d: (d.work_moved_to_id is None, d.last_seen_at or d.enrolled_at, d.id))
              if devices else None)
    logs = list(WorkLog.objects.filter(owner=owner, member=member, at__gte=lo, at__lt=min(hi, now))
                .order_by("at", "id")) if work_on else []
    if not work_on:
        state, since_at = None, None
    elif day == today:
        state, since_at, _w, _b = pc_day(device, day_start(today, tz), now)
    else:
        state = logs[-1].state if logs else "not_started"
        since_at = logs[-1].at if logs else None

    numbers: dict[str, Any] = {"worked_seconds": None, "break_seconds": None, "breaks": None}
    if work_on:
        totals = work_day_totals(owner, day, member.pk, now=now)["totals"]
        numbers = {"worked_seconds": sum(t["worked_seconds"] for t in totals),
                   "break_seconds": sum(t["break_seconds"] for t in totals),
                   "breaks": sum(t["breaks"] for t in totals)}
    team = ent.has(plan.TEAM_CHAT)
    if team:
        from .work_tasks import _for_member

        mine = Task.objects.filter(owner=owner, kind=Task.Kind.ASSIGNED).filter(_for_member(member.pk))
        numbers["tasks_done"] = (TaskActivity.objects.filter(
            task__in=mine, action__in=("done", "finished"), undone_at__isnull=True, at__gte=lo, at__lt=hi)
            .filter(Q(member=member) | Q(member__isnull=True)).values("task_id").distinct().count())
        numbers["tasks_open"] = mine.exclude(status__in=[Task.Status.APPROVED, Task.Status.CANCELLED,
                                                         Task.Status.DONE, Task.Status.REVIEW]).count()
    else:
        numbers["tasks_done"] = numbers["tasks_open"] = None
    numbers["alerts"] = (DeviceEvent.objects.filter(device__owner=owner, device__member=member, occurred_at__gte=lo,
                                                    occurred_at__lt=hi)
                         .filter(since_member_q())
                         .exclude(plan.locked_kinds_q("type", ent)).exclude(confirmation_q()).count())

    bar = []
    for i, w in enumerate(logs):
        if w.state not in (WorkLog.State.WORKING, WorkLog.State.ON_BREAK):
            continue
        nxt = logs[i + 1].at if i + 1 < len(logs) else (None if day == today else hi)
        bar.append({"state": w.state, "from": _iso(w.at), "to": _iso(nxt)})

    # The day's newest 100 items, oldest first. A busier day drops its earliest items: `timeline_truncated` says so
    # (wave 17 finding 9), and the client pages the rest from the activity feed (`before` = the first item's place).
    page = activity(owner, member_id=member.pk, limit=ACTIVITY_MAX, lo=lo, hi=hi, now=now)
    timeline = page["results"][::-1]
    payload = picture_payload(member, request)
    return {
        "date": day.isoformat(), "server_time": _iso(now),
        "member": {"id": member.pk, "name": member.name,
                   "picture_url": picture_url(member, request) if payload and payload["kind"] == "photo" else None,
                   "picture": payload, "role": member.role},
        "state": state, "since": _iso(since_at),
        "pc": None if device is None else {"id": device.pk, "name": device.hostname, "online": device.is_online,
                                           "last_seen_at": _iso(device.last_seen_at)},
        "numbers": numbers, "bar": bar, "timeline": timeline,
        "timeline_truncated": page["next_before"] is not None, "timeline_before": page["next_before"],
    }
