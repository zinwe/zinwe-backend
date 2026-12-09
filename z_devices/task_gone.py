"""
BE-02 / DECISIONS L22 (b), contract tasks C31: removal tombstones.

A task can leave a viewer's set without being deleted: an any-mode take takes the other people off it, a reassign moves
it away from one person, and the undo of an approve hard-deletes the untouched repeat copy (owner and people lose it).
Without a record, a client syncing with `GET /api/tasks/?changed_since=` would never learn the task is gone for it.
`record()` writes one `TaskRemoval` row per viewer who lost the task, inside the transaction of the change, and
`task_service.list_tasks` returns them as tombstones. The live channel gets the same as `task.removed` (D7).

Rows are kept for `KEEP` (90 days) and then deleted by `prune()` (a `run_jobs` job), so the table doesn't grow without
limit. A `changed_since` older than `KEEP` could miss a pruned row, so `task_service.list_tasks` refuses it (400 on
`changed_since`) and the client loads the full list again.

Kept apart from task_service so work_tasks / task_undo (which task_service imports) can call it without a cycle.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable

from django.utils import timezone

from .models import Task, TaskRemoval

KEEP = timedelta(days=90)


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
    # v1.7 (D7): the same people get `task.removed` live, with the tombstone's rev, in this transaction.
    from . import task_events

    task_events.removed(task, ids, reason, rev=rev, owner_too=owner_too)


@dataclass
class PruneResult:
    deleted: int = 0

    def summary(self) -> str:
        return f"{self.deleted} removal tombstone(s) older than {KEEP.days} days deleted"


def prune(now: datetime | None = None, dry_run: bool = False) -> PruneResult:
    """Delete removal tombstones older than KEEP (no sync may ask for them: list_tasks refuses older `changed_since`)."""
    old = TaskRemoval.objects.filter(at__lt=(now or timezone.now()) - KEEP)
    if dry_run:
        return PruneResult(old.count())
    deleted, _ = old.delete()
    return PruneResult(deleted)
