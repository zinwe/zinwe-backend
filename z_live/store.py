"""
What the live process reads and writes in the database (contract `core.md` §3.8, §3.15). Plain sync Django code: the
process runs each call on its own DB threads (`ThreadPoolExecutor(max_workers=2)`, `close_old_connections()` before
and after each job, F-13 P4), never on the event loop.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from typing import Any, Iterable

from django.db import transaction
from django.db.models import Max, Min, Q
from django.utils import timezone

from .publish import CONTROL_TYPES

REPLAY_LIMIT = 500             # core §3.8: more waiting rows -> `backlog_too_big`
LATE_LIMIT = 1000              # late-fill rows (id <= cursor, last 10 min) read at most; more -> `backlog_too_big`
LATE_WINDOW = timedelta(minutes=10)
READ_LIMIT = 2000              # rows per wake-up read; the rest on the next one


@dataclass(frozen=True)
class Row:
    id: int
    recipient: str
    type: str
    at: str
    data: Any
    fetch: bool
    # The company the row was written for. A member moved to another company (L53) keeps their `m<id>` subject, so
    # z_live writes a row only to sockets / polls whose ticket `o` is this company.
    owner_id: int = 0

    def frame(self, cursor: int) -> dict[str, Any]:
        out: dict[str, Any] = {"t": "ev", "id": str(self.id), "cursor": str(cursor), "type": self.type, "at": self.at,
                               "data": self.data}
        if self.fetch:
            out["fetch"] = True
        return out

    def poll_json(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": str(self.id), "type": self.type, "at": self.at, "data": self.data}
        if self.fetch:
            out["fetch"] = True
        return out


def _iso(value: datetime) -> str:
    return value.astimezone(dt_timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _rows(qs: Any) -> list[Row]:
    return [Row(r["id"], r["recipient"], r["type"], _iso(r["created_at"]), r["data"], r["fetch"], r["owner_id"])
            for r in qs.values("id", "recipient", "type", "created_at", "data", "fetch", "owner_id")]


def start_ids(now: datetime | None = None) -> tuple[list[int], int]:
    """(ids of the rows made in the last 10 minutes, the newest id) for the start-up gaps (X-06)."""
    from .models import LiveEvent

    since = (now or timezone.now()) - LATE_WINDOW
    recent = list(LiveEvent.objects.filter(created_at__gte=since).order_by("id").values_list("id", flat=True))
    newest = LiveEvent.objects.aggregate(m=Max("id"))["m"] or 0
    return recent, newest


def read(highest: int, gaps: Iterable[int], limit: int = READ_LIMIT) -> list[Row]:
    """Rows above the highest id read so far, and rows that fill open gaps (one query, core §3.15)."""
    from .models import LiveEvent

    gap_list = list(gaps)
    cond = Q(id__gt=highest)
    if gap_list:
        cond |= Q(id__in=gap_list)
    return _rows(LiveEvent.objects.filter(cond).order_by("id")[:limit])


def head() -> int:
    from .models import LiveEvent

    return LiveEvent.objects.aggregate(m=Max("id"))["m"] or 0


@dataclass(frozen=True)
class Replay:
    rows: list[Row]
    resync: str = ""   # cursor_too_old | cursor_unknown | backlog_too_big


def replay(subject: str, cursor: int, late_since: datetime | None, owner_id: int, limit: int = REPLAY_LIMIT,
           late_limit: int = LATE_LIMIT) -> Replay:
    """
    The subject's rows of company `owner_id` with `id > cursor` (at most `limit`) plus, when `late_since` is set, its
    rows with `id <= cursor` made since then (late fills, F-06; at most `late_limit`); one list in ascending id
    (X-09). Control rows are never replayed. Or why the cursor can't be served (core §3.8 "Resync"). Rows of another
    company (a member who moved, L53) are never replayed.
    """
    from .models import LiveEvent

    bounds = LiveEvent.objects.aggregate(lo=Min("id"), hi=Max("id"))
    lo, hi = bounds["lo"], bounds["hi"] or 0
    if cursor > hi:
        return Replay([], "cursor_unknown")
    if lo is not None and cursor < lo - 1:
        return Replay([], "cursor_too_old")
    mine = LiveEvent.objects.filter(recipient=subject, owner_id=owner_id).exclude(type__in=CONTROL_TYPES)
    rows = _rows(mine.filter(id__gt=cursor).order_by("id")[:limit + 1])
    if len(rows) > limit:
        return Replay([], "backlog_too_big")
    if late_since is not None:
        late = _rows(mine.filter(id__lte=cursor, created_at__gte=late_since).order_by("id")[:late_limit + 1])
        if len(late) > late_limit:
            return Replay([], "backlog_too_big")
        rows = sorted({r.id: r for r in late + rows}.values(), key=lambda r: r.id)
    return Replay(rows)


def check(ticket: dict[str, Any]) -> Any:
    """The handshake's and every long-poll's check: the session (core §4.2), then the minimum app version (BE-07,
    core §6: "z_live closes with 4426 only at the next ticket"). The 10-minute recheck (`check_many`) never looks at
    the version, so an open socket is not cut when staff raise a minimum; its next ticket is refused."""
    from .sessions import check as session_check, version_refusal

    return session_check(ticket) or version_refusal(ticket)


def check_many(tickets: list[dict[str, Any]]) -> list[Any]:
    """The 10-minute recheck of open sockets (core §3.15): one query per ticket kind, the switch once per company."""
    from .sessions import check_many as session_check_many

    return session_check_many(tickets)


def room_members(room: str) -> dict[str, dict[str, Any]] | None:
    from .rooms import members

    return members(room)


def mark_delivered(member_id: int, message_ids: list[int]) -> list[int]:
    """
    The member's connection received these admin chat lines (core §3.7 "Delivery"): stamp the owner's lines delivered
    (same meaning as "the PC pulled it") and tell the owner (`admin_chat.read`, state `delivered`). Returns the ids it
    changed.
    """
    from z_devices.models import Member, Message

    from . import events

    with transaction.atomic():
        qs = Message.objects.filter(pk__in=message_ids, member_id=member_id, sender=Message.Sender.OWNER,
                                    delivered_at__isnull=True).exclude(channel=Message.Channel.EMAIL)
        ids = list(qs.values_list("pk", flat=True))
        if not ids:
            return []
        now = timezone.now()
        Message.objects.filter(pk__in=ids, delivered_at__isnull=True).update(delivered_at=now)
        member = Member.objects.filter(pk=member_id).first()
        if member is not None:
            events.admin_read(member, "member", "delivered", ids, now)
    return ids
