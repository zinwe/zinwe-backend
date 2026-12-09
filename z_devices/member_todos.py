"""
A member's own to-dos, the legacy path (`/api/devices/todos/…`) of Windows agents 1.3-1.6. Since v1.7 (TASK-06, be-tasks
D4) a to-do IS a personal task (`Task(kind=personal)`); `MemberTodo` is read-only after migration C and kept one release
as a safety copy (contract tasks 4.6). These functions serve the old shapes from personal tasks (contract 9.2):

- GET (device): the PC's member's personal tasks, deleted ones too, so their other PCs drop them. Every personal task
  counts, whichever app made it (phone, member web, a newer Windows app): an old agent sees it as a to-do.
- GET (owner): only `visibility = owner_can_read` (the to-dos that existed before v1.7, DECISIONS D3); never a
  `private` one, never a deleted one.
- PUT / DELETE: upsert / soft-delete the personal task by (`member`, `client_id`) with the to-do rules, which live in
  `todo_move` (shared with the move): `client_id` makes every write idempotent; last write wins by the member's clock
  (`Task.client_updated_at`); a delete wins over an edit of the same age or older; a time beyond FUTURE_SLACK counts as
  now; a done turned back to open more than 5 minutes after its done stays done (v1.6 TASK-03). A task made here is
  `private` (D3, contract 4.1).

Live events (be-tasks D7, R1): no `todo.*` events in v1.7. Every write here sends `task.upsert` (made: `created`; done:
`action:done`; reopened inside the window: `undone`; else `edited`) or, for a delete, `task.removed` (`deleted`), inside
its transaction, so phones and the web see an old agent's to-do change at once.

The legacy JSON (`serializers.LegacyTodoSerializer`) keeps the old keys: `updated_at` = `client_updated_at`, the
member's clock that old agents compare (X-18), and `created_at` = the task's.
"""
from __future__ import annotations

import secrets
from datetime import datetime
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Count, Prefetch, Q, QuerySet
from django.utils import timezone

from z_auth.models import User

from . import task_events, task_undo, todo_move
from .models import Device, Task, TaskPerson, TaskStep

K = Task.Kind
S = Task.Status
V = Task.Visibility

MAX_STEPS = todo_move.MAX_STEPS
# The most one list holds: more than a member gets through in years, and a limit on what a PC is sent over the pipe.
LIST_LIMIT = 500
FUTURE_SLACK = todo_move.FUTURE_SLACK
# Same window as a task's undo (task_undo.UNDO_WINDOW).
UNDO_WINDOW = todo_move.UNDO_WINDOW


class TodoRefused(Exception):
    """400 {field: [message]}: the id belongs to a task that isn't this member's own to-do."""

    def __init__(self, message: str, field: str = "client_id") -> None:
        super().__init__(message)
        self.message, self.field = message, field


def server_client_id() -> str:
    """A to-do id for a personal task made without one (phone, member web): `s` + 31 hex, fits the agent's rule."""
    return "s" + secrets.token_hex(16)[:31]


def _legacy_qs(qs: QuerySet) -> QuerySet:
    return (qs.select_related("member")
            .prefetch_related(Prefetch("steps", queryset=TaskStep.objects.order_by("position", "id")),
                              Prefetch("people", queryset=TaskPerson.objects.order_by("position", "id")))
            .annotate(talk_count=Count("talk", distinct=True))
            .order_by("-client_updated_at", "-id"))


# --- Reading ----------------------------------------------------------------


def todos_for_owner(owner: User, status: str = "all", member_id: int | None = None) -> QuerySet:
    """GET todos/ and members/<id>/todos/ (owner): the readable ones only (D3), newest change first, never deleted."""
    qs = Task.objects.filter(owner=owner, kind=K.PERSONAL, visibility=V.OWNER_CAN_READ, deleted_at__isnull=True)
    if status == "open":
        qs = qs.exclude(status=S.DONE)
    elif status == "done":
        qs = qs.filter(status=S.DONE)
    if member_id is not None:
        qs = qs.filter(member_id=member_id)
    return _legacy_qs(qs)[:LIST_LIMIT]


def todos_for_device(device: Device) -> QuerySet:
    """GET todos/ (device): the PC's member's personal tasks, deleted ones too, so their other PCs learn of the delete."""
    if device.member_id is None:
        return Task.objects.none()
    qs = Task.objects.filter(member_id=device.member_id, owner_id=device.owner_id, kind=K.PERSONAL)
    return _legacy_qs(qs)[:LIST_LIMIT]


def legacy_row(task: Task) -> Task:
    """One task loaded the way the legacy JSON reads it (after a write)."""
    return _legacy_qs(Task.objects.filter(pk=task.pk)).get()


# --- Writing ----------------------------------------------------------------


def _content(data: dict[str, Any]) -> todo_move.Content:
    return todo_move.Content(
        title=data["title"], due_date=data.get("due_date"), done=data.get("status") == "done",
        steps=[{"title": s["title"], "done": bool(s.get("done"))} for s in data.get("steps") or []],
    )


def _locked(device: Device, client_id: str) -> Task | None:
    task = Task.objects.select_for_update().filter(member_id=device.member_id, client_id=client_id).first()
    if task is not None and (task.kind != K.PERSONAL or task.owner_id != device.owner_id):
        raise TodoRefused("Not a to-do id.")
    return task


def _make(device: Device, client_id: str, content: todo_move.Content | None, at: datetime,
          deleted_at: datetime | None) -> tuple[Task, bool]:
    """
    A new private personal task (D3), or the one a racing retry made a moment ago. A to-do sent as done is made open
    first and then done, so its done is undoable like any other (`_done_undoable`).
    """
    M = todo_move.Models.real()
    now = timezone.now()
    done = content is not None and content.done and deleted_at is None
    try:
        with transaction.atomic():
            first = todo_move.Content(content.title, content.due_date, content.steps, False) if done else content
            task = todo_move.create_personal(
                M, owner_id=device.owner_id, member_id=device.member_id, client_id=client_id, content=first,
                at=at, now=now, visibility=V.PRIVATE, deleted_at=deleted_at,
            )
            if done:
                since_id, before = _before(task)
                M.Task.objects.filter(pk=task.pk).update(status=S.DONE, status_changed_at=now,
                                                         status_changed_by=Task.By.MEMBER)
                TaskPerson.objects.filter(task=task, member_id=device.member_id).update(done_at=at)
                _done_undoable(task, device, since_id, before, now)
    except IntegrityError:
        task = _locked(device, client_id)
        if task is None:
            raise
        return task, False
    return task, True


def _before(task: Task) -> tuple[int, dict[str, Any]]:
    """The activity mark and the undo snapshot before a write (task_undo, contract 6.2)."""
    return task_undo.last_activity_id(task), task_undo.snapshot(
        Task.objects.get(pk=task.pk), TaskPerson.objects.filter(task=task), TaskStep.objects.filter(task=task)
    )


def _done_undoable(task: Task, device: Device, since_id: int, before: dict[str, Any], now: datetime) -> None:
    """A done from an old agent is undoable for 5 minutes on the new screens too (`my_undo`), as any personal done:
    the undo puts back the status, the done time and the ticks the same write changed."""
    task.activity.create(at=now, by=Task.By.MEMBER, member_id=device.member_id, action="done")
    task_undo.mark_undoable(task, since_id, Task.By.MEMBER, device.member, before, now)


@transaction.atomic
def save_todo(device: Device, client_id: str, data: dict[str, Any]) -> tuple[Task, bool]:
    """PUT todos/<client_id>/. Returns (the task as it now stands, created). Not newer than the task: nothing changes."""
    at = todo_move.when(data["updated_at"])
    content = _content(data)
    task = _locked(device, client_id)
    actor = task_events.member_actor(device.member)
    if task is None:
        task, created = _make(device, client_id, content, at, None)
        if created:
            task_events.upsert(task.pk, "created", actor)
            return legacy_row(task), True
    now = timezone.now()
    since_id, before = _before(task)
    applied = todo_move.apply_save(todo_move.Models.real(), task, content, at, now)
    if applied.changed:
        _log(task, device, applied, now, since_id, before)
        task_events.upsert(task.pk, _reason(applied), actor)
    return legacy_row(task), False


def _reason(applied: todo_move.Applied) -> str:
    """The `task.upsert` reason of a legacy to-do write (contract tasks 8)."""
    if applied.status_to == S.DONE and applied.status_from != S.DONE:
        return "action:done"
    if applied.status_from == S.DONE and applied.status_to != S.DONE:
        return "undone"
    return "edited"


def _log(task: Task, device: Device, applied: todo_move.Applied, now: datetime, since_id: int,
         before: dict[str, Any]) -> None:
    member_id = device.member_id
    if applied.status_to == S.DONE and applied.status_from != S.DONE:
        _done_undoable(task, device, since_id, before, now)
        return
    if applied.status_from == S.DONE and applied.status_to != S.DONE:
        # Reopened inside the window: the done's Undo is used up, as an undo on the new screens would.
        task.activity.filter(by=Task.By.MEMBER, member_id=member_id, action__in=task_undo.MEMBER_FINISH,
                             undone_at__isnull=True).update(undone_at=now)
        task.activity.create(at=now, by=Task.By.MEMBER, member_id=member_id, action="undone", note="done")
        return
    task.activity.create(at=now, by=Task.By.MEMBER, member_id=member_id, action="edited", note="to-do")


@transaction.atomic
def delete_todo(device: Device, client_id: str, updated_at: datetime) -> Task:
    """
    DELETE todos/<client_id>/. The member's words go: the title, date and steps are erased. The task stays, marked
    deleted, so their other PCs learn of it and a late edit can't bring it to life. Undo on the PC sends it again, newer
    (`save_todo`), which brings the task back with the files the delete stopped (review finding 10).
    """
    at = todo_move.when(updated_at)
    task = _locked(device, client_id)
    if task is None:
        task, created = _make(device, client_id, None, at, at)
        if created:
            return legacy_row(task)
    now = timezone.now()
    if todo_move.apply_delete(todo_move.Models.real(), task, at, now).changed:
        task.activity.create(at=now, by=Task.By.MEMBER, member_id=device.member_id, action="deleted")
        # `apply_delete` stopped its files (stamped with `deleted_at`, so the PC's Undo shares them again). The
        # member's devices (+ the owner when it could read it) drop it; the tombstone stays for syncs.
        task_events.removed(task, [task.member_id], "deleted", rev=task_events.rev_of(task.pk), owner_too=True)
    return legacy_row(task)


# --- Chat lines about a to-do (F-17 `about_todo`) ----------------------------------------------------------------


def about_todo_task(member_id: int, todo_id: int, *, owner_side: bool) -> tuple[Task | None, Any]:
    """
    What a line's `about_todo` id points at since v1.7: (personal task, MemberTodo row). The legacy to-do JSON's `id` is
    the task id, so it is read as a personal task of this member first; an id from before the switch (an old dashboard
    tab) is read as a `MemberTodo` row, then as its moved task. Never a `private` task (no thread, DECISIONS L7: its
    lines would sit in the owner's admin chat), never a deleted one. (None, None) = not found: the owner's POST answers
    400, the member's line is a plain one.

    A pre-move id whose moved task is not readable (merged into a `private` task by the X-16 merge, or deleted since)
    is (None, None) too, never (None, row): a line kept with `about_todo` would be linked to that task later. And
    `todo_move.relink_lines` never links a line to a `private` task either (contract 6.4 X-23, 8; DECISIONS L7).

    Known and accepted (be-tasks D4 Q1, review finding 6): the task reading wins. A stale pre-switch tab whose
    `MemberTodo` id equals a newer readable personal task id of the same member links the line to that task. That
    needs the two id sequences to overlap for one member, and only an old dashboard tab in the deploy window sends a
    `MemberTodo` id. Refusing such an id instead would refuse a right task id for ever after the switch (the
    `MemberTodo` rows stay), so the reading is not refused.
    """
    from .models import MemberTodo

    readable = Q(kind=K.PERSONAL, member_id=member_id, deleted_at__isnull=True) & ~Q(visibility=V.PRIVATE)
    task = Task.objects.filter(readable, pk=todo_id).first()
    if task is not None:
        return task, None
    row = MemberTodo.objects.filter(pk=todo_id, member_id=member_id)
    if owner_side:
        row = row.filter(deleted_at__isnull=True)
    row = row.first()
    if row is None:
        return None, None
    if row.moved_to_id is None:
        return None, row  # moved by the post-switch step, which links the line then (never to a private task)
    task = Task.objects.filter(readable, pk=row.moved_to_id).first()
    return (task, row) if task is not None else (None, None)
