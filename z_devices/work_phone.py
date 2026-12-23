"""
v2.0 APP-06: the Zinwe app's Work tab (specs/v20.md V5, V6; member-api W1 §4.1, W2 §4.2).

- `work_today(member)`: W1 `GET /api/member/work/today/` (`WorkToday`): the member's own PC (the one that owns today,
  never a revoked one), their day, today's log, today's phone asks, health items they can act on, and the critical
  alerts of their own PCs (Q-M2 B narrowed to critical by L40 / LN3).
- `ask(member, ...)`: W2 `POST /api/member/work/ask/`: a break or log-out ask handed to the PC that owns the day on its
  next heartbeat (`heartbeat_ask`); the PC logs the `WorkLog` as today and sends `work_ask_id` with it
  (`apply_asks`), so `decide_break`, approvals and totals never learn about phones (Q-M3 A).

Only the caller's own data: never another PC's hostname, `device_id`, `moved_from`, `left_off_at`, or an owner-side
alert field (`handled_at`, `handled_by`, notes, emails).
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Iterable

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from z_auth import entitlements as plan
from z_auth.entitlements import entitlements_for

from .models import Device, DeviceEvent, Holiday, Leave, Member, WorkAsk, WorkLog

ASK_TTL = timedelta(minutes=10)
ALERT_DAYS = 7
ALERT_MAX = 20
# Lead default inside L40 (specs/v20.md V5, §14): members see their own PC's critical alerts only. Widening it is
# this one constant (e.g. add "warning").
MEMBER_ALERT_SEVERITIES = (DeviceEvent.Severity.CRITICAL,)

W = Device.WorkState


class AskRefused(Exception):
    """W2 409: `code` is `no_pc_online`, `not_working` or `ask_waiting`."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _iso(value: Any) -> str | None:
    return None if value is None else value.isoformat().replace("+00:00", "Z")


def day_pc(member: Member) -> Device | None:
    """The member's PC that owns today (`services.current_device_for`'s rule), among PCs still enrolled (E11)."""
    devices = [d for d in Device.objects.filter(owner_id=member.owner_id, member=member, is_revoked=False)]
    if not devices:
        return None
    return max(devices, key=lambda d: (d.work_moved_to_id is None, d.last_seen_at or d.enrolled_at, d.id))


def pc_day(device: Device | None, start: Any, now: Any) -> tuple[str, Any, int, int]:
    """(state, since, worked seconds, break seconds) for today, the numbers the owner sees (`live_work_seconds`); a PC
    last heard from before today has not started today (the H1 rule, so H1 and W1 never disagree)."""
    if device is None or device.work_updated_at is None or device.work_updated_at < start:
        return str(W.NOT_STARTED), None, 0, 0
    worked, on_break = device.live_work_seconds(now)
    state = str(device.work_state) if device.work_state in W.values else str(W.NOT_STARTED)
    return state, (device.work_since if state != W.NOT_STARTED else None), worked, on_break


def expire_asks(member_id: int, now: Any = None) -> int:
    """A `pending` ask older than 10 minutes becomes `expired` (read lazily: on W1, on W2, never a job)."""
    now = now or timezone.now()
    return WorkAsk.objects.filter(member_id=member_id, state=WorkAsk.State.PENDING,
                                  created_at__lt=now - ASK_TTL).update(state=WorkAsk.State.EXPIRED)


def ask_json(ask: WorkAsk) -> dict[str, Any]:
    return {"id": ask.pk, "kind": ask.kind, "reason": ask.reason, "note": ask.note, "state": ask.state,
            "at": _iso(ask.created_at), "applied_at": _iso(ask.applied_at)}


# --- W1 -------------------------------------------------------------------------------------------------------------


def work_today(member: Member, now: Any = None) -> dict[str, Any]:
    from . import work_rules
    from .events import build_title
    from .services import confirmation_q, pending_update, since_member_q
    from .work_time import day_start, work_zone

    owner = member.owner
    ent = entitlements_for(owner)
    now = now or timezone.now()
    tz = work_zone(owner)
    today = timezone.localdate(now, tz)
    start = day_start(today, tz)
    work = ent.has(plan.WORK_TIME)
    expire_asks(member.pk, now)

    devices = list(Device.objects.filter(owner=owner, member=member, is_revoked=False))
    device = (max(devices, key=lambda d: (d.work_moved_to_id is None, d.last_seen_at or d.enrolled_at, d.id))
              if devices else None)
    update = pending_update(device.agent_version) if device is not None else None

    day = None
    rules = None
    if work:
        state, since, worked, on_break = pc_day(device, start, now)
        if device is not None:
            device.member = member
            rules = work_rules.effective_for_device(device)
        else:
            rules = work_rules.effective_for_member(owner, member)
        holiday = Holiday.objects.filter(owner=owner, date=today).order_by("id").values_list("name", flat=True).first()
        leave = Leave.objects.filter(member=member, date=today, status=Leave.Status.APPROVED).order_by("-id").first()
        leave_today = None if leave is None else ("half" if leave.half else "full")
        day = {
            "state": state, "since": _iso(since), "worked_seconds": worked, "break_seconds": on_break,
            "breaks": WorkLog.objects.filter(member=member, state=WorkLog.State.ON_BREAK, at__gte=start,
                                             at__lte=now).count(),
            "working_today": rules["days"][today.weekday()] == "1" and holiday is None and leave_today != "full",
            "holiday_today": holiday, "leave_today": leave_today,
        }

    log = []
    if work:
        for row in WorkLog.objects.filter(member=member, at__gte=start, at__lte=now).order_by("at", "id"):
            log.append({"id": row.pk, "state": row.state, "at": _iso(row.at), "reason": row.reason,
                        "note": row.note, "approval": row.approval, "decision_note": row.decision_note})

    asks = [{"id": a.pk, "kind": a.kind, "state": a.state, "at": _iso(a.created_at)}
            for a in WorkAsk.objects.filter(member=member, created_at__gte=start).order_by("created_at", "id")]

    health = []
    if device is not None:
        in_hours = bool(day and day["working_today"] and rules and _in_hours(rules, now, tz))
        if in_hours and not device.is_online:
            health.append({"kind": "pc_offline", "title": "Your PC is offline"})
        if update is not None:
            health.append({"kind": "update_needed", "title": "Your PC needs the Zinwe update"})
        if device.consent_state == Device.CONSENT_PENDING:
            health.append({"kind": "consent_pending", "title": "Your PC is waiting for your OK on the notice"})
        if device.usb_locked_at is not None:
            health.append({"kind": "usb_read_only", "title": "USB drives are read-only on your PC"})

    # Q-M2 B (L40), narrowed to critical: the last 7 days of this member's own enrolled PCs, never one where consent
    # was declined (nothing is collected there), inside the plan's history and modules.
    watched = [d for d in devices if d.consent_state != Device.CONSENT_DECLINED]
    alerts: list[dict[str, Any]] = []
    if watched:
        floor = now - timedelta(days=ALERT_DAYS)
        since = ent.history_since(now)
        if since is not None and since > floor:
            floor = since
        names = {d.pk: d.hostname for d in watched}
        rows = (DeviceEvent.objects.filter(device_id__in=list(names), severity__in=MEMBER_ALERT_SEVERITIES,
                                           occurred_at__gte=floor)
                .filter(since_member_q())  # never alerts from before this PC was theirs (finding 15)
                .exclude(plan.locked_kinds_q("type", ent)).exclude(confirmation_q())
                .order_by("-occurred_at", "-id").only("id", "type", "data", "severity", "occurred_at", "device_id")
                [:ALERT_MAX])
        alerts = [{"id": e.pk, "title": build_title(e.type, e.data, names[e.device_id]), "severity": e.severity,
                   "at": _iso(e.occurred_at)} for e in rows]

    return {
        "date": today.isoformat(),
        "server_time": _iso(now),
        "offline_after_s": int(settings.ZINWE_DEVICE_OFFLINE_AFTER_SECONDS),
        "pc": None if device is None else {
            "id": device.pk, "name": device.hostname, "online": device.is_online,
            "last_seen_at": _iso(device.last_seen_at), "update_needed": update is not None,
            "consent": device.consent_state,
        },
        "day": day,
        "log": log,
        "asks": asks,
        "health": health,
        "alerts": alerts,
    }


def _in_hours(rules: dict[str, Any], now: Any, tz: Any) -> bool:
    """Inside today's work hours (`start`..`end`, local), so an offline PC at night is not a health item."""
    local = now.astimezone(tz)
    minutes = local.hour * 60 + local.minute

    def m(hhmm: Any) -> int:
        try:
            h, mm = str(hhmm).split(":", 1)
            return int(h) * 60 + int(mm)
        except (TypeError, ValueError):
            return 0

    lo, hi = m(rules.get("start")), m(rules.get("end"))
    return lo <= minutes < hi if lo < hi else (minutes >= lo or minutes < hi)


# --- W2 -------------------------------------------------------------------------------------------------------------


@transaction.atomic
def ask(member: Member, kind: str, reason: str = "", note: str = "", session_id: Any = None) -> WorkAsk:
    """One `pending` ask per member, to the day's PC while it is online and working (break) or working / on a break
    (log-out). The member's row is the lock (as `_settle_work_day`), so two taps never make two asks."""
    from z_live import events

    from .work_tasks import owner_first_name

    Member.objects.select_for_update().filter(pk=member.pk).values_list("pk", flat=True).first()
    now = timezone.now()
    expire_asks(member.pk, now)
    device = day_pc(member)
    if device is None or not device.is_online:
        raise AskRefused("no_pc_online", f"Your PC is offline. Ask {owner_first_name(member.owner)} in chat.")
    from .work_time import day_start, work_zone

    tz = work_zone(member.owner)
    state, _since, _w, _b = pc_day(device, day_start(timezone.localdate(now, tz), tz), now)
    allowed = (W.WORKING,) if kind == WorkAsk.Kind.BREAK else (W.WORKING, W.ON_BREAK)
    if device.work_moved_to_id is not None or state not in allowed:
        raise AskRefused("not_working", "Start your day on your PC first." if kind == WorkAsk.Kind.BREAK
                         else "Your PC is not working right now.")
    # The day moved to another PC since an ask was made: that PC will never take it (heartbeat_ask), so it expires
    # now instead of blocking this one for up to 10 minutes (wave 17 finding 10).
    WorkAsk.objects.filter(member=member, state=WorkAsk.State.PENDING).exclude(device=device).update(
        state=WorkAsk.State.EXPIRED)
    if WorkAsk.objects.filter(member=member, state=WorkAsk.State.PENDING).exists():
        raise AskRefused("ask_waiting", "Your PC hasn't taken your last ask yet.")
    row = WorkAsk.objects.create(owner_id=member.owner_id, member=member, session_id=session_id, kind=kind,
                                 reason=(reason or "").strip()[:120], note=(note or "").strip()[:1000],
                                 device=device, created_at=now)
    events.work_changed(member.owner_id, member.pk, ["ask"])
    return row


def heartbeat_ask(device: Device, now: Any) -> dict[str, Any] | None:
    """The heartbeat's `work_ask` for this PC while an ask to it is pending and fresh (old agents ignore the key)."""
    if not device.member_id or device.work_moved_to_id is not None:
        return None  # a PC the day moved away from no longer acts for the member's day
    row = (WorkAsk.objects.filter(device=device, member_id=device.member_id, state=WorkAsk.State.PENDING,
                                  created_at__gte=now - ASK_TTL).order_by("created_at", "id").first())
    if row is None:
        return None
    return {"id": row.pk, "kind": row.kind, "reason": row.reason, "note": row.note}


# The work state a PC must log for each ask kind before the ask counts as done.
ASK_STATE = {WorkAsk.Kind.BREAK: WorkLog.State.ON_BREAK, WorkAsk.Kind.LOGOUT: WorkLog.State.ENDED}


def apply_asks(device: Device, applied: Iterable[tuple[int, WorkLog]], now: Any) -> int:
    """The PC switched for these asks (`work_ask_id` on a `work_events` entry): `applied` + the `WorkLog` linked. An
    ask that expired while the PC was busy still counts once the PC says it did it (the heartbeat only hands out fresh
    ones). Only a row in the state the ask asked for counts (`on_break` for a break, `ended` for a log-out: wave 17
    findings 10, 19), so an old or buggy agent can never mark a break done with a `working` row. Someone else's ask,
    one already applied, or a row in another state is left as it is."""
    n = 0
    for ask_id, log in applied:
        kinds = [kind for kind, state in ASK_STATE.items() if state == log.state]
        if not kinds:
            continue
        n += WorkAsk.objects.filter(
            pk=ask_id, device=device, member_id=device.member_id, kind__in=kinds,
            state__in=[WorkAsk.State.PENDING, WorkAsk.State.EXPIRED],
        ).update(state=WorkAsk.State.APPLIED, applied_at=now, work_log=log)
    return n
