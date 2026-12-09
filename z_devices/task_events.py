"""
BE-01 / BE-02 (v1.7, be-tasks D7): live task events from the task write paths. Contract tasks 8, core 3.7 and 3.14;
R1 (names), R6 as changed by DECISIONS L7 (a task thread line also goes to the admin chat), F-05a (inside the saving
transaction, never `on_commit`).

The helpers in `z_live.events` know the recipients and render each one's payload with the REST serializer for that
viewer. This module is the task side's glue, called by every task write path:

- `upsert(task_id, reason, actor, rev_before)`: `task.upsert` to the owner (assigned; personal only when
  `owner_can_read`) and every person on the task, when the Task JSON changed (`rev` moved past `rev_before`).
  Callers: `task_service` create / edit / act / attachments / place-to-Done, the legacy to-do `PUT` / `DELETE`
  (`member_todos`), a file on a task that stops, goes or grows too old (`z_chat.files`).
- `moved(task_ids, quiet)`: the post-switch `move_todos`: `task.upsert` (reason `moved`), or `task.removed` (reason
  `deleted`) for a task deleted now.
- `removed(task, member_ids, reason, rev, owner_too)`: `task.removed` to the people who lost the task (+ the owner on a
  delete it could see). Called by `task_gone.record` (any-mode take, reassign, the undone approve's repeat copy) and by
  the personal-task deletes (and `moved` for a delete the move re-applied).
- `placed(...)`: `task.placed` to the viewer's own subject only.
- `chat_line(line)`: a task thread line = `task.chat.message.new` AND `admin_chat.message.new` (L7), through
  `z_devices.services.line_posted` (be-core K5), which the admin chat POSTs with `about_task` use too.
- `chat_read(task, member, read_at, owner_ids)`: `task.chat.read`, and for the owner's read also `admin_chat.read`
  (side `owner`, state `read`) for the lines whose `read_by_owner` it set, one per `Message.member`.

Every helper runs only inside a transaction the code opened (a test run raises otherwise, as `emit` does). When live
is off for the company (or its plan has no team chat), nothing is loaded or rendered.
"""
from __future__ import annotations

import copy
from typing import Any, Iterable

from .models import Member, Message, Task, TaskPerson

# The `reason` words of contract tasks 8 for the actions that have their own word.
_REASONS = {"undone": "undone", "due_moved": "due_moved", "reassigned": "reassigned"}


def _streaming(owner_id: int) -> bool:
    """True when task events for this company would be written. Outside a real transaction: the strict check of
    `emit` (raises in the test run, logs in production)."""
    from z_live import publish

    if not publish.in_real_transaction():
        publish._broken("task event outside a transaction: call it inside the saving transaction, never on_commit")
    return publish._streams(owner_id, "task.upsert")


def rev_of(task_id: int) -> int | None:
    """The task's stored `rev` (None when it doesn't exist)."""
    return Task.objects.filter(pk=task_id).values_list("rev", flat=True).first()


def reason_for(action: str, words: Iterable[str]) -> str:
    """`task.upsert` reason for an action: `undone`, `due_moved`, `reassigned`, else `action:<activity word>` (the
    newest activity the action logged, e.g. `done`, `approved`, `step_done`; the action itself when it logged none)."""
    if action == "undo":
        return "undone"
    found = [w for w in words if w]
    word = found[-1] if found else action
    return _REASONS.get(word, f"action:{word}")


def member_actor(member: Member | None) -> dict[str, Any] | None:
    """The event's `actor` for a member (the legacy to-do path and the move have no task_service Actor)."""
    if member is None:
        return None
    return {"kind": "member", "member_id": member.pk, "name": member.name}


def upsert(task_id: int, reason: str, actor: Any, rev_before: int | None = None,
           added: Iterable[int] | None = None) -> bool:
    """`task.upsert` for the task as it is now. Skipped when `rev_before` is given and the rev didn't move (a no-op
    write shows nothing new). True when it was sent (or would have been, live being on).

    `added` = the member ids a `people_changed` / `reassigned` gave the task to (only they hear "New task", BE-04).
    Live off for the company (DECISIONS L67): only the member phone push (`events.task_push`), which never depends on
    the live switch (core §5.2); live on: `events.task_upsert`, which queues the same push itself. Never both."""
    from z_live import events

    from .work_tasks import with_details

    stored = Task.objects.filter(pk=task_id).values_list("owner_id", "rev").first()
    if stored is None:
        return False
    owner_id, rev = stored
    if rev_before is not None and rev == rev_before:
        return False
    if not _streaming(owner_id):
        events.task_push(Task.objects.select_related("owner").get(pk=task_id), reason, actor, added)
        return False
    task = with_details(Task.objects.filter(pk=task_id)).first()
    events.task_upsert(task, reason, actor, added)
    return True


def people_ids(task_id: int) -> set[int]:
    """Every person on the task now (the legacy `Task.member` included, so a pre-1.4 task's row that `_ensure_people`
    saves during an edit is not a new person)."""
    ids = set(TaskPerson.objects.filter(task_id=task_id).values_list("member_id", flat=True))
    member_id = Task.objects.filter(pk=task_id).values_list("member_id", flat=True).first()
    if member_id:
        ids.add(member_id)
    return ids


def moved(task_ids: Iterable[int], quiet: Iterable[int] = ()) -> int:
    """
    The post-switch `move_todos` (contract 9.1 item 3): one event per task it made or changed. A task that is not
    deleted gets `task.upsert` (reason `moved`, actor = its member). A deleted one (a delete re-applied from the deploy
    window, or merged into a task the new process made) gets `task.removed` (reason `deleted`, + the owner when it
    could read it), as the personal-task delete sends (tasks 8; review finding 1), unless it is in `quiet` (made
    already deleted: no client ever saw it). Returns the number of tasks an event went out for.
    """
    quiet = set(quiet)
    n = 0
    for task_id in task_ids:
        task = Task.objects.select_related("member").filter(pk=task_id).first()
        if task is None:
            continue
        if task.deleted_at is not None:
            if task_id in quiet or not _streaming(task.owner_id):
                continue
            removed(task, [task.member_id], "deleted", rev=task.rev, owner_too=True)
            n += 1
            continue
        n += int(upsert(task_id, "moved", member_actor(task.member)))
    return n


def removed(task: Task, member_ids: Iterable[int], reason: str, rev: int | None = None,
            owner_too: bool = False) -> None:
    """`task.removed` to these members (+ the owner when `owner_too` and the reason is `deleted`, same visibility
    rule as the upsert). `rev` = the tombstone's rev (above any copy the viewers hold, R2)."""
    from z_live import events

    ids = [i for i in dict.fromkeys(member_ids) if i]
    if not ids and not owner_too:
        return
    if not _streaming(task.owner_id):
        return
    shown = copy.copy(task)
    shown.rev = rev if rev is not None else (rev_of(task.pk) or 1)
    events.task_removed(shown, ids, reason)


def placed(task: Task, viewer: Member | None, board: str, updated_at: Any) -> None:
    from z_live import events

    if _streaming(task.owner_id):
        events.task_placed(task, viewer, board=board, updated_at=updated_at)


def chat_line(line: Message) -> None:
    """A line in a task's thread: `task.chat.message.new` + `admin_chat.message.new` (L7), the admin chat's own path."""
    from .services import line_posted

    line_posted(line)


def chat_read(task: Task, member: Member | None, read_at: Any, owner_ids: dict[int, list[int]] | None = None) -> None:
    """`task.chat.read`; the owner's read also sends `admin_chat.read` (side owner) for the lines it marked."""
    from z_live import events

    if not _streaming(task.owner_id):
        return
    events.task_chat_read(task, member, read_at)
    if member is None and owner_ids:
        for person in Member.objects.filter(pk__in=list(owner_ids), owner_id=task.owner_id):
            events.admin_read(person, "owner", "read", owner_ids[person.pk], read_at)
