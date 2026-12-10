"""
v1.6 TASK-03: server undo of a task's status move (contract _v2/contracts/tasks.md section 6.2, frozen for v1.6).

- Undoable: the member's done / finish (and the tick that settles a task, which logs "done"); the owner's approve,
  reopen and cancel. The activity row of the action gets `undo_until` (at + 5 min) and the `before` / `after`
  snapshots of what it changed.
- Only the same person may undo it (the owner for owner rows, the same member, from any device, for member rows),
  only until `undo_until` (server clock; no background job, the lock is a time check), and only while everything the
  action changed is still as the action left it (`after` equals the current values).
- Undo restores `before`, sets `undone_at`, logs "undone" (note = the word undone) and saves the task (rev +1).
- Undo of an approve that made the next repeat copy deletes that copy, if nobody has touched it yet.

Snapshot keys: task `status, status_changed_at, status_changed_by, help_note, cantdo_note, reopen_note`; each person
(key = member id) `seen_at, started_at, done_at, flag, flag_note`; each step (key = step id) `done, done_by_id,
done_at`; `repeat_copy_id`. Times are ISO strings (UTC).
Any-mode take (DECISIONS L15): only when the action's `_take` ran (a "took" row logged by the same action), the
snapshots also carry the task's `member_id`, each person's `position` and each step's `owner_id` (additive keys), so the
undo puts the taken-off people back where they were, with their steps, and the task's first person (and its message
card) as before.

The old reopen paths (DECISIONS L14): a 1.3-1.5 agent's `start` / `untick` on a review task works inside the 5-min
window of the member's own done / finished, or of the done that settled the task (a teammate's included), as it did
before 1.6. Those rows are then marked undone.

Known limits (DECISIONS L16, accepted):
- An undo restores the task's status even when another person started working after the action (e.g. A's finish took
  an accepted task to progress, B started, A undoes: status is accepted again). B's next action puts it right.
- The to-do 5-min lock (member_todos.py) compares the PC's `updated_at` with `done_at`: the PC's clock, last write wins.
- The old reopen path keeps its old rules inside the window (no `after` check: it reopens even if something changed
  since). When it reopens on a teammate's settle, that teammate's own Undo then answers as a repeat (nothing changes).
- Mixed PCs (int16 review): a member who also runs a 1.3-1.5 agent on another PC may see a 1.6 to-do undo reverted:
  the old agent's merge keeps a done to-do done when the reopened copy arrives and pushes "done" back with a later
  stamp (last write wins). Old agents always treated done as final, so nothing regresses for them; update every PC of
  a member to 1.6.

Kept out of work_tasks.py so that module's diff stays small; work_tasks imports this module, this one imports
work_tasks lazily (inside the functions).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone as dt_timezone
from typing import Any, Iterable

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import Member, Task, TaskActivity, TaskPerson, TaskStep

UNDO_WINDOW = timedelta(minutes=5)
UNDOABLE = {"done", "finished", "approved", "reopened", "cancelled"}
# A member's old reopen paths (start / untick on a review task) are open only inside the window of these.
MEMBER_FINISH = ("done", "finished")

TASK_KEYS = ("status", "status_changed_at", "status_changed_by", "help_note", "cantdo_note", "reopen_note")
PERSON_KEYS = ("seen_at", "started_at", "done_at", "flag", "flag_note")
STEP_KEYS = ("done", "done_by_id", "done_at")
_TIME_KEYS = {"status_changed_at", "seen_at", "started_at", "done_at"}
# L15: added only when the action's any-mode take ran.
TAKE_TASK_KEYS = ("member_id",)
TAKE_PERSON_KEYS = ("position",)
TAKE_STEP_KEYS = ("owner_id",)


class UndoRefused(Exception):
    """An undo that can't be done: a 409 {code, detail, task}. Codes: nothing_to_undo, undo_not_yours, undo_locked,
    undo_conflict."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


# --- Snapshots -------------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.astimezone(dt_timezone.utc).isoformat()


def _value(key: str, value: Any) -> Any:
    return _iso(value) if key in _TIME_KEYS else value


def _parse(key: str, value: Any) -> Any:
    return parse_datetime(value) if key in _TIME_KEYS and value else value


def snapshot(task: Task, people: Iterable[TaskPerson], steps: Iterable[TaskStep],
             repeat_copy_id: int | None = None, take: bool = False) -> dict[str, Any]:
    """The state an undoable action may change (JSON-safe). `take`: + the any-mode take keys (L15)."""
    task_keys = TASK_KEYS + TAKE_TASK_KEYS if take else TASK_KEYS
    person_keys = PERSON_KEYS + TAKE_PERSON_KEYS if take else PERSON_KEYS
    step_keys = STEP_KEYS + TAKE_STEP_KEYS if take else STEP_KEYS
    return {
        "task": {k: _value(k, getattr(task, k)) for k in task_keys},
        "people": {str(p.member_id): {k: _value(k, getattr(p, k)) for k in person_keys} for p in people},
        "steps": {str(s.pk): {k: _value(k, getattr(s, k)) for k in step_keys} for s in steps},
        "repeat_copy_id": repeat_copy_id,
    }


def without_take(snap: dict[str, Any]) -> dict[str, Any]:
    """The snapshot minus the any-mode take keys (the action took nothing: the v1.6 snapshot as it was)."""
    return {
        "task": {k: v for k, v in snap["task"].items() if k not in TAKE_TASK_KEYS},
        "people": {key: {k: v for k, v in f.items() if k not in TAKE_PERSON_KEYS} for key, f in snap["people"].items()},
        "steps": {key: {k: v for k, v in f.items() if k not in TAKE_STEP_KEYS} for key, f in snap["steps"].items()},
        "repeat_copy_id": snap.get("repeat_copy_id"),
    }


def current(task_id: int, repeat_copy_id: int | None = None) -> dict[str, Any]:
    """
    The snapshot of the task as the database has it now, take keys included: `changed` keeps only the keys `before`
    has, and `_matches` checks only the keys `after` has.
    """
    task = Task.objects.get(pk=task_id)
    return snapshot(task, TaskPerson.objects.filter(task_id=task_id), TaskStep.objects.filter(task_id=task_id),
                    repeat_copy_id, take=True)


def last_activity_id(task: Task) -> int:
    """The newest activity id on the task (0 when none): what an action logs after this is newer."""
    return TaskActivity.objects.filter(task=task).order_by("-id").values_list("id", flat=True).first() or 0


def mark_undoable(task: Task, since_id: int, by: str, member: Member | None, before: dict[str, Any],
                  now: datetime | None = None, repeat_copy_id: int | None = None) -> TaskActivity | None:
    """
    After an action: among the activity rows newer than `since_id` on this task by this actor, the newest one whose
    action is undoable gets `undo_until = at + 5 min`, `before` and `after`. One row only (None when there is none).
    `before` may carry the any-mode take keys; they are kept only when this action's `_take` ran (L15).
    """
    rows = TaskActivity.objects.filter(task=task, pk__gt=since_id, by=by, action__in=UNDOABLE)
    rows = rows.filter(member=member) if member is not None else rows.filter(member__isnull=True)
    row = rows.order_by("-id").first()
    if row is None:
        return None
    if not TaskActivity.objects.filter(task=task, pk__gt=since_id, action="took").exists():
        before = without_take(before)
    row.undo_until = row.at + UNDO_WINDOW
    row.before, row.after = changed(before, current(task.pk, repeat_copy_id))
    row.save(update_fields=["undo_until", "before", "after"])
    return row


def changed(before: dict[str, Any], after: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Only what the action changed, the same keys on both sides: the undo restores just these and checks just these, so
    anything else that happened since (someone else's seen, a nudge, a chat line) neither blocks nor is undone.
    A person the action took off the task (any-mode take) keeps all their keys in `before` (the undo puts them back).
    The task's `status` is always kept, changed or not: a status move since (someone else's done settling the task,
    the owner's approve) blocks the undo of a member's own finish.
    """
    b: dict[str, Any] = {"task": {}, "people": {}, "steps": {}, "repeat_copy_id": None}
    a: dict[str, Any] = {"task": {}, "people": {}, "steps": {}, "repeat_copy_id": after.get("repeat_copy_id")}
    for k, v in before["task"].items():
        if k == "status" or after["task"].get(k) != v:
            b["task"][k], a["task"][k] = v, after["task"].get(k)
    for part in ("people", "steps"):
        for key, fields in before[part].items():
            now_ = after[part].get(key)
            if now_ is None:
                b[part][key] = dict(fields)
                continue
            diff = [k for k, v in fields.items() if now_.get(k) != v]
            if diff:
                b[part][key] = {k: fields[k] for k in diff}
                a[part][key] = {k: now_.get(k) for k in diff}
    return b, a


# --- Who / which row ---------------------------------------------------------------------------


def _is_callers(row: TaskActivity, by: str, member: Member | None) -> bool:
    if row.by != by:
        return False
    if by == Task.By.MEMBER:
        return member is not None and row.member_id == member.pk
    return True


def _pick(task: Task, by: str, member: Member | None, undo_of: int | None) -> TaskActivity:
    if undo_of is not None:
        row = TaskActivity.objects.filter(pk=undo_of, task=task).select_related("member").first()
        if row is None:
            raise UndoRefused("nothing_to_undo", "There is nothing to undo.")
        return row
    rows = TaskActivity.objects.filter(task=task, by=by, undo_until__isnull=False)
    rows = rows.filter(member=member) if by == Task.By.MEMBER else rows
    row = rows.order_by("-id").first()
    if row is None:
        raise UndoRefused("nothing_to_undo", "There is nothing to undo.")
    return row


def _changed_by(task: Task, row: TaskActivity, by: str, member: Member | None) -> str:
    """Who changed the task after `row`: the newest later activity by someone else, for the conflict sentence."""
    from .work_tasks import first_name, owner_first_name

    for later in TaskActivity.objects.filter(task=task, pk__gt=row.pk).select_related("member").order_by("-id"):
        if _is_callers(later, by, member):
            continue
        if later.by == Task.By.OWNER:
            return owner_first_name(task.owner)
        if later.member is not None:
            return first_name(later.member.name)
    return ""


def _matches(after: dict[str, Any], now_: dict[str, Any]) -> bool:
    """Every key the action left in `after` still has that value."""
    for k, v in (after.get("task") or {}).items():
        if now_["task"].get(k) != v:
            return False
    for part in ("people", "steps"):
        have = now_[part]
        for key, fields in (after.get(part) or {}).items():
            if key not in have:
                return False
            for k, v in fields.items():
                if have[key].get(k) != v:
                    return False
    return True


# --- Undo --------------------------------------------------------------------------------------


def undo(task: Task, by: str, member: Member | None, undo_of: int | None = None,
         now: datetime | None = None) -> TaskActivity:
    """
    POST tasks/<id>/action/ {action: "undo", undo_of?}. `task` is locked by the caller (select_for_update, atomic).
    Returns the activity undone (already undone: the same row, nothing changes). Raises UndoRefused.
    """
    from .work_tasks import _log, owner_first_name

    now = now or timezone.now()
    row = _pick(task, by, member, undo_of)
    if not _is_callers(row, by, member):
        raise UndoRefused("undo_not_yours", "Only the person who did this can undo it.")
    if row.undo_until is None:
        raise UndoRefused("nothing_to_undo", "There is nothing to undo.")
    if row.undone_at is not None:
        return row  # a repeat (the app's outbox may send it twice): nothing changes
    if now > row.undo_until:
        if by == Task.By.MEMBER and task.kind == Task.Kind.PERSONAL:
            raise UndoRefused("undo_locked", "This task is done and locked.")  # v1.7: nobody reopens an own task
        if by == Task.By.MEMBER:
            raise UndoRefused("undo_locked", f"This task is locked. Ask {owner_first_name(task.owner)} to reopen it.")
        raise UndoRefused("undo_locked", "Too late to undo. Use Reopen.")
    after = row.after or {}
    if not _matches(after, current(task.pk)):
        who = _changed_by(task, row, by, member)
        raise UndoRefused("undo_conflict", f"{who} has already changed it." if who else "It has already changed.")
    copy_id = after.get("repeat_copy_id")
    if copy_id:
        _delete_repeat_copy(copy_id)
    _restore(task, row.before or {})
    row.undone_at = now
    row.save(update_fields=["undone_at"])
    _log(task, by, "undone", row.action, at=now, member=member)
    task.save()
    from .work_tasks import flush_card_move

    flush_card_move(task)
    return row


def _delete_repeat_copy(copy_id: int) -> None:
    """The next copy an approve made: deleted when nobody has touched it (status sent, only "created" logged)."""
    copy = Task.objects.select_for_update().filter(pk=copy_id).first()
    if copy is None:
        return
    from .models import Message

    untouched = (
        copy.status == Task.Status.SENT
        and not copy.activity.exclude(action="created").exists()
        and not Message.objects.filter(about_task=copy).exists()  # a chat line in the copy's thread counts as started
    )
    if not untouched:
        raise UndoRefused("undo_conflict", "The next copy has already started.")
    from z_chat.models import ChatMessage

    from . import task_gone
    from .models import TaskRemoval

    # L22 b: the copy is hard-deleted, so the owner's and its people's `changed_since` syncs get a removal tombstone.
    people = list(TaskPerson.objects.filter(task=copy).values_list("member_id", flat=True))
    task_gone.record(copy, people, TaskRemoval.Reason.DELETED, owner_too=True)
    from z_live import events, publish

    # v1.7 (K5): the copy's card line in its group went out as `chat.message.new`; it is hard-deleted here, so its
    # chat's people get `chat.message.deleted` (which also blanks it in earlier outbox rows), inside this transaction.
    now = timezone.now()
    for line in ChatMessage.objects.filter(task=copy).select_related("conversation__owner"):
        line.deleted_at = now
        events.chat_line_deleted(line)
    ChatMessage.objects.filter(task=copy).delete()
    message_id = copy.message_id
    card = Message.objects.filter(pk=message_id).select_related("owner", "member").first() if message_id else None
    if card is not None:
        # The admin card line goes too: `admin_chat.message.deleted` (core C45, DECISIONS L70) to the owner + its
        # member, written before the rows go (its guard reads the line), and its title never stays in the outbox.
        events.admin_line_deleted(card)
    copy.delete()
    if message_id:
        Message.objects.filter(pk=message_id).delete()
        publish.scrub_admin_line(message_id)


def _restore(task: Task, before: dict[str, Any]) -> None:
    for k, v in (before.get("task") or {}).items():
        setattr(task, k, _parse(k, v))
    if "member_id" in (before.get("task") or {}) and task.message_id:  # L15: the take moved the message card too
        from .models import Message
        from .work_tasks import card_moves_from

        card_member = Message.objects.filter(pk=task.message_id).values_list("member_id", flat=True).first()
        Message.objects.filter(pk=task.message_id).update(member_id=task.member_id)
        if card_member != task.member_id:  # core C45: the card leaves the taker's chat, back to the restored member
            card_moves_from(task, card_member)  # sent by `undo` once the task is saved (finding be-int17 #3)
    people = {str(p.member_id): p for p in TaskPerson.objects.filter(task=task)}
    position = max((p.position for p in people.values()), default=-1)
    for key, fields in (before.get("people") or {}).items():
        person = people.get(key)
        if person is None:  # taken off by an any-mode take in the same action: put them back
            if not Member.objects.filter(pk=int(key), owner_id=task.owner_id, is_active=True).exists():
                raise UndoRefused("undo_conflict", "A person on this task is no longer on the team.")
            position += 1
            person = TaskPerson(task=task, member_id=int(key), position=position)
        for k, v in fields.items():
            setattr(person, k, _parse(k, v))
        person.save()
    steps = {str(s.pk): s for s in TaskStep.objects.filter(task=task)}
    for key, fields in (before.get("steps") or {}).items():
        step = steps.get(key)
        if step is None:
            continue
        for k, v in fields.items():
            setattr(step, k, _parse(k, v))
        step.save(update_fields=list(fields))  # STEP_KEYS, + owner_id after an any-mode take


# --- The member's old reopen paths (start / untick on review) -----------------------------------


def open_finish(task: Task, member: Member, now: datetime | None = None) -> TaskActivity | None:
    """This member's done / finished on this task that is still inside its window and not undone (else None)."""
    now = now or timezone.now()
    return (
        TaskActivity.objects.filter(
            task=task, by=Task.By.MEMBER, member=member, action__in=MEMBER_FINISH,
            undo_until__gte=now, undone_at__isnull=True,
        ).order_by("-id").first()
    )


def open_settle(task: Task, now: datetime | None = None) -> TaskActivity | None:
    """
    The done that settled this review task (the newest member done / finished on it, whoever logged it), when it is
    still inside its window and not undone (else None). DECISIONS L14: a teammate's settle opens the old paths too.
    """
    now = now or timezone.now()
    row = TaskActivity.objects.filter(task=task, by=Task.By.MEMBER, action__in=MEMBER_FINISH).order_by("-id").first()
    if row is None or row.undone_at is not None or row.undo_until is None or row.undo_until < now:
        return None
    return row


def reopen_rows(task: Task, member: Member, now: datetime | None = None) -> list[TaskActivity]:
    """
    What lets a member's old reopen path (start / untick on review) through: their own open done / finished and the
    open settling done (one row when they are the same). Empty: locked.
    """
    rows = [r for r in (open_finish(task, member, now), open_settle(task, now)) if r is not None]
    return rows[:1] if len(rows) == 2 and rows[0].pk == rows[1].pk else rows


# --- my_undo (Task JSON) --------------------------------------------------------------------------


def my_undo(task: Task, viewer_member_id: int | None, now: datetime | None = None) -> dict[str, Any] | None:
    """
    The caller's newest undoable activity on this task that is not undone and not past its window (viewer None = the
    owner), from the prefetched activity (no query): {activity_id, action, until, seconds_left}, else None.
    """
    now = now or timezone.now()
    best: TaskActivity | None = None
    for a in task.activity.all():
        if a.undo_until is None or a.undone_at is not None or a.undo_until <= now:
            continue
        if viewer_member_id is None:
            if a.by != Task.By.OWNER:
                continue
        elif a.by != Task.By.MEMBER or a.member_id != viewer_member_id:
            continue
        if best is None or a.pk > best.pk:
            best = a
    if best is None:
        return None
    from rest_framework.fields import DateTimeField

    return {
        "activity_id": best.pk,
        "action": best.action,
        "until": DateTimeField().to_representation(best.undo_until),
        "seconds_left": max(0, int((best.undo_until - now).total_seconds())),
    }
