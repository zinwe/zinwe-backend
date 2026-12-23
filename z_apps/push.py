"""
Phone push (BE-04, contract `core.md` §5; DECISIONS L40).

Two apps get Firebase pushes: the Zinwe app of a member (one `PushDevice` per install, bound to its `MemberSession`)
and the Zinwe Business app of an owner (bound to the owner's `Token`). Web push (`z_devices.web_push`) stays as it is.

Where pushes come from:
- **owners**: `owner_feed.items_for()` (the same items, ids and switches as web push), queued by the one call site
  `z_devices.web_push.announce()` -> `announce()` here (core §5.2);
- **members**: `z_apps.member_feed` items, queued by the `z_live.events` helpers (chat lines, owner admin chat lines,
  task thread lines, owner task changes), by `decide_break` (their break / log-out ask answered), by `announce()`
  for **critical** alerts on their own PC (L40), and by the hourly due reminders (§5.6, `send_due_reminders`).

Sending (§5.4): after commit, on a bounded queue drained by 8 sender threads (at most 8 at once in a process; a burst
waits in the queue, only a full queue of 1000 drops and logs), 5 s timeout, no retry. The hourly due reminders are
sent in the `run_jobs` process itself (it exits when done, so nothing may be left on a queue). Owner sends are queued
only when the owner has a Business app phone, member alert sends only when a critical alert came in. A dead token
(FCM `UNREGISTERED`, or `INVALID_ARGUMENT` on the token) deletes the row; other errors are logged by status and code
only, never the token or the text. An undo sends nothing (callers never queue one).

Skipped (§5.2): the sender themselves; a chat the member muted; a kind switched off; app access off, a session that
is revoked, idle or without the current member notice (§4.5); a plan without the member apps' module (team chat);
an inactive company account; an inactive member. Pacing: per recipient and conversation (or task), at most one push
per 10 s, per process.

Quiet hours (§5.3, L40): delivered at once on the silent `quiet` channel, never held back. Only "Needs you" rings
inside quiet hours, by `quiet.ring` (specs/v20.md V10): the kinds that still ring. Owners: `alert` (critical PC
alerts, always on and read-only) and optional `approval`; default `["alert"]`. Members: `task_high` (a high-priority
task the owner gives them: created, reassigned or people added to it) and optional `alert` (a critical alert on their
own PC); default `["task_high"]`. A due reminder is always quiet inside quiet hours.
`preview: false` blanks the text, the title too where it carries a task name or a message subject (§5.4); "Show the
message" is on by default (L40). `data.cursor` = the newest live event id when the push is sent, so the app can catch
up on open (§5.4).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from z_auth.send_queue import SendQueue

from . import fcm

logger = logging.getLogger("zinwe.apps.push")

KINDS = ("chat", "task", "approval", "alert")
MEMBER_KINDS = KINDS  # L40: members get `alert` (critical alerts on their own PC), writable, default on
QUIET_MODES = ("work_hours", "custom", "off")
MAX_THREADS = 8                      # sender threads (core §5.4 "max 8 at once")
MAX_WAITING = 1000                   # pushes waiting for a sender; above that one is dropped and logged
TTL = "14400s"                       # 4 h, same as web push (core §5.4)
PACE_SECONDS = 10                    # per recipient and conversation / task (core §5.2)
ALERT_PUSH_EVERY = timedelta(minutes=30)  # owners' non-critical alerts, like web push
MAX_AT_ONCE = 5                      # owner items from one batch, then one summary (as web push)
MAX_OWNER_DEVICES = 10
BLANK = {"chat": "New message", "task": "Task updated", "approval": "New request", "alert": "New alert"}
BLANK_MEMBER_APPROVAL = "Your request was answered"
# v2.0 V10: what may ring inside quiet hours, per actor, and the defaults (null `PushPrefs.quiet_ring`).
OWNER_RING = ("alert", "approval")
MEMBER_RING = ("task_high", "alert")
OWNER_RING_DEFAULT = ["alert"]
OWNER_RING_FIXED = "alert"  # core §5.3: critical owner alerts always ring; read-only in the list
MEMBER_RING_DEFAULT = ["task_high"]

sends = SendQueue("phone-push", workers=MAX_THREADS, maxsize=MAX_WAITING, logger="zinwe.apps.push")
_pace_lock = threading.Lock()
_paced: dict[tuple[str, str], float] = {}


def enabled() -> bool:
    return fcm.enabled()


# --- what a push says -----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    """One push (core §5.2 item `{id, title, body, link}` plus how it is sent)."""

    kind: str
    id: str
    title: str
    body: str
    link: str
    tag: str                         # one notification per conversation / task (collapse key, pacing key)
    rings: bool = False              # rings inside quiet hours ("Needs you", L40) when no `ring` list is given
    ring_kind: str = ""              # v2.0 V10: the `quiet.ring` value that lets this item ring ("" = never)
    approval: dict[str, Any] | None = None  # owner approval: data-only with actions (core §5.5)
    blank: str = ""                  # the body when `preview` is off (default: BLANK[kind])
    blank_title: str = ""            # the title when `preview` is off (default: the title, which then carries no text)


def short(text: str, limit: int = 140) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def rings_now(item: Item, ring: Iterable[str] | None) -> bool:
    """Does this item ring inside quiet hours? By the recipient's `quiet.ring` list (V10); without one, `item.rings`."""
    if ring is None or not item.ring_kind:
        return item.rings
    return item.ring_kind in set(ring)


def fcm_message(token: str, subject: str, item: Item, *, quiet: bool, preview: bool,
                cursor: str = "0", ring: Iterable[str] | None = None) -> dict[str, Any]:
    """The FCM HTTP v1 `message` (core §5.4, §5.5). `cursor` = the live event id the app catches up to on open;
    `ring` = the recipient's `quiet.ring` kinds (V10)."""
    channel = "quiet" if quiet and not rings_now(item, ring) else item.kind
    body = item.body if preview else (item.blank or BLANK.get(item.kind, "Open Zinwe"))
    title = item.title if preview else (item.blank_title or item.title)
    priority = "normal" if channel == "quiet" else "high"
    data = {"v": "1", "kind": item.kind, "id": item.id, "link": item.link, "cursor": str(cursor), "subject": subject}
    if item.approval is not None:
        # Data-only (no `notification` block), priority high, so the Business app draws it with Approve / Decline.
        data.update({"channel": channel, "title": title, "body": body,
                     "approval": json.dumps(item.approval, separators=(",", ":"))})
        return {"token": token, "android": {"priority": "high", "ttl": TTL, "collapse_key": item.tag}, "data": data}
    return {
        "token": token,
        "android": {
            "priority": priority, "ttl": TTL, "collapse_key": item.tag,
            "notification": {"channel_id": channel, "tag": item.tag, "title": title, "body": body},
        },
        "data": data,
    }


# --- settings (core §5.1 PushSettings) ------------------------------------------------------------------------------


@dataclass
class Prefs:
    kinds: dict[str, bool]
    quiet_mode: str
    quiet_start: str
    quiet_end: str
    preview: bool
    ring: list[str] = field(default_factory=list)


def _member_defaults() -> Prefs:
    return Prefs({k: True for k in MEMBER_KINDS}, "work_hours", "20:00", "08:00", True, list(MEMBER_RING_DEFAULT))


def member_ring(stored: Any) -> list[str]:
    if stored is None:
        return list(MEMBER_RING_DEFAULT)
    return [k for k in MEMBER_RING if k in set(stored or [])]


def owner_ring(stored: Any) -> list[str]:
    kinds = set(OWNER_RING_DEFAULT if stored is None else (stored or [])) | {OWNER_RING_FIXED}
    return [k for k in OWNER_RING if k in kinds]


def member_prefs(member_id: int) -> Prefs:
    from .models import PushPrefs

    out = _member_defaults()
    row = PushPrefs.objects.filter(member_id=member_id).first()
    if row is not None:
        out.kinds.update({k: bool(v) for k, v in (row.kinds or {}).items() if k in MEMBER_KINDS})
        out.quiet_mode, out.quiet_start, out.quiet_end, out.preview = (row.quiet_mode, row.quiet_start, row.quiet_end,
                                                                       row.preview)
        out.ring = member_ring(row.quiet_ring)
    return out


def owner_prefs(owner: Any) -> Prefs:
    """Owners' kinds are `NotificationPrefs` (one set of switches for browser and phone); quiet + preview here."""
    from z_devices.models import NotificationPrefs
    from z_devices.owner_feed import prefs_for

    from .models import PushPrefs

    feed = prefs_for(owner)
    kinds = {"chat": feed.chat, "task": feed.tasks, "approval": feed.approvals,
             "alert": feed.alerts != NotificationPrefs.AlertLevel.OFF}
    row = PushPrefs.objects.filter(owner=owner, member__isnull=True).first()
    if row is None:
        return Prefs(kinds, "off", "20:00", "08:00", True, owner_ring(None))
    return Prefs(kinds, row.quiet_mode, row.quiet_start, row.quiet_end, row.preview, owner_ring(row.quiet_ring))


def settings_json(prefs: Prefs) -> dict[str, Any]:
    return {
        "enabled": enabled(),
        "kinds": {k: bool(prefs.kinds.get(k, False)) for k in KINDS},
        "quiet": {"mode": prefs.quiet_mode, "start": prefs.quiet_start, "end": prefs.quiet_end,
                  "ring": list(prefs.ring)},
        "preview": prefs.preview,
    }


def save_member_prefs(member: Any, changes: dict[str, Any]) -> Prefs:
    from .models import PushPrefs

    with transaction.atomic():
        row, _ = PushPrefs.objects.select_for_update().get_or_create(member=member, defaults={"owner": None})
        _apply(row, changes)
        if "ring" in (changes.get("quiet") or {}):
            row.quiet_ring = member_ring(changes["quiet"]["ring"])
        if "kinds" in changes:
            row.kinds = {**(row.kinds or {}), **{k: bool(v) for k, v in changes["kinds"].items()}}
        row.updated_at = timezone.now()
        row.save()
    return member_prefs(member.pk)


def save_owner_prefs(owner: Any, changes: dict[str, Any]) -> Prefs:
    from z_devices.models import NotificationPrefs

    from .models import PushPrefs

    with transaction.atomic():
        kinds = changes.get("kinds") or {}
        if kinds:
            feed, _ = NotificationPrefs.objects.select_for_update().get_or_create(owner=owner)
            for kind, attr in (("chat", "chat"), ("task", "tasks"), ("approval", "approvals")):
                if kind in kinds:
                    setattr(feed, attr, bool(kinds[kind]))
            if "alert" in kinds:
                if not kinds["alert"]:
                    feed.alerts = NotificationPrefs.AlertLevel.OFF
                elif feed.alerts == NotificationPrefs.AlertLevel.OFF:
                    feed.alerts = NotificationPrefs.AlertLevel.WARNING  # the default level
            feed.save()
        if {"quiet", "preview"} & set(changes):
            row, _ = PushPrefs.objects.select_for_update().get_or_create(
                owner=owner, member__isnull=True, defaults={"quiet_mode": "off"})
            _apply(row, changes)
            if "ring" in (changes.get("quiet") or {}):
                row.quiet_ring = owner_ring(changes["quiet"]["ring"])
            row.updated_at = timezone.now()
            row.save()
    return owner_prefs(owner)


def _apply(row: Any, changes: dict[str, Any]) -> None:
    quiet = changes.get("quiet") or {}
    for key, attr in (("mode", "quiet_mode"), ("start", "quiet_start"), ("end", "quiet_end")):
        if key in quiet:
            setattr(row, attr, quiet[key])
    if "preview" in changes:
        row.preview = bool(changes["preview"])


# --- quiet hours (core §5.3) ----------------------------------------------------------------------------------------


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _between(now_min: int, start: str, end: str) -> bool:
    """Inside [start, end) local time; may cross midnight."""
    a, b = _minutes(start), _minutes(end)
    if a == b:
        return False
    return a <= now_min < b if a < b else (now_min >= a or now_min < b)


def is_quiet(prefs: Prefs, owner: Any, member: Any = None, now: datetime | None = None) -> bool:
    from z_devices.work_time import work_zone

    if prefs.quiet_mode == "off":
        return False
    now = now or timezone.now()
    tz = work_zone(owner)
    local = timezone.localtime(now, tz)
    now_min = local.hour * 60 + local.minute
    if prefs.quiet_mode == "custom":
        return _between(now_min, prefs.quiet_start, prefs.quiet_end)
    return not in_work_hours(owner, member, now)


def in_work_hours(owner: Any, member: Any = None, now: datetime | None = None) -> bool:
    """Now is inside the effective work hours of a working day that is no holiday and not the member's approved
    full-day leave (core §5.3 `work_hours`). Owners use the company's hours."""
    from z_devices import work_rules
    from z_devices.models import Holiday, Leave, WorkSchedule
    from z_devices.work_time import work_zone

    now = now or timezone.now()
    tz = work_zone(owner)
    local = timezone.localtime(now, tz)
    if member is not None:
        rules = work_rules.effective_for_member(owner, member)
    else:
        rules = work_rules.effective(owner, WorkSchedule.Scope.COMPANY, "")
    if (rules.get("days") or "1111110")[local.weekday()] != "1":
        return False
    if Holiday.objects.filter(owner=owner, date=local.date()).exists():
        return False
    if member is not None and Leave.objects.filter(member=member, date=local.date(), status=Leave.Status.APPROVED,
                                                   half=False).exists():
        return False
    return _between(local.hour * 60 + local.minute, rules.get("start") or "10:00", rules.get("end") or "19:00")


# --- phones (core §5.1) ---------------------------------------------------------------------------------------------


class WrongApp(ValueError):
    """`app` doesn't match the token kind (`zinwe` <-> Member, `zinwe_business` <-> owner Token): 400."""


class Busy(Exception):
    """Two registrations of the same phone or token raced twice in a row: 409, the app tries again."""


def subject_of(who: Any) -> str:
    return f"m{who.member_id}" if who.kind == "member" else f"o{who.owner.pk}"


def register(who: Any, app: str, install_id: str, fcm_token: str, app_version: str = "", locale: str = "",
             platform: str = "android") -> Any:
    """
    `PUT /api/push/device/`: upsert by (`app`, `install_id`), and **re-bind the row to the caller every time** (X-04):
    owner, subject, member, session, user are always overwritten. A token saved on another row moves here. A member
    session has one phone: its other rows go. Owners keep their newest 10.

    A race with another registration of the same `install_id` or `fcm_token` (a unique key) is tried once more; a
    second clash raises `Busy` (409). The database error is never logged here: its text carries the token.
    """
    for attempt in (1, 2):
        try:
            return _register(who, app, install_id, fcm_token, app_version, locale, platform)
        except IntegrityError:
            if attempt == 2:
                raise Busy() from None
    raise AssertionError("unreachable")


def _register(who: Any, app: str, install_id: str, fcm_token: str, app_version: str, locale: str,
              platform: str) -> Any:
    from .models import PushDevice

    wanted = "zinwe" if who.kind == "member" else "zinwe_business"
    if app != wanted:
        raise WrongApp(f"This token kind registers the {wanted} app.")
    bound = {
        "owner": who.owner,
        "subject": subject_of(who),
        "member": who.member if who.kind == "member" else None,
        "session": who.session if who.kind == "member" else None,
        "user": who.owner if who.kind == "owner" else None,
        "platform": (platform or "android")[:16],
        "fcm_token": fcm_token,
        "app_version": (app_version or "")[:32],
        "locale": (locale or "")[:16],
        "updated_at": timezone.now(),
    }
    with transaction.atomic():
        PushDevice.objects.filter(fcm_token=fcm_token).exclude(app=app, install_id=install_id).delete()
        row, _ = PushDevice.objects.update_or_create(app=app, install_id=install_id, defaults=bound)
        if who.kind == "member":
            # One phone per member session: a session can't collect pushes on many installs.
            PushDevice.objects.filter(session=who.session).exclude(pk=row.pk).delete()
        else:
            extra = (PushDevice.objects.filter(user=who.owner, app=app).order_by("-updated_at", "-id")
                     .values_list("pk", flat=True))
            PushDevice.objects.filter(pk__in=list(extra[MAX_OWNER_DEVICES:])).delete()
    return row


def unregister(who: Any, app: str, install_id: str) -> int:
    """`DELETE /api/push/device/`: the caller's own row only; anything else is simply nothing to do."""
    from .models import PushDevice

    rows = PushDevice.objects.filter(app=app, install_id=install_id)
    rows = rows.filter(member_id=who.member_id) if who.kind == "member" else rows.filter(user=who.owner)
    deleted, _ = rows.delete()
    return deleted


# --- queueing ---------------------------------------------------------------------------------------------------------


def to_members(owner_id: int, member_ids: Iterable[int | None], item: Item) -> None:
    """Queue `item` for these members of company `owner_id` (sent after commit). Call inside the saving
    transaction; a rollback sends nothing."""
    ids = sorted({int(i) for i in member_ids if i})
    if ids and enabled():
        transaction.on_commit(lambda: _start(_send_members, owner_id, ids, item), robust=True)


def announce(owner_id: int, kind: str, ids: list[int]) -> None:
    """The owner_feed rows `ids` of `kind` (from `web_push.announce`): the owner's Business app, plus, for alerts,
    the members whose PC raised a critical one (L40). Called on every PC event upload, so nothing is queued that has
    nobody to reach: the owner's send only when they have a Business app phone, the member send only when a critical
    alert on a member's PC is among `ids`."""
    if not (ids and enabled()):
        return
    wanted = list(ids)
    if _owner_devices_exist(owner_id):
        transaction.on_commit(lambda: _start(_send_owner, owner_id, kind, wanted), robust=True)
    if kind == "alert" and _member_criticals_exist(owner_id, wanted):
        transaction.on_commit(lambda: _start(_send_member_alerts, owner_id, wanted), robust=True)


def _owner_devices_exist(owner_id: int) -> bool:
    from .models import PushDevice

    return PushDevice.objects.filter(user_id=owner_id, app="zinwe_business").exists()


def _member_criticals_exist(owner_id: int, event_ids: list[int]) -> bool:
    from z_devices.models import DeviceEvent

    return DeviceEvent.objects.filter(pk__in=event_ids, device__owner_id=owner_id, severity="critical",
                                      device__member__isnull=False).exists()


def _start(fn: Callable[..., Any], *args: Any) -> None:
    """Send now (the test run) or put the job on the bounded queue; never blocks the request."""
    if getattr(settings, "ZINWE_PHONE_PUSH_INLINE", False):
        _safely(fn, *args)
        return
    sends.submit(_safely, fn, *args)


def _safely(fn: Callable[..., Any], *args: Any) -> None:
    try:
        fn(*args)
    except Exception:  # noqa: BLE001 -- a push is a courtesy: never the cause of a failure
        logger.exception("Phone push failed")


def paced(subject: str, tag: str, now: float | None = None) -> bool:
    """True when this recipient got a push with this tag in the last 10 s (then this one is skipped)."""
    now = time.monotonic() if now is None else now
    with _pace_lock:
        last = _paced.get((subject, tag))
        if last is not None and now - last < PACE_SECONDS:
            return True
        _paced[(subject, tag)] = now
        if len(_paced) > 5000:
            for key, at in list(_paced.items()):
                if now - at >= PACE_SECONDS:
                    del _paced[key]
        return False


def clear_pacing() -> None:
    with _pace_lock:
        _paced.clear()


# --- sending --------------------------------------------------------------------------------------------------------


def _deliver(device: Any, message: dict[str, Any]) -> bool:
    from .models import PushDevice

    sender = fcm.sender()
    if sender is None:
        return False
    result = sender.send(message)
    if result.ok:
        PushDevice.objects.filter(pk=device.pk).update(last_success_at=timezone.now())
        return True
    if result.gone:
        PushDevice.objects.filter(pk=device.pk).delete()
    else:
        logger.warning("Phone push failed: %s %s", result.status or "-", result.error or "")
    return False


def _member_sessions_ok(device: Any) -> bool:
    """The device's member session may still get pushes: valid (§4.2) and the current member notice accepted."""
    from .authentication import MemberAuthFailed, check_session
    from .consent import needs_acceptance

    session = device.session
    if session is None:
        return False
    try:
        check_session(session)
    except MemberAuthFailed:
        return False
    return not needs_acceptance(session)


def _company_ok(owner: Any) -> bool:
    from z_auth import entitlements

    return owner is not None and owner.is_active and entitlements.entitlements_for(owner).has(entitlements.TEAM_CHAT)


def _cursor() -> str:
    """The newest live event id now (core §5.4 `data.cursor`): sent after commit, so it covers this push's event."""
    try:
        from z_live import store

        with transaction.atomic():  # a savepoint: a failed read never aborts a caller's transaction
            return str(store.head())
    except Exception:  # noqa: BLE001 -- a hint for the app only
        return "0"


def _send_members(owner_id: int, member_ids: list[int], item: Item) -> int:
    from z_auth.models import User
    from z_devices.models import Member

    from .models import PushDevice

    owner = User.objects.filter(pk=owner_id).first()
    if not _company_ok(owner):
        return 0
    sent = 0
    cursor = _cursor()
    members = Member.objects.filter(pk__in=member_ids, owner_id=owner_id, is_active=True)
    for member in members:
        prefs = member_prefs(member.pk)
        if not prefs.kinds.get(item.kind, False):
            continue
        devices = [d for d in PushDevice.objects.select_related("session__owner", "session__member")
                   .filter(member=member, app="zinwe", owner_id=owner_id) if _member_sessions_ok(d)]
        if not devices or paced(f"m{member.pk}", item.tag):
            continue
        quiet = is_quiet(prefs, owner, member)
        for device in devices:
            message = fcm_message(device.fcm_token, f"m{member.pk}", item, quiet=quiet, preview=prefs.preview,
                                  cursor=cursor, ring=prefs.ring)
            sent += _deliver(device, message)
    return sent


def _owner_devices(owner_id: int) -> list[Any]:
    from .models import PushDevice

    return list(PushDevice.objects.filter(user_id=owner_id, app="zinwe_business"))


def _send_owner(owner_id: int, kind: str, ids: list[int]) -> int:
    from z_auth.models import User
    from z_devices import owner_feed

    devices = _owner_devices(owner_id)
    owner = User.objects.filter(pk=owner_id, is_active=True).first()
    if not devices or owner is None:
        return 0
    rows = owner_feed.items_for(owner, kind, ids)
    if kind == "alert":
        rows = _paced_alerts(owner_id, rows)
    items = [owner_item(row) for row in rows]
    if len(items) > MAX_AT_ONCE:
        extra = len(items) - MAX_AT_ONCE
        items = items[:MAX_AT_ONCE] + [Item(kind, "zinwe-more", f"{extra} more updates in Zinwe",
                                            "Open Zinwe to see them all.", "/app", "zinwe-more")]
    prefs = owner_prefs(owner)
    quiet = is_quiet(prefs, owner)
    subject = f"o{owner_id}"
    cursor = _cursor()
    sent = 0
    for item in items:
        if paced(subject, item.tag):
            continue
        for device in devices:
            sent += _deliver(device, fcm_message(device.fcm_token, subject, item, quiet=quiet, preview=prefs.preview,
                                                 cursor=cursor, ring=prefs.ring))
    return sent


def owner_item(row: dict[str, Any]) -> Item:
    """An owner_feed item as a phone push: same id as web push (core §5.2); approvals data-only with actions."""
    from z_devices.models import WorkLog

    kind, item_id = row["kind"], row["id"]
    tag, approval, rings, ring_kind = item_id, None, False, ""
    if kind == "chat":
        member = row.get("link", "").partition("member=")[2]
        tag = f"chat-admin-{member}" if member else item_id
    elif kind == "alert":
        rings = row.get("severity") == "critical"  # core §5.3: critical owner alerts ignore quiet hours
        ring_kind = "alert" if rings else ""
    elif kind == "approval":
        log_id = int(item_id.split("-", 1)[1])
        state = WorkLog.objects.filter(pk=log_id).values_list("state", flat=True).first()
        approval = {"type": "logout" if state == WorkLog.State.ENDED else "break", "id": log_id,
                    "actions": ["approve", "decline"]}
        ring_kind = "approval"  # V10: rings inside quiet hours when the owner chose "Requests are urgent"
    return Item(kind, item_id, row["title"], row["body"], row["link"], tag, rings=rings, approval=approval,
                ring_kind=ring_kind)


def _paced_alerts(owner_id: int, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Critical alerts always; the rest at most once per 30 minutes per owner (as web push). Inserting / moving the
    `PushSent` key is the claim, so two API workers never both send."""
    from .models import PushSent

    critical = [i for i in items if i.get("severity") == "critical"]
    if len(critical) == len(items):
        return items
    now = timezone.now()
    key = f"alert-o{owner_id}"
    claimed = PushSent.objects.filter(key=key, sent_at__lte=now - ALERT_PUSH_EVERY).update(sent_at=now)
    if not claimed:
        try:
            with transaction.atomic():
                PushSent.objects.create(key=key, sent_at=now)
            claimed = 1
        except IntegrityError:
            claimed = 0
    return items if claimed else critical


def _send_member_alerts(owner_id: int, event_ids: list[int]) -> int:
    """L40: a **critical** alert on a member's own PC (specs/v20.md V10 default: critical only)."""
    from . import member_feed

    sent = 0
    for member_id, item in member_feed.alert_items(owner_id, event_ids):
        sent += _send_members(owner_id, [member_id], item)
    return sent


def claim_once(key: str) -> bool:
    """A push that goes once only (due reminders, core §5.6): True for the first caller of this key."""
    from .models import PushSent

    try:
        with transaction.atomic():
            PushSent.objects.create(key=key[:64], sent_at=timezone.now())
        return True
    except IntegrityError:
        return False


# --- due reminders (core §5.6) --------------------------------------------------------------------------------------


@dataclass
class DueResult:
    day: int = 0
    soon: int = 0
    pruned: int = 0
    skipped: str = ""
    extra: dict[str, int] = field(default_factory=dict)

    def summary(self) -> str:
        if self.skipped:
            return self.skipped
        return f"{self.day} due-today, {self.soon} due-soon reminders; {self.pruned} old keys removed"


def send_due_reminders(now: datetime | None = None) -> DueResult:
    """The hourly `run_jobs` step: "{n} tasks due today" at the first run inside a member's working hours, and
    "Due at 16:00 · {title}" in the run during the hour before a task's due time. Each once per person (`PushSent`).
    Owners get none. Rows older than 7 days are removed.

    Sent here, one after another: `run_jobs` is its own process (off any request) that exits when its jobs are done,
    so a queue or a background thread would lose the reminders whose once-keys are already claimed."""
    from . import member_feed
    from .models import PushSent

    now = now or timezone.now()
    result = DueResult()
    result.pruned, _ = PushSent.objects.filter(sent_at__lt=now - timedelta(days=7)).delete()
    if not enabled():
        result.skipped = f"phone push off; {result.pruned} old keys removed"
        return result
    for owner_id, member_id, key, item in member_feed.due_items(now):
        if not claim_once(key):
            continue
        _safely(_send_members, owner_id, [member_id], item)
        if key.startswith("due-day-"):
            result.day += 1
        else:
            result.soon += 1
    return result
