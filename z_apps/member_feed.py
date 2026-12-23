"""
What a member's phone hears about (BE-04, contract `core.md` §5.2; DECISIONS L40). Same item shape as `owner_feed`
(`{id, title, body, link}`), built here and queued with `z_apps.push.to_members`.

Called by the `z_live.events` helpers for push-worthy events (inside the saving transaction, so a rollback sends
nothing), by `z_devices.services.decide_break` (a break / log-out ask answered), by `push.announce` for critical
alerts on the member's own PC, and by the hourly due reminders.

| Kind | What | Link (specs/v20.md §3.2) |
|---|---|---|
| `chat` | a line in their group / direct chat (not their own, not a muted chat); an admin chat line from the owner; a task thread line on a task they are on (not their own) | `/chat/g/<id>`, `/chat/admin`, `/tasks/<id>` |
| `task` | the owner gave them a task, changed its status, nudged or reopened it; due today / due soon | `/tasks/<id>`, `/tasks?view=day` |
| `approval` | their break / log-out ask was answered (not leave: DECISIONS L11) | `/work` |
| `alert` | a **critical** alert on their own PC (L40; specs/v20.md V10) | `/work/alerts` |

A `private` personal task never reaches the owner (owners get no member_feed items at all). Secret cards (NOTE-03,
v1.9) must never reach a push: the notes lane adds its "Secret card" wording here (core X-13).

`preview: false` (core §5.4): the body is blanked, and every title that carries a task name or a message subject has
a `blank_title` without it (the sender's name, "Task due at 16:00", the owner's name).

Ringing inside quiet hours (L40 "only Needs you rings", specs/v20.md V10 member default `["task_high"]`): only a
high-priority task the owner gives the member (`created`, `reassigned`, people added). Critical alerts on their own PC
and due reminders arrive quiet in quiet hours (V10 makes `alert` an opt-in ring).
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Iterable, Iterator

from django.utils import timezone

from .push import Item, short, to_members

OWNER_TASK_REASONS = {"created", "people_changed", "reassigned"}  # + every owner `action:<word>` (status, nudge…)
ADDED_REASONS = {"people_changed", "reassigned"}  # only the people who were added hear "New task from …"
OPEN_STATUSES = ("sent", "seen", "accepted", "progress", "help", "cantdo")


def _owner_name(owner: Any) -> str:
    from z_devices.work_tasks import owner_first_name

    return owner_first_name(owner)


# --- chat -----------------------------------------------------------------------------------------------------------


def chat_line(line: Any) -> None:
    """A new team chat line: everyone still in the chat (and its company) except the sender, unless muted."""
    from z_chat.models import Conversation

    if getattr(line, "system", False) or getattr(line, "deleted_at", None) is not None:
        return
    conv = line.conversation
    sender_id = getattr(line, "sender_member_id", None)
    rows = conv.people.filter(left_at__isnull=True, muted=False, member__owner_id=conv.owner_id)
    ids = [m for m in rows.values_list("member_id", flat=True) if m != sender_id]
    if not ids:
        return
    who = line.sender_member.name if sender_id else _owner_name(conv.owner)
    title = who if conv.kind == Conversation.Kind.DIRECT else f"{who} · {conv.name or 'Group'}"
    body = short(line.body) or ("Sent a file" if _has_file(line) else "New message")
    to_members(conv.owner_id, ids, Item("chat", f"chat-{conv.pk}-{line.pk}", title, body, f"/chat/g/{conv.pk}",
                                        f"chat-g{conv.pk}", blank_title=who))


def _has_file(line: Any) -> bool:
    try:
        from z_chat import files

        return files.file_of(line) is not None
    except Exception:  # noqa: BLE001 -- the wording only
        return False


def admin_line(message: Any) -> None:
    """An admin chat line from the owner to one member. Task thread lines go through `task_line` (the caller emits
    both events for them, DECISIONS L7, but the phone hears about them once)."""
    from z_devices.models import Message

    if (message.sender != Message.Sender.OWNER or not message.member_id or message.channel == Message.Channel.EMAIL
            or getattr(message, "about_task_id", None) or message.kind == Message.Kind.TASK):
        # A task card line: the task's own push (`task_changed`, reason `created`) says it.
        return
    owner = _owner_name(message.owner)
    title = (message.title or "").strip() or owner
    body = short(message.body) or short(message.title) or "New message"
    to_members(message.owner_id, [message.member_id],
               Item("chat", f"admin-{message.pk}", short(title, 80), body, "/chat/admin", "chat-admin",
                    blank_title=owner))


def task_line(message: Any) -> None:
    """A line in a task's thread: every person on the task except its writer (core §5.2 "task thread lines")."""
    from z_devices.models import Message
    from z_live.events import task_people_ids

    task = message.about_task
    writer = message.member_id if message.sender == Message.Sender.MEMBER else None
    ids = [i for i in task_people_ids(task) if i != writer]
    if not ids:
        return
    who = message.member.name if writer and message.member else _owner_name(task.owner)
    to_members(task.owner_id, ids, Item("chat", f"taskline-{message.pk}", f"{who} · {short(task.title, 60)}",
                                        short(message.body) or "New message", f"/tasks/{task.pk}", f"task-{task.pk}",
                                        blank_title=who))


# --- tasks ----------------------------------------------------------------------------------------------------------


def task_changed(task: Any, reason: str, actor: Any, added: Iterable[int] | None = None) -> None:
    """`task.upsert` by the owner: given to them, status changed, nudged, reopened (core §5.2). A member's own change,
    an edit, a due move, a file and an undo send nothing (D1: an undo never pushes).

    `people_changed` / `reassigned` reach only the people who were added (`added`; for a reassign without it, the new
    person the task's newest `reassigned` activity names): the others already had the task. Only a high-priority task
    given to someone rings in quiet hours (V10 `task_high`)."""
    from z_live.events import task_people_ids

    kind = actor.get("kind") if isinstance(actor, dict) else getattr(actor, "kind", "")
    if kind != "owner" or reason == "undone":
        return
    if reason not in OWNER_TASK_REASONS and not reason.startswith("action:"):
        return
    if reason.startswith("action:undo"):
        return
    ids = task_people_ids(task)
    if reason in ADDED_REASONS:
        wanted = set(_added(task, reason) if added is None else (int(i) for i in added if i))
        ids = [i for i in ids if i in wanted]
    if not ids:
        return
    owner = _owner_name(task.owner)
    word = reason.partition(":")[2]
    if reason in OWNER_TASK_REASONS:
        title = f"New task from {owner}"
    elif word in ("reopen", "reopened"):
        title = f"{owner} reopened a task"
    elif word in ("nudge", "nudged"):
        title = f"{owner} nudged you about a task"
    elif word in ("approve", "approved"):
        title = f"{owner} approved a task"
    elif word in ("cancel", "cancelled"):
        title = f"{owner} cancelled a task"
    else:
        title = f"{owner} updated a task"
    given = reason in OWNER_TASK_REASONS
    rings = given and getattr(task, "priority", "") == "high"
    to_members(task.owner_id, ids, Item("task", f"taskev-{task.pk}-{getattr(task, 'rev', 0)}", title,
                                        short(task.title), f"/tasks/{task.pk}", f"task-{task.pk}", rings=rings,
                                        ring_kind="task_high" if rings else ""))


def _added(task: Any, reason: str) -> list[int]:
    """Who a reassign gave the task to: the member on its newest `reassigned` activity (`work_tasks.reassign` logs
    the new person there). Nothing is known for `people_changed` without `added`: nobody is told rather than all."""
    from z_devices.models import TaskActivity

    if reason != "reassigned":
        return []
    member_id = (TaskActivity.objects.filter(task_id=task.pk, action="reassigned", member__isnull=False)
                 .order_by("-at", "-id").values_list("member_id", flat=True).first())
    return [member_id] if member_id else []


# --- approvals answered -----------------------------------------------------------------------------------------------


def approval_answered(log: Any) -> None:
    """Their break / log-out ask was answered (core §5.2 member `approval`; not leave, DECISIONS L11)."""
    from z_devices.models import WorkLog

    if not log.member_id or log.approval not in (WorkLog.Approval.APPROVED, WorkLog.Approval.DENIED):
        return
    what = "break" if log.state == WorkLog.State.ON_BREAK else "log-out"
    approved = log.approval == WorkLog.Approval.APPROVED
    owner = _owner_name(log.owner)
    title = f"Your {what} was approved" if approved else f"{owner} would like a word about your {what}"
    body = short(log.decision_note) or ("Approved by " + owner if approved else "You can reply in Zinwe.")
    to_members(log.owner_id, [log.member_id], Item("approval", f"answer-{log.pk}", title, body, "/work",
                                                   f"approval-{log.pk}", blank="Your request was answered"))


# --- alerts on their own PC (L40) -------------------------------------------------------------------------------------


def alert_items(owner_id: int, event_ids: Iterable[int]) -> Iterator[tuple[int, Item]]:
    """(member id, item) for each critical alert on a member's own PC, inside the plan's module gates, confirmations
    left out (as `owner_feed._alert_rows`). Never the owner's notes (specs/v20.md V10)."""
    from z_auth.entitlements import entitlements_for
    from z_auth.models import User
    from z_devices.events import build_title
    from z_devices.models import DeviceEvent
    from z_devices.services import _locked_kinds, confirmation_q, since_member_q

    owner = User.objects.filter(pk=owner_id).first()
    if owner is None:
        return
    rows = (DeviceEvent.objects.filter(pk__in=list(event_ids), device__owner_id=owner_id, severity="critical",
                                       device__member__isnull=False, device__is_revoked=False)
            .filter(since_member_q())  # an event from before the PC joined this member is not theirs (finding 15)
            .exclude(_locked_kinds("type", entitlements_for(owner))).exclude(confirmation_q())
            .select_related("device").order_by("received_at"))
    for event in rows:
        if event.device.consent_state == event.device.CONSENT_DECLINED:
            continue  # nothing is collected on a PC whose member declined (as W1 `alerts`)
        # Inside quiet hours it rings only when the member put `alert` in `quiet.ring` (V10; default `["task_high"]`).
        yield event.device.member_id, Item(
            "alert", f"alert-{event.pk}", f"Critical alert on {event.device.hostname}",
            short(build_title(event.type, event.data, event.device.hostname)), "/work/alerts",
            f"alert-{event.pk}", ring_kind="alert")


# --- due reminders (core §5.6) ------------------------------------------------------------------------------------------


def _no_time(local: datetime) -> bool:
    """A due without a time: stored as 23:59 (v1.7 `due_at` rule, tasks §4.1) or 00:00 (older clients)."""
    return (local.hour, local.minute) in ((23, 59), (0, 0))


def due_items(now: datetime) -> Iterator[tuple[int, int, str, Item]]:
    """(owner id, member id, once-key, item) for this run: "due today" inside working hours, "due soon" an hour
    before a due time. Open assigned tasks the member is on and has not finished (personal tasks are `Task` rows from
    v1.7 migration C and count the same way)."""
    from z_auth.models import User
    from z_devices.models import Member, Task, TaskPerson
    from z_devices.work_time import work_zone

    from .push import in_work_hours

    tz = work_zone(None)
    today = timezone.localtime(now, tz).date()
    start = timezone.make_aware(datetime.combine(today, datetime.min.time()), tz)
    tasks = (Task.objects.filter(due_at__gte=start, due_at__lt=start + timedelta(days=1), status__in=OPEN_STATUSES,
                                 owner__is_active=True)
             .select_related("owner"))
    per_member: dict[int, list[Any]] = {}
    owners: dict[int, Any] = {}
    for task in tasks:
        people = list(TaskPerson.objects.filter(task=task).values_list("member_id", "done_at"))
        ids = [m for m, done in people if done is None] if people else [task.member_id]
        for member_id in ids:
            per_member.setdefault(member_id, []).append(task)
        owners[task.owner_id] = task.owner
    if not per_member:
        return
    members = {m.pk: m for m in Member.objects.filter(pk__in=list(per_member), is_active=True)}
    for member_id, mine in per_member.items():
        member = members.get(member_id)
        if member is None:
            continue
        mine = [t for t in mine if t.owner_id == member.owner_id]  # a member moved by staff (L53)
        if not mine:
            continue
        owner = owners.get(member.owner_id) or User.objects.get(pk=member.owner_id)
        if in_work_hours(owner, member, now):
            n = len(mine)
            yield member.owner_id, member_id, f"due-day-{member_id}-{today.isoformat()}", Item(
                "task", f"due-day-{member_id}-{today.isoformat()}",
                f"{n} task{'s' if n != 1 else ''} due today", short(", ".join(t.title for t in mine[:3])),
                "/tasks?view=day", "due-day", blank="Open Zinwe to see them")
        for task in mine:
            local = timezone.localtime(task.due_at, tz)
            if _no_time(local) or not (now < task.due_at <= now + timedelta(hours=1)):
                continue
            # A reminder, not a task given to them: quiet inside quiet hours (V10 `task_high` is the owner giving it).
            yield member.owner_id, member_id, f"due-{task.pk}-{member_id}-{today.isoformat()}", Item(
                "task", f"due-{task.pk}-{member_id}", f"Due at {local:%H:%M} · {short(task.title, 60)}",
                short(task.title), f"/tasks/{task.pk}", f"task-{task.pk}",
                blank_title=f"Task due at {local:%H:%M}")
