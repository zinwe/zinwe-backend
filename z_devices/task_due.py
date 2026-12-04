"""
BE-02 (v1.7, TD5): a task's due as `due_date` + `due_time` (time may be empty = "any time that day"), with `due_at` kept
and written on every save for old clients. Contract _v2/contracts/tasks.md 4.1.

- Compose: `due_date` + `due_time`, or `due_date` 23:59 in the work zone when there is no time (what both clients read
  as "no time" today, problem P1).
- Derive (an older writer gave only `due_at`): the date and time in the work zone; 00:00 or 23:59 and later = no time.
- Detect (X-19): v1.7 code always writes the three together, so a stored `due_at` that differs from the value composed
  from the pair was changed by an older writer (a v1.6 process during a rolling deploy): `due_at` wins, the pair is
  re-derived on read (`due_of`) and saved on the next write (`heal`, called by `Task.save` for every full save and
  every save that writes `due_at`).
"""
from __future__ import annotations

from datetime import date, datetime, time
from typing import Any

from django.utils import timezone

NO_TIME = time(23, 59)


def _zone(owner: Any = None):  # type: ignore[no-untyped-def]
    from .work_time import work_zone

    return work_zone(owner)


def compose(due_date: date | None, due_time: time | None, owner: Any = None) -> datetime | None:
    """The `due_at` for a pair (None without a date)."""
    if due_date is None:
        return None
    return timezone.make_aware(datetime.combine(due_date, due_time or NO_TIME), _zone(owner))


def derive(due_at: datetime | None, owner: Any = None) -> tuple[date | None, time | None]:
    """(date, time) of a `due_at` in the work zone; 00:00 or 23:59 and later read as "no time" (rule of P1)."""
    if due_at is None:
        return None, None
    local = timezone.localtime(due_at, _zone(owner))
    hm = (local.hour, local.minute)
    if hm == (0, 0) or hm >= (23, 59):
        return local.date(), None
    return local.date(), time(local.hour, local.minute)


def set_pair(task: Any, due_date: date | None, due_time: time | None) -> None:
    """v1.7 writers: the pair (seconds dropped) and its `due_at`, all three together."""
    if due_date is None:
        due_time = None
    elif due_time is not None:
        due_time = due_time.replace(second=0, microsecond=0)
    task.due_date, task.due_time = due_date, due_time
    task.due_at = compose(due_date, due_time, getattr(task, "owner", None))


def set_due_at(task: Any, due_at: datetime | None) -> None:
    """Legacy writers (`due_at` only, kept exactly as given): the pair derived from it."""
    task.due_at = due_at
    task.due_date, task.due_time = derive(due_at, getattr(task, "owner", None))


def _cached_owner(task: Any) -> Any:
    """The task's owner only when already loaded (healing on save must not cost a query; the zone needs none today)."""
    return task._state.fields_cache.get("owner") if hasattr(task, "_state") else getattr(task, "owner", None)


def heal(task: Any) -> bool:
    """
    X-19 "saved on the next write": when the stored pair doesn't belong to `due_at` (an older writer moved `due_at`
    alone), re-derive the pair from `due_at` in place. `due_at` itself never changes. True when the pair changed.
    """
    if task.due_at is None:
        if task.due_date is None and task.due_time is None:
            return False
        task.due_date = task.due_time = None
        return True
    owner = _cached_owner(task)
    if task.due_date is not None and compose(task.due_date, task.due_time, owner) == task.due_at:
        return False
    pair = derive(task.due_at, owner)
    if (task.due_date, task.due_time) == pair:
        return False  # already the derived pair (a due_at at 00:00 or with seconds never composes back exactly)
    task.due_date, task.due_time = pair
    return True


def due_of(task: Any) -> dict[str, str | None] | None:
    """The Task JSON's `due`: {date, time} or None. `due_at` wins when an older writer changed it (X-19)."""
    owner = getattr(task, "owner", None)
    if task.due_at is None:
        return None
    if task.due_date is not None and compose(task.due_date, task.due_time, owner) == task.due_at:
        day, at = task.due_date, task.due_time
    else:
        day, at = derive(task.due_at, owner)
    return {"date": day.isoformat(), "time": at.strftime("%H:%M") if at else None}
