"""
BE-02 / DECISIONS L22 (b), contract tasks C31: removal tombstones.

A task can leave a viewer's set without being deleted: an any-mode take takes the other people off it, a reassign moves
it away from one person, and the undo of an approve hard-deletes the untouched repeat copy (owner and people lose it).
Without a record, a client syncing with `GET /api/tasks/?changed_since=` would never learn the task is gone for it.
`record()` writes one `TaskRemoval` row per viewer who lost the task, inside the transaction of the change, and
`task_service.list_tasks` returns them as tombstones.

Kept apart from task_service so work_tasks / task_undo (which task_service imports) can call it without a cycle.
"""
from __future__ import annotations

from typing import Iterable

from django.utils import timezone

from .models import Task, TaskRemoval


def record(task: Task, member_ids: Iterable[int], reason: str, *, owner_too: bool = False) -> None:
    """
    `task` left these members (and the owner when `owner_too`). The tombstone `rev` is one above the task's stored
    rev, so it is newer than any copy the viewer holds (R2: clients drop what is not newer).
    """
    ids = sorted({i for i in member_ids if i is not None})
    if not ids and not owner_too:
        return
    stored = Task.objects.filter(pk=task.pk).values_list("rev", flat=True).first()
    rev = int(stored if stored is not None else (task.rev if isinstance(task.rev, int) else 1)) + 1
    now = timezone.now()
    rows = [TaskRemoval(task_id=task.pk, owner_id=task.owner_id, member_id=i, kind=task.kind, rev=rev,
                        reason=reason, at=now) for i in ids]
    if owner_too:
        rows.append(TaskRemoval(task_id=task.pk, owner_id=task.owner_id, member_id=None, kind=task.kind, rev=rev,
                                reason=reason, at=now))
    TaskRemoval.objects.bulk_create(rows)
