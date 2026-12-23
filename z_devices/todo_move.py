"""
TASK-06 (v1.7, be-tasks D4): a member's to-dos live in `Task(kind=personal)`. Contract _v2/contracts/tasks.md 6.4,
9.1 (migration C and the rolling-deploy items 1-5), 9.2, 9.4 T3/T4; DECISIONS D3.

Two jobs share the rules here:

1. The move (`move_todos`): every `MemberTodo` row becomes a personal task. Called by migration C
   (`0035_tasks_v17_data`, historical models) and again by the post-switch deploy step `manage.py move_todos`
   (real models). It is idempotent and safe to run any number of times:
   - a row without `moved_to` MERGES into a personal task that already has the same (`member`, `client_id`) (X-16: an
     old agent's PUT reached the new process between the restart and this step; that task keeps its `visibility`),
     else it makes a new one with `visibility = owner_can_read` (D3: it existed under "the owner can read it");
   - a row with `moved_to` whose `updated_at` (the member's clock) is newer than the task's `client_updated_at` is
     applied again (the old process edited it during the deploy window);
   - both use the to-do rules: last write wins by the member's clock, a delete wins over an edit of the same age or
     older, a delete erases the member's words, a done older than the 5-minute window stays done;
   - `Message` lines with `about_todo` set and `about_task` empty get `about_task` = the moved task (`about_todo` is
     kept, contract 9.1 C part 3), never a `private` one (X-16 merge; contract 6.4 X-23, 8; DECISIONS L7). The task's
     thread changed, so its `rev` goes up and it joins `changed_ids` (F-16, as `work_tasks.chat_changed`);
   - a personal task left with a v1.6 status (`review`, `approved`, `cancelled`, `help`...: a v1.6 process lists
     moved to-dos as assigned tasks in the deploy window and may act on them) gets back a to-do status: `done` from
     `review` / `approved`, else `progress` when a step is ticked, else `todo` (contract 9.2; review finding 5);
   - a row whose (`member`, `client_id`) belongs to an ASSIGNED task is left unmoved and counted as `skipped`, so the
     deploy step shows it (the one way a to-do could vanish silently);
   - the due pair (`due_date` / `due_time`) is derived from `due_at` where it doesn't belong to it (part 1; X-19 after
     the switch, for rows an older process wrote in the window).
2. The legacy to-do path of old Windows agents (`PUT/DELETE /api/devices/todos/<client_id>/`, `member_todos.py`)
   applies the same `apply_*` functions to the personal task, so both paths agree byte for byte.

Clock note (review finding 2): a moved row is applied again when its raw `updated_at` is newer than the task's
`client_updated_at`, while `apply_save` stores `when(updated_at)`, clamped to the move's now + FUTURE_SLACK. A row dated
beyond that would be applied again on every run (each run's clamp is a later "now"). The v1.6 process clamps the same
way when it writes the row, so a stored `updated_at` is at most its own now + 1 day: only a clock skew of more than a day
between the two processes reaches it, and then each run re-writes the same words with a new `rev`. Comparing
`when(...)` would not help (the clamp moves with each run's now), so it is left as is.

Model classes are passed in (`Models`), never imported at the top, so migration C uses the historical models (9.4 T3):
nothing here calls a model method, writes go through querysets, and `rev` is bumped explicitly (F-16), because a
historical `Task` has no custom `save()`.

Live events (be-tasks D7, contract 9.1 item 3): run after the switch (`manage.py move_todos`, real models), the move
sends `task.upsert` (reason `moved`) for each task it made or changed, inside the transaction of that change: a moved
or merged row, a re-applied row, a status reset, relinked chat lines. `MoveResult.changed_ids` lists them all. A
task that is deleted after the change (a re-applied or merged delete from the deploy window) gets `task.removed`
(reason `deleted`) instead, as the personal-task delete sends; one made already deleted sends nothing (review
finding 1).
Migration C emits nothing (no v1.7 client is connected yet): since DECISIONS L61 it runs its own FROZEN copy of this
module (`migrations/_todo_move_0035.py`), so later edits here never change what 0035 does.

Files on tasks (be-tasks D5, L61): a file added to a moved task since the switch is work the reverse would lose, so
`used_since_move` counts it too.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from . import task_due

# The to-do rules (member_todos.py before v1.7), unchanged.
UNDO_WINDOW = timedelta(minutes=5)
FUTURE_SLACK = timedelta(days=1)
MAX_STEPS = 50

PERSONAL = "personal"
OWNER_CAN_READ = "owner_can_read"
PRIVATE = "private"
BY_MEMBER = "member"
VIA_WINDOWS = "windows"
TODO, PROGRESS, DONE = "todo", "progress", "done"
BATCH = 500


@dataclass
class Models:
    """The model classes the move works on: real ones, or a migration's historical ones (`apps.get_model`)."""

    Task: Any
    TaskPerson: Any
    TaskStep: Any
    TaskActivity: Any
    MemberTodo: Any
    Message: Any
    ChatFile: Any = None  # z_chat (files on tasks, D5); None = no file check

    @classmethod
    def real(cls) -> "Models":
        from z_chat.models import ChatFile

        from .models import MemberTodo, Message, Task, TaskActivity, TaskPerson, TaskStep

        return cls(Task, TaskPerson, TaskStep, TaskActivity, MemberTodo, Message, ChatFile)

    @classmethod
    def historical(cls, apps: Any) -> "Models":
        def get(name: str) -> Any:
            return apps.get_model("z_devices", name)

        try:
            chat_file = apps.get_model("z_chat", "ChatFile")
        except LookupError:
            chat_file = None
        return cls(get("Task"), get("TaskPerson"), get("TaskStep"), get("TaskActivity"), get("MemberTodo"),
                   get("Message"), chat_file)

    @property
    def is_real(self) -> bool:
        from .models import Task

        return self.Task is Task


def _moved(M: Models, task_ids: list[int], live: bool, quiet: Iterable[int] = ()) -> None:
    """D7: the live event for each task the move made or changed, inside the caller's transaction (real models only):
    `task.upsert` (reason `moved`), or `task.removed` (reason `deleted`) for a task that is deleted now (a re-applied
    or merged delete from the deploy window; review finding 1). `quiet`: tasks no client has seen (made already
    deleted from a deleted to-do row): nothing is sent for them."""
    if not live or not task_ids or not M.is_real:
        return
    from . import task_events

    task_events.moved(task_ids, quiet=quiet)


@dataclass
class Content:
    """What an old agent says a to-do is: the PUT body, or a `MemberTodo` row's columns."""

    title: str
    due_date: date | None
    steps: list[dict[str, Any]]
    done: bool


def when(at: datetime, now: datetime | None = None) -> datetime:
    """A PC whose clock runs far ahead can't win for ever: a time beyond FUTURE_SLACK counts as now."""
    now = now or timezone.now()
    return now if at > now + FUTURE_SLACK else at


def content_of(row: Any) -> Content:
    steps = [s for s in (row.steps or []) if isinstance(s, dict)]
    return Content(row.title or "", row.due_date, steps, row.status == "done")


# --- Reading a personal task the way an old agent knows a to-do -----------------------------------------------


def done_at_of(M: Models, task: Any) -> datetime | None:
    """When the to-do became done (the member's `TaskPerson.done_at`, else the status time); None when not done."""
    if task.status != DONE:
        return None
    person = M.TaskPerson.objects.filter(task_id=task.pk, member_id=task.member_id).first()
    return (person.done_at if person is not None else None) or task.status_changed_at


# --- Applying a to-do write to a personal task ----------------------------------------------------------------


@dataclass
class Applied:
    """What `apply_save` / `apply_delete` changed (nothing = `changed` False)."""

    changed: bool = False
    status_from: str = ""
    status_to: str = ""


def _set_steps(M: Models, task: Any, steps: list[dict[str, Any]], member_id: int, at: datetime) -> bool:
    """
    The to-do's steps replace the checklist. A step is matched by title (first unused one with that title), so its
    tick, who ticked it and when are kept (contract 9.2). True when the checklist changed.
    """
    existing = list(M.TaskStep.objects.filter(task_id=task.pk).order_by("position", "id"))
    used: set[int] = set()
    keep: list[tuple[Any, str, bool, int]] = []
    for item in steps[:MAX_STEPS]:
        title = str(item.get("title") or "").strip()[:200]
        if not title:
            continue
        done = bool(item.get("done"))
        step = next((s for s in existing if s.title == title and s.pk not in used), None)
        if step is not None:
            used.add(step.pk)
        keep.append((step, title, done, len(keep)))
    changed = False
    gone = [s.pk for s in existing if s.pk not in used]
    if gone:
        M.TaskStep.objects.filter(pk__in=gone).delete()
        changed = True
    for step, title, done, position in keep:
        if step is None:
            M.TaskStep.objects.create(task_id=task.pk, title=title, done=done, position=position,
                                      done_by_id=member_id if done else None, done_at=at if done else None)
            changed = True
            continue
        fields: dict[str, Any] = {}
        if step.position != position:
            fields["position"] = position
        if step.done != done:
            fields.update(done=done, done_by_id=member_id if done else None, done_at=at if done else None)
        if fields:
            M.TaskStep.objects.filter(pk=step.pk).update(**fields)
            changed = True
    return changed


def _due_fields(task: Any, due_date: date | None, owner: Any = None) -> dict[str, Any]:
    """A to-do knows a day only: the same day keeps the task's time (a phone may have set one), a new day has none."""
    due_time = task.due_time if (due_date is not None and due_date == task.due_date) else None
    return {"due_date": due_date, "due_time": due_time if due_date is not None else None,
            "due_at": task_due.compose(due_date, due_time, owner)}


def _person(M: Models, task: Any) -> Any:
    person = M.TaskPerson.objects.filter(task_id=task.pk, member_id=task.member_id).first()
    if person is None:
        person = M.TaskPerson.objects.create(task_id=task.pk, member_id=task.member_id, position=0,
                                             seen_at=task.created_at)
    return person


def _stop_files(M: Models, task: Any, deleted_at: datetime, was_deleted: datetime | None = None) -> None:
    """
    A deleted personal task's files stop being shared (contract 6.6). `stopped_at` is the delete's own time (the
    task's `deleted_at`), so an edit that brings the task back (an old agent's Undo sends a newer PUT) shares exactly
    those files again (`_restore_files`, review finding 10). A newer delete of an already deleted task moves the stamp
    of the files the earlier delete stopped along with `deleted_at`. The preview goes (as `files.stop`).
    v1.8 Z5 (as `task_service._stop_files`): `state_at` = the delete's time and `stopped_by` = "sender".
    """
    if M.ChatFile is None:
        return
    files = M.ChatFile.objects.filter(task_id=task.pk)
    if was_deleted is not None:
        files.filter(stopped_at=was_deleted).update(stopped_at=deleted_at, state_at=deleted_at)
    files.filter(stopped_at__isnull=True).update(stopped_at=deleted_at, thumb=None, state_at=deleted_at,
                                                 stopped_by="sender")


def _restore_files(M: Models, task: Any, deleted_at: datetime | None, now: datetime) -> None:
    """The task came back after a delete: the files that delete stopped (stamped with its `deleted_at`) are shared
    again. Their previews are gone (the delete dropped them); a file stopped by its sender stays stopped.
    v1.8 Z5: shared again is a state change, so `state_at` = now and `stopped_by` is cleared."""
    if M.ChatFile is None or deleted_at is None:
        return
    M.ChatFile.objects.filter(task_id=task.pk, stopped_at=deleted_at).update(stopped_at=None, state_at=now,
                                                                            stopped_by="")


def _save_task(M: Models, task: Any, fields: dict[str, Any], now: datetime) -> None:
    """One queryset write: `updated_at` moves and `rev` goes up (F-16; a historical model has no custom save)."""
    M.Task.objects.filter(pk=task.pk).update(**fields, updated_at=now, rev=F("rev") + 1)
    for name, value in fields.items():
        setattr(task, name, value)


def apply_save(M: Models, task: Any, content: Content, at: datetime, now: datetime) -> Applied:
    """
    An edit of the to-do (PUT, or a moved row's columns). Nothing changes unless `at` (the member's clock) is newer
    than the task's `client_updated_at`. A done task turned back to open later than UNDO_WINDOW after its done stays
    done (the write's other fields still apply). An edit after a delete brings the task back (the PC's Undo), with the
    files that delete stopped (review finding 10).
    """
    if task.client_updated_at is not None and at <= task.client_updated_at:
        return Applied()
    was_deleted = task.deleted_at
    person = _person(M, task)
    was = task.status
    done_at = (person.done_at or task.status_changed_at) if was == DONE else None
    done = content.done
    if was == DONE and not done and done_at is not None and at > done_at + UNDO_WINDOW:
        done = True  # locked: done stays done (and keeps its done time)
    _set_steps(M, task, content.steps, task.member_id, at)
    any_ticked = M.TaskStep.objects.filter(task_id=task.pk, done=True).exists()
    status = DONE if done else (PROGRESS if any_ticked else TODO)
    fields: dict[str, Any] = {
        "title": content.title[:200], "client_updated_at": at, "deleted_at": None,
        **_due_fields(task, content.due_date),
    }
    if status != was:
        fields.update(status=status, status_changed_at=now, status_changed_by=BY_MEMBER)
    _save_task(M, task, fields, now)
    _restore_files(M, task, was_deleted, now)
    new_done_at = (done_at or at) if done else None
    if person.done_at != new_done_at:
        M.TaskPerson.objects.filter(pk=person.pk).update(done_at=new_done_at, seen_at=person.seen_at or now)
    return Applied(True, was, status)


def apply_delete(M: Models, task: Any, at: datetime, now: datetime) -> Applied:
    """
    A delete of the to-do. The member's words go (title, note, day, steps); the task stays as a tombstone so every PC
    of the member, and `changed_since` syncs, learn of it. A delete wins over an edit of the same age or older; an
    older delete, or the same delete again, changes nothing. Its files stop being shared (`_stop_files`).
    """
    last = task.client_updated_at
    if last is not None and (at < last or (task.deleted_at is not None and at == last)):
        return Applied()
    was_deleted = task.deleted_at
    M.TaskStep.objects.filter(task_id=task.pk).delete()
    _save_task(M, task, {"deleted_at": at, "client_updated_at": at, "title": "", "note": "", "due_date": None,
                         "due_time": None, "due_at": None}, now)
    _stop_files(M, task, at, was_deleted)
    return Applied(True, task.status, task.status)


def create_personal(M: Models, *, owner_id: int, member_id: int, client_id: str, content: Content | None,
                    at: datetime, now: datetime, visibility: str, deleted_at: datetime | None = None,
                    created_at: datetime | None = None, done_at: datetime | None = None) -> Any:
    """
    A new personal task from a to-do: `private` when an old agent makes it through the legacy PUT after the switch
    (D3, contract 4.1), `owner_can_read` when the move makes it from a `MemberTodo` row. `content` None = a delete of
    an id never seen (an empty tombstone, as the old table kept one).
    """
    content = content or Content("", None, [], False)
    done = content.done and deleted_at is None
    any_ticked = any(bool(s.get("done")) for s in content.steps if str(s.get("title") or "").strip())
    status = DONE if done else (PROGRESS if any_ticked else TODO)
    task = M.Task(
        owner_id=owner_id, member_id=member_id, title=content.title[:200], status=status,
        status_changed_at=(done_at or at) if done else now, status_changed_by=BY_MEMBER,
        kind=PERSONAL, visibility=visibility, created_by=BY_MEMBER, created_by_member_id=member_id,
        created_via=VIA_WINDOWS, client_id=client_id, client_updated_at=at, deleted_at=deleted_at,
        due_date=content.due_date, due_time=None, due_at=task_due.compose(content.due_date, None),
    )
    task.save()
    if created_at is not None:  # auto_now_add: the to-do's own creation time is kept for TASK-01's order
        M.Task.objects.filter(pk=task.pk).update(created_at=created_at)
        task.created_at = created_at
    M.TaskPerson.objects.create(task_id=task.pk, member_id=member_id, position=0, seen_at=created_at or now,
                                done_at=(done_at or at) if done else None)
    if deleted_at is None:
        _set_steps(M, task, content.steps, member_id, at)
    M.TaskActivity.objects.create(task_id=task.pk, at=created_at or now, by=BY_MEMBER, member_id=member_id,
                                  action="created")
    return task


# --- The move ---------------------------------------------------------------------------------------------------


@dataclass
class MoveResult:
    created: int = 0
    merged: int = 0
    reapplied: int = 0
    relinked: int = 0
    healed: int = 0
    reset: int = 0  # personal tasks given back a to-do status (a v1.6 process acted on them in the window)
    skipped: int = 0  # rows whose (member, client_id) an assigned task holds: left unmoved, shown by the deploy step
    # Tasks made or changed (D7 emits `task.upsert` reason `moved` for these when run after the switch, or
    # `task.removed` reason `deleted` for the ones deleted now).
    changed_ids: list[int] = field(default_factory=list)
    # Of those, tasks made already deleted (a deleted to-do row): no client ever saw them, so no event (finding 1).
    quiet_ids: list[int] = field(default_factory=list)

    def summary(self) -> str:
        return (f"{self.created} to-do(s) moved, {self.merged} merged into a task made since, {self.reapplied} "
                f"edited again, {self.relinked} chat line(s) linked, {self.healed} due date(s) re-derived, "
                f"{self.reset} status(es) reset, {self.skipped} left unmoved (an assigned task holds the id)")


def _apply_row(M: Models, task: Any, row: Any, now: datetime) -> Applied:
    at = when(row.updated_at, now)
    if row.deleted_at is not None:
        return apply_delete(M, task, at, now)
    return apply_save(M, task, content_of(row), at, now)


def _move_one(M: Models, row: Any, now: datetime, result: MoveResult, live: bool = False) -> None:
    with transaction.atomic():
        before, quiet = len(result.changed_ids), len(result.quiet_ids)
        _move_row(M, row, now, result)
        _moved(M, result.changed_ids[before:], live, quiet=result.quiet_ids[quiet:])


def _move_row(M: Models, row: Any, now: datetime, result: MoveResult) -> None:
    """One row, inside `_move_one`'s transaction: re-apply, merge (X-16), or make its personal task."""
    row = M.MemberTodo.objects.select_for_update().get(pk=row.pk)
    if row.moved_to_id is not None:
        task = M.Task.objects.select_for_update().filter(pk=row.moved_to_id).first()
        if task is None:  # its task is gone (never by the app): move it again
            M.MemberTodo.objects.filter(pk=row.pk).update(moved_to=None)
            row.moved_to_id = None
        else:
            last = task.client_updated_at
            if last is None or row.updated_at > last:
                if _apply_row(M, task, row, now).changed:
                    result.reapplied += 1
                    result.changed_ids.append(task.pk)
            return
    same = M.Task.objects.select_for_update().filter(member_id=row.member_id, client_id=row.client_id).first()
    if same is not None:  # X-16: merge, never a second insert (unique member + client_id)
        if same.kind == PERSONAL:
            _apply_row(M, same, row, now)
            M.MemberTodo.objects.filter(pk=row.pk).update(moved_to=same.pk)
            result.merged += 1
            result.changed_ids.append(same.pk)
        else:
            # An assigned task holding this id (an owner's create with the same random id): leave the row
            # unmoved, but count it so the deploy step shows it (review finding 8).
            result.skipped += 1
        return
    at = when(row.updated_at, now)
    task = create_personal(
        M, owner_id=row.owner_id, member_id=row.member_id, client_id=row.client_id,
        content=content_of(row) if row.deleted_at is None else None, at=at, now=now, visibility=OWNER_CAN_READ,
        deleted_at=row.deleted_at, created_at=row.created_at, done_at=row.done_at,
    )
    M.MemberTodo.objects.filter(pk=row.pk).update(moved_to=task.pk)
    result.created += 1
    result.changed_ids.append(task.pk)
    if row.deleted_at is not None:
        result.quiet_ids.append(task.pk)


def relink_lines(M: Models, now: datetime | None = None, live: bool = False) -> tuple[int, list[int]]:
    """
    Chat lines about a moved to-do (`about_todo` set, `about_task` empty) get `about_task` = its task, never a
    `private` one (an X-16 merge keeps the new process's `private`; DECISIONS L7: no thread on a private task). Each
    task that got lines has a new thread, so `rev` goes up (F-16, as `work_tasks.chat_changed`). Returns (lines linked,
    ids of those tasks).
    """
    now = now or timezone.now()
    n = 0
    lines = (M.Message.objects.filter(about_todo__isnull=False, about_task__isnull=True,
                                      about_todo__moved_to__isnull=False)
             .exclude(about_todo__moved_to__visibility=PRIVATE)
             .values_list("pk", "about_todo__moved_to"))
    by_task: dict[int, list[int]] = {}
    for pk, task_id in lines.iterator():
        by_task.setdefault(task_id, []).append(pk)
    touched: list[int] = []
    for task_id, pks in by_task.items():
        with transaction.atomic():
            linked = M.Message.objects.filter(pk__in=pks, about_task__isnull=True).update(about_task_id=task_id)
            if linked:
                n += linked
                touched.append(task_id)
                M.Task.objects.filter(pk=task_id).update(updated_at=now, rev=F("rev") + 1)
                _moved(M, [task_id], live)
    return n, touched


PERSONAL_STATUSES = (TODO, PROGRESS, DONE)
V16_DONE = ("review", "approved")  # a v1.6 "done, waiting for your OK" / "approved" means the to-do is done


def reset_statuses(M: Models, now: datetime, live: bool = False) -> list[int]:
    """
    A personal task with a status a to-do can't have (a v1.6 process acted on a moved to-do in the deploy window, when
    its task lists had no `kind` filter) gets a to-do status back: `done` from review / approved (its done time kept),
    else `progress` when a step is ticked, else `todo`. Returns the ids changed (rev bumped).
    """
    ids = list(M.Task.objects.filter(kind=PERSONAL).exclude(status__in=PERSONAL_STATUSES)
               .order_by("pk").values_list("pk", flat=True))
    changed: list[int] = []
    for pk in ids:
        with transaction.atomic():
            task = M.Task.objects.select_for_update().filter(pk=pk).first()
            if task is None or task.status in PERSONAL_STATUSES:
                continue
            person = _person(M, task)
            done = task.status in V16_DONE
            if done:
                status = DONE
            elif M.TaskStep.objects.filter(task_id=pk, done=True).exists():
                status = PROGRESS
            else:
                status = TODO
            done_at = (person.done_at or task.status_changed_at or now) if done else None
            _save_task(M, task, {"status": status, "status_changed_at": now, "status_changed_by": BY_MEMBER}, now)
            if person.done_at != done_at:
                M.TaskPerson.objects.filter(pk=person.pk).update(done_at=done_at)
            changed.append(pk)
            _moved(M, [pk], live)
    return changed


def heal_due_pairs(M: Models, batch: int = BATCH) -> int:
    """Part 1 / X-19: the due pair re-derived from `due_at` wherever it doesn't belong to it (no rev: `due` is read
    from `due_at` already, so no client sees a change)."""
    n = 0
    qs = M.Task.objects.filter(Q(due_at__isnull=False) | Q(due_date__isnull=False)).order_by("pk")
    last = 0
    while True:
        rows = list(qs.filter(pk__gt=last).only("pk", "due_at", "due_date", "due_time")[:batch])
        if not rows:
            return n
        last = rows[-1].pk
        for task in rows:
            if task_due.heal(task):
                M.Task.objects.filter(pk=task.pk).update(due_date=task.due_date, due_time=task.due_time)
                n += 1


def _pending(M: Models) -> Iterable[Any]:
    """Rows to look at: not moved yet, or moved but newer (by the member's clock) than their task."""
    return (M.MemberTodo.objects.filter(Q(moved_to__isnull=True)
                                        | Q(updated_at__gt=F("moved_to__client_updated_at"))
                                        | Q(moved_to__client_updated_at__isnull=True))
            .order_by("pk"))


def move_todos(M: Models | None = None, *, now: datetime | None = None, batch: int = BATCH,
               live: bool = True) -> MoveResult:
    """
    The idempotent to-do move (contract 9.1 items 1-2). Each row in its own transaction (a failure leaves every row
    before it moved; running again picks up from there). A second run with nothing new changes nothing.
    `live`: send `task.upsert` (reason `moved`) for each task made or changed, in the transaction of that change (D7;
    real models only).
    """
    M = M or Models.real()
    now = now or timezone.now()
    result = MoveResult()
    result.healed = heal_due_pairs(M, batch)
    last = 0
    while True:
        rows = list(_pending(M).filter(pk__gt=last)[:batch])
        if not rows:
            break
        last = rows[-1].pk
        for row in rows:
            try:
                _move_one(M, row, now, result, live)
            except IntegrityError:
                # A legacy PUT made the same (member, client_id) task between our look and our insert: merge on
                # the next look (this run, once more).
                _move_one(M, row, now, result, live)
    reset = reset_statuses(M, now, live)
    result.reset = len(reset)
    result.changed_ids.extend(reset)
    result.relinked, relinked_ids = relink_lines(M, now, live)
    result.changed_ids.extend(relinked_ids)
    result.changed_ids = sorted(set(result.changed_ids))
    return result


class UnmoveRefused(RuntimeError):
    """Migration C's reverse would lose what members and the owner did with the moved tasks since the switch."""


def used_since_move(M: Models, ids: list[int]) -> list[str]:
    """
    What the reverse would lose on these moved tasks (empty = nothing): an edit newer than its to-do row (a phone, or
    an old agent through the legacy path; the move itself stores at most the row's time), a thread line posted on the
    task since (`about_task` without `about_todo`), or any activity but the move's own "created".
    """
    found: list[str] = []
    edited = M.MemberTodo.objects.filter(moved_to__in=ids, moved_to__client_updated_at__gt=F("updated_at")).count()
    if edited:
        found.append(f"{edited} task(s) edited since the move")
    lines = M.Message.objects.filter(about_task_id__in=ids, about_todo__isnull=True).count()
    if lines:
        found.append(f"{lines} chat line(s) posted on them")
    acts = M.TaskActivity.objects.filter(task_id__in=ids).exclude(action="created").count()
    if acts:
        found.append(f"{acts} activity row(s)")
    if M.ChatFile is not None:  # D5 (L61): files added to them since
        files = M.ChatFile.objects.filter(task_id__in=ids).count()
        if files:
            found.append(f"{files} file(s) added to them")
    return found


def unmove(M: Models, *, force: bool = False) -> int:
    """
    Migration C's reverse: delete the personal tasks the move made (`owner_can_read`, from a to-do), clear
    `moved_to`. Tasks merged into a `private` one made by the new process are kept (only their link goes).

    The `MemberTodo` copy is the state at the move, so once the moved tasks were used after the switch (edits, lines,
    activity, files) the reverse would delete that work for good. Releases roll forward only (DECISIONS
    L8, L23), so it refuses then (`UnmoveRefused`) unless `force` (migration C reads `ZINWE_UNMOVE_FORCE=1`; review
    finding 9).
    """
    ids = list(M.MemberTodo.objects.filter(moved_to__isnull=False, moved_to__visibility=OWNER_CAN_READ)
               .values_list("moved_to", flat=True))
    if not force:
        found = used_since_move(M, ids)
        if found:
            raise UnmoveRefused(
                "Migration C's reverse would delete work done on moved to-dos since the switch ("
                + "; ".join(found) + "). Releases roll forward only (DECISIONS L8). Set ZINWE_UNMOVE_FORCE=1 to "
                "delete it anyway."
            )
    M.Message.objects.filter(about_task_id__in=ids, about_todo__isnull=False).update(about_task=None)
    M.MemberTodo.objects.filter(moved_to__isnull=False).update(moved_to=None)
    deleted, _ = M.Task.objects.filter(pk__in=ids, kind=PERSONAL).delete()
    return deleted
