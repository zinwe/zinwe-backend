"""
`emit()`: write one outbox row per recipient inside the caller's transaction (contract `core.md` §3.14).

Rules (core §3.14, §13 F5a):
- Rows go in **inside** the caller's transaction, with `pg_notify('zinwe_live', <max id>)` in it too: PostgreSQL
  sends a NOTIFY only on commit, so an event exists only if the change committed. Never from `on_commit`: an emit
  outside a real atomic block is refused (raises in the test run, logged in production and written anyway).
- The inserts run in a savepoint (X-02): a failed insert never aborts the caller's transaction. `emit` never raises
  into the caller, except the strict checks in the test run (privacy guard, outside a transaction).
- Switches: company off or no team chat module -> nothing is written; control rows are always written (core §3.7).
- Big events (R5): more than 200 recipients, or one recipient's data over 16 KB -> `fetch: true` and `data` cut to the
  id keys, for the types listed in core §3.6 only.
- Privacy guard (core §3.14 (a)-(c)): a row about a direct chat, a `private` personal task, or an admin chat line about
  one, addressed to an owner subject `o…` -> raises in the test run, logged and dropped elsewhere.
- v1.9 notes (specs/v19.md §7): guard (d) a row to a subject outside the `audience` the caller passes; guard (e) any
  row whose rendered data holds a key named `fields` (a Secret card's values never ride an event, X-13). Both raise in
  the test run, log and drop elsewhere. `force_fetch` writes rows already cut to their ids (`fetch: true`).
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Iterable

from django.conf import settings
from django.db import connection, transaction

logger = logging.getLogger("zinwe.live")

NOTIFY_CHANNEL = "zinwe_live"
MAX_RECIPIENTS = 200          # R5
MAX_DATA_BYTES = 16 * 1024    # R5

# core §3.6 (X-08): the only types that may be cut to their id keys.
FETCH_TYPES = frozenset({
    "task.upsert", "chat.message.new", "chat.message.edited", "chat.conversation.upsert",
    "admin_chat.message.new", "admin_chat.message.updated", "task.chat.message.new",
    "note.upsert",  # v1.9 (specs/v19.md §18: core §3.6 cut types += note.upsert -> GET /api/notes/<id>/)
})
# core §3.7 "Owner hints and control": never replayed, written whatever the switches say.
CONTROL_TYPES = frozenset({"session.revoked", "member.closed", "company.closed", "live.off"})
# The v1.7 event table (core §3.7, + `admin_chat.message.deleted` from C45 / DECISIONS L70). `emit` refuses any other
# name (strict in the test run, logged elsewhere), so a new event is added here and in the contract together.
EVENT_TYPES = frozenset({
    "chat.message.new", "chat.message.edited", "chat.message.deleted", "chat.read", "chat.conversation.upsert",
    "chat.conversation.removed", "chat.settings",
    "admin_chat.message.new", "admin_chat.message.updated", "admin_chat.message.deleted", "admin_chat.read",
    "task.upsert", "task.removed", "task.placed", "task.chat.message.new", "task.chat.read",
    "feed.changed",
    # v1.8 (core C47, spec v18 §3.10): Drive connect / finish / disconnect / broken / rules change (z_drive.events).
    "drive.changed",
    # v1.8 (specs/v18.md §3.10, core C47 A1): G2 owner side. (G2 member side is `chat.conversation.upsert` with
    # `reason: "flags"`; be-data adds G3 and `drive.changed` / `file.drive_job` with its Drive items.)
    "chat.prefs",
    # v1.9 notes (specs/v19.md §7, §18): no plan module (notes are in every plan).
    "note.upsert", "note.removed", "note.state",
    # v1.8 (spec v18 §3.10, core C47): the owner asked a holder to move a file to Drive (z_drive.storage).
    "file.drive_job",
    # v2.0 (specs/v20.md V5, member-api W1 / §7 item 3): the member's work day changed; a hint, refetch the Work tab.
    "work.changed",
}) | CONTROL_TYPES
# Names reserved for later releases (core §3.7 "Later", R1): no code writes them.
RESERVED_TYPES = frozenset({"todo.upsert", "todo.removed"})
# Types that stream only when the plan has the team chat module (core §3.14).
_PLAN_PREFIXES = ("chat.", "admin_chat.", "task.")

# Privacy guards (core §3.14): a row with one of these is never addressed to an owner subject.
GUARD_DIRECT_CHAT = "direct_chat"            # (a)
GUARD_PRIVATE_TASK = "private_task"          # (b)
GUARD_PRIVATE_TASK_LINE = "private_task_line"  # (c)
GUARDS = frozenset({GUARD_DIRECT_CHAT, GUARD_PRIVATE_TASK, GUARD_PRIVATE_TASK_LINE})


class LiveRuleBroken(Exception):
    """A strict rule of core §3.14 was broken (raised only in the test run, `ZINWE_LIVE_STRICT`)."""


def _strict() -> bool:
    return bool(getattr(settings, "ZINWE_LIVE_STRICT", False))


def _broken(message: str) -> None:
    if _strict():
        raise LiveRuleBroken(message)
    logger.error("live: %s", message)


def in_real_transaction() -> bool:
    """Inside a `transaction.atomic()` the code opened (a test case's own wrapping blocks don't count), i.e. not in
    autocommit and not in an `on_commit` callback (F-05a)."""
    if not connection.in_atomic_block:
        return False
    return any(not getattr(block, "_from_testcase", False) for block in connection.atomic_blocks)


def _size(data: Any) -> int:
    return len(json.dumps(data, separators=(",", ":"), default=str).encode())


def _notify(max_id: int | None) -> None:
    """`pg_notify` in the caller's transaction (sent on commit only). SQLite: the live process polls instead."""
    if connection.vendor != "postgresql" or not max_id:
        return
    with connection.cursor() as cur:
        cur.execute("SELECT pg_notify(%s, %s)", [NOTIFY_CHANNEL, str(max_id)])


def notify_control(payload: dict[str, Any]) -> None:
    """A control sent as a NOTIFY payload only (`c:{...}`, core §3.14): used when the rows would be deleted in the
    same transaction (account delete). No-op on SQLite (the live process's 10-minute session recheck covers it)."""
    if connection.vendor != "postgresql":
        return
    try:
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute("SELECT pg_notify(%s, %s)", [NOTIFY_CHANNEL, "c:" + json.dumps(payload, separators=(",", ":"))])
    except Exception:  # noqa: BLE001 -- never into the caller; the recheck closes the sockets later
        logger.exception("live: control notify failed")


def _streams(owner_id: int, type: str) -> bool:
    from . import switch

    if not switch.company_on(owner_id):
        return False
    if type.startswith(_PLAN_PREFIXES):
        from django.contrib.auth import get_user_model

        owner = get_user_model().objects.filter(pk=owner_id).first()
        if owner is None or not switch.plan_has_live(owner):
            return False
    return True


def _holds_key(data: Any, key: str, depth: int = 0) -> bool:
    """Guard (e): does any dict inside `data` have this key?"""
    if depth > 32:
        return False
    if isinstance(data, dict):
        return key in data or any(_holds_key(v, key, depth + 1) for v in data.values())
    if isinstance(data, (list, tuple)):
        return any(_holds_key(v, key, depth + 1) for v in data)
    return False


def emit(owner_id: int, type: str, recipients: Iterable[str], render: Callable[[str], dict | None],
         ref: str = "", ids: dict | None = None, *, guard: str = "", audience: Iterable[str] | None = None,
         force_fetch: bool = False) -> int:
    """
    Write one `LiveEvent` per recipient (`render(recipient)` -> data; None = skip that one) and NOTIFY, inside the
    caller's transaction. Returns how many rows were written. `ref` = what the rows are about (for delete scrubs);
    `ids` = the id keys kept when a row is cut to `fetch: true`; `guard` = a privacy guard of core §3.14 that applies to
    this object (its rows never go to an `o…` subject); `audience` = the only subjects this object may reach (guard d,
    v1.9 notes); `force_fetch` = every row is written cut (`fetch: true`, data = what `render` returns: ids and a
    label only, X-13).
    """
    if guard and guard not in GUARDS:
        raise ValueError(f"unknown live guard {guard!r}")
    if type in RESERVED_TYPES:
        _broken(f"{type} is a reserved event name in v1.7")
        return 0
    if type not in EVENT_TYPES:
        _broken(f"{type} is not in the event table (core §3.7): add it to EVENT_TYPES with its contract row")
        return 0
    if not in_real_transaction():
        _broken(f"emit({type}) outside a transaction: call it inside the saving transaction, never from on_commit")
    try:
        control = type in CONTROL_TYPES
        if not control and not _streams(owner_id, type):
            return 0
        subjects = list(dict.fromkeys(r for r in recipients if r))
        if guard:
            leaked = [s for s in subjects if s.startswith("o")]
            if leaked:
                _broken(f"privacy guard {guard}: {type} ({ref}) addressed to the owner {leaked}")
                subjects = [s for s in subjects if not s.startswith("o")]
        if audience is not None:
            allowed = set(audience)
            outside = [s for s in subjects if s not in allowed]
            if outside:
                _broken(f"audience guard (d): {type} ({ref}) addressed outside its audience {outside}")
                subjects = [s for s in subjects if s in allowed]
        if not subjects:
            return 0
        cut_all = type in FETCH_TYPES and len(subjects) > MAX_RECIPIENTS and ids is not None
        rows = []
        from .models import LiveEvent

        for subject in subjects:
            if cut_all:
                data, fetch = dict(ids or {}), True
            else:
                data = render(subject)
                if data is None:
                    continue
                fetch = bool(force_fetch)
                if not fetch and type in FETCH_TYPES and ids is not None and _size(data) > MAX_DATA_BYTES:
                    data, fetch = dict(ids), True
            if _holds_key(data, "fields"):
                _broken(f"fields guard (e): {type} ({ref}) data holds a 'fields' key; row dropped")
                continue
            rows.append(LiveEvent(owner_id=owner_id, recipient=subject, type=type, ref=ref[:32], data=data,
                                  fetch=fetch))
        if not rows:
            return 0
        with transaction.atomic():  # a savepoint inside the caller's transaction (X-02)
            made = LiveEvent.objects.bulk_create(rows)
            ids_made = [r.pk for r in made if r.pk is not None]
            _notify(max(ids_made) if ids_made else None)
        return len(rows)
    except LiveRuleBroken:
        raise
    except Exception:  # noqa: BLE001 -- the change commits without its event; clients catch up by their safety poll
        logger.exception("live: emit(%s) failed", type)
        return 0


# --- delete scrubs (core §3.14, X-03) --------------------------------------------------------------------------------


def _blank_file(file: Any) -> Any:
    return None if file else file


def scrub(ref: str, change: Callable[[dict[str, Any]], bool], recipients: Iterable[str] | None = None) -> int:
    """Apply `change(data)` to every outbox row with this `ref` (found by the indexed column, never by a JSON lookup,
    F-13), only those rows addressed to `recipients` when given; saves the rows it changed. Returns how many."""
    from .models import LiveEvent

    n = 0
    rows = LiveEvent.objects.filter(ref=ref)
    if recipients is not None:
        rows = rows.filter(recipient__in=list(recipients))
    for row in rows.only("id", "data"):
        data = row.data if isinstance(row.data, dict) else None
        if data is not None and change(data):
            LiveEvent.objects.filter(pk=row.pk).update(data=data)
            n += 1
    return n


def scrub_chat_line(line_id: int, reply_ids: Iterable[int] = ()) -> int:
    """A team chat line was deleted for everyone: blank its text and file in earlier rows, and the quote of it in the
    rows of the lines that replied to it."""

    def line(data: dict[str, Any]) -> bool:
        body = data.get("line")
        if not isinstance(body, dict):
            return False
        body["body"] = ""
        body["file"] = _blank_file(body.get("file"))
        return True

    def quote(data: dict[str, Any]) -> bool:
        body = data.get("line")
        reply = body.get("reply_to") if isinstance(body, dict) else None
        if not isinstance(reply, dict) or reply.get("id") != line_id:
            return False
        reply["body"] = ""
        return True

    n = scrub(f"chat:{line_id}", line)
    for reply_id in reply_ids:
        n += scrub(f"chat:{reply_id}", quote)
    return n


def scrub_chat_lines(line_ids: Iterable[int]) -> int:
    """A whole group was deleted: blank the text and file of every one of these lines in earlier rows, in one pass
    over the rows found by `ref` (chunks of 500 refs; never a JSON lookup, F-13)."""
    from .models import LiveEvent

    refs = [f"chat:{i}" for i in line_ids]
    n = 0
    for start in range(0, len(refs), 500):
        changed = []
        for row in LiveEvent.objects.filter(ref__in=refs[start:start + 500]).only("id", "data"):
            body = row.data.get("line") if isinstance(row.data, dict) else None
            if isinstance(body, dict):
                body["body"] = ""
                body["file"] = _blank_file(body.get("file"))
                if isinstance(body.get("reply_to"), dict):
                    body["reply_to"]["body"] = ""
                changed.append(row)
        # One UPDATE per 500 rows (not one a row): a busy group is lines x recipients rows inside the DELETE request.
        LiveEvent.objects.bulk_update(changed, ["data"], batch_size=500)
        n += len(changed)
    return n


def scrub_conversation(conversation_id: int) -> int:
    """The `last` preview of a conversation in every `chat.conversation.upsert` row of it (over-blanking only costs
    the client a reload)."""

    def last(data: dict[str, Any]) -> bool:
        conv = data.get("conversation")
        preview = conv.get("last") if isinstance(conv, dict) else None
        if not isinstance(preview, dict) or not preview.get("text"):
            return False
        preview["text"] = ""
        return True

    return scrub(f"conv:{conversation_id}", last)


def scrub_admin_line(message_id: int) -> int:
    """An admin chat line's text and file in earlier rows (also its task thread rows, which share the ref)."""

    def message(data: dict[str, Any]) -> bool:
        msg = data.get("message")
        if isinstance(msg, dict):  # admin_chat.message.*: MessageJSON
            msg["title"] = ""
            msg["body"] = None
            msg["file"] = _blank_file(msg.get("file"))
            return True
        line = data.get("line")
        if isinstance(line, dict):  # task.chat.message.new: the same Message as a task thread line
            line["body"] = ""
            return True
        return False

    return scrub(f"admin:{message_id}", message)
