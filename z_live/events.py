"""
One helper per event type (contract `core.md` §3.7, §3.14; `tasks.md` §8). Each knows its recipients and renders the
payload for each one with the function REST uses for that viewer. Lanes call these inside the transaction that saved
the change (K5: chat and admin chat; D7: tasks); never from `on_commit`.

Subjects: `o<owner id>` for the owner (every browser and the Business app), `m<member id>` for a member (their PC,
phones and member web share one stream, core §3.2). `m…` rows use the member REST shape (`route="member"`, X-12).

A member's subject stays `m<id>` when staff move them to another company (L53), while their rows in the old company's
chats and tasks stay behind. So every audience keeps only members of the object's own company (as REST does:
`conversation__owner_id=member.owner_id`), and z_live writes a row only to tickets of the row's company.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable

from django.apps import apps
from django.db import transaction

from . import publish
from .publish import GUARD_DIRECT_CHAT, GUARD_PRIVATE_TASK, GUARD_PRIVATE_TASK_LINE, emit
from .render import member_request, member_subject, owner_request, owner_subject, parse_subject


def _push(name: str, *args: Any) -> None:
    """Queue the member phone push for this event (BE-04, `z_apps.member_feed`), sent after commit. Pushes don't
    depend on the company's live switch. In a savepoint and never raising: a push must not fail the write."""
    import logging

    try:
        from z_apps import member_feed

        with transaction.atomic():
            getattr(member_feed, name)(*args)
    except Exception:  # noqa: BLE001
        from django.conf import settings

        if getattr(settings, "ZINWE_LIVE_STRICT", False):  # the test run: a broken push builder fails the test
            raise
        logging.getLogger("zinwe.apps.push").exception("Phone push for %s not queued", name)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


def _members_by_subject(member_ids: Iterable[int], owner_id: int) -> dict[str, Any]:
    Member = apps.get_model("z_devices", "Member")
    ids = list(dict.fromkeys(i for i in member_ids if i))
    return {member_subject(m.pk): m
            for m in Member.objects.select_related("owner").filter(pk__in=ids, owner_id=owner_id)}


def _of_company(owner_id: int, member_ids: Iterable[int]) -> list[int]:
    """The ids (order kept) of members who belong to company `owner_id` now."""
    Member = apps.get_model("z_devices", "Member")
    ids = list(dict.fromkeys(i for i in member_ids if i))
    if not ids:
        return []
    here = set(Member.objects.filter(pk__in=ids, owner_id=owner_id).values_list("pk", flat=True))
    return [i for i in ids if i in here]


# --- team chat (z_chat) ------------------------------------------------------------------------------------------


def _chat_rows(conv: Any) -> dict[str, Any]:
    """subject -> ConversationMember row of every member still in the chat (and still in its company, L53)."""
    return {member_subject(p.member_id): p
            for p in conv.people.select_related("member__owner").filter(left_at__isnull=True,
                                                                         member__owner_id=conv.owner_id)}


def _chat_audience(conv: Any) -> tuple[list[str], dict[str, Any]]:
    from z_chat.models import Conversation

    rows = _chat_rows(conv)
    subjects = ([owner_subject(conv.owner_id)] if conv.kind == Conversation.Kind.GROUP else []) + list(rows)
    return subjects, rows


def _chat_guard(conv: Any) -> str:
    from z_chat.models import Conversation

    return GUARD_DIRECT_CHAT if conv.kind == Conversation.Kind.DIRECT else ""


def _line(line: Any, conv: Any, member: Any) -> dict[str, Any]:
    """Line for this viewer (`z_chat.services.line_json`); a member's file object takes the member routes (X-12)."""
    from z_chat import files
    from z_chat.services import line_json

    data = line_json(line, conv, member, None, None)
    if member is not None and data.get("file") is not None:
        data["file"] = files.file_json(files.file_of(line), None, route="member", viewer_member_id=member.pk)
    data.setdefault("edited_at", _iso(getattr(line, "edited_at", None)))  # DECISIONS L10 (REST has it since K5)
    return data


def _line_event(type: str, line: Any, extra: dict[str, Any], sender_only: Iterable[str] = ()) -> int:
    """`sender_only`: keys of `extra` that only the line's sender sees (core C49: `client_ref`); null for the rest."""
    conv = line.conversation
    subjects, rows = _chat_audience(conv)
    sender = (owner_subject(conv.owner_id) if line.sender_member_id is None
              else member_subject(line.sender_member_id))

    def render(subject: str) -> dict[str, Any]:
        row = rows.get(subject)
        mine = {k: (extra[k] if subject == sender else None) for k in sender_only}
        return {"conversation_id": conv.pk, **extra, **mine, "line": _line(line, conv, row.member if row else None)}

    return emit(conv.owner_id, type, subjects, render, ref=f"chat:{line.pk}",
                ids={"conversation_id": conv.pk, "line_id": line.pk}, guard=_chat_guard(conv))


def chat_line_new(line: Any, client_ref: str | None = None) -> int:
    conv = line.conversation
    _push("chat_line", line)
    # core C49: `client_ref` is echoed to its sender only (null in every other subject's row).
    return _line_event("chat.message.new", line, {"kind": conv.kind, "client_ref": client_ref or None},
                       sender_only=("client_ref",))


def chat_line_edited(line: Any) -> int:
    return _line_event("chat.message.edited", line, {})


def chat_line_file_state(line: Any) -> int:
    """v1.8 G3 (spec v18 §3.10, core C47): the line's file changed state (stop, gone, Drive ready / failed / missing).
    Same audience and guard as an edit (never the owner for a direct chat); `reason: "file_state"` tells clients to
    apply only `line.file`, by its `state_at`, and never to show "edited"."""
    return _line_event("chat.message.edited", line, {"reason": "file_state"})


def chat_line_deleted(line: Any) -> int:
    """Deleted for everyone: the event, then the text scrubbed from earlier rows (line, reply quotes, previews)."""
    from z_chat.models import ChatMessage

    conv = line.conversation
    subjects, _ = _chat_audience(conv)
    n = emit(conv.owner_id, "chat.message.deleted", subjects,
             lambda _s: {"conversation_id": conv.pk, "line_id": line.pk, "deleted_at": _iso(line.deleted_at)},
             ref=f"chat:{line.pk}", guard=_chat_guard(conv))
    replies = list(ChatMessage.objects.filter(reply_to_id=line.pk).values_list("pk", flat=True))
    publish.scrub_chat_line(line.pk, replies)
    publish.scrub_conversation(conv.pk)
    return n


def chat_read(conv: Any, member_or_none: Any) -> int:
    """Someone's read mark moved: everyone in the chat (for "seen by") and the reader's own other devices."""
    from z_chat.services import owner_name

    subjects, rows = _chat_audience(conv)
    if member_or_none is None:
        reader = {"kind": "owner", "member_id": None, "name": owner_name(conv.owner)}
        read_at = conv.owner_last_read_at
    else:
        row = rows.get(member_subject(member_or_none.pk))
        reader = {"kind": "member", "member_id": member_or_none.pk, "name": member_or_none.name}
        read_at = row.last_read_at if row is not None else None
        if member_subject(member_or_none.pk) not in subjects and member_or_none.owner_id == conv.owner_id:
            subjects.append(member_subject(member_or_none.pk))
    return emit(conv.owner_id, "chat.read", subjects,
                lambda _s: {"conversation_id": conv.pk, "reader": reader, "read_at": _iso(read_at)},
                ref=f"conv:{conv.pk}", guard=_chat_guard(conv))


def chat_conversation_upsert(conv: Any, extra_members: Iterable[Any] = ()) -> int:
    """Made, renamed, new icon, announce, people added / removed (for those still in), direct chat started."""
    from z_chat.services import conversation_json, group_json

    subjects, rows = _chat_audience(conv)
    for m in extra_members:
        if getattr(m, "owner_id", conv.owner_id) != conv.owner_id:
            continue
        s = member_subject(m.pk)
        if s not in subjects:
            subjects.append(s)

    def render(subject: str) -> dict[str, Any] | None:
        kind = parse_subject(subject)
        if kind is None:
            return None
        if kind[0] == "o":
            return {"conversation": group_json(conv, owner_request(conv.owner))}
        row = rows.get(subject)
        if row is None:
            row = conv.people.select_related("member__owner").filter(member_id=kind[1],
                                                                     member__owner_id=conv.owner_id).first()
        if row is None:
            return None
        return {"conversation": conversation_json(conv, row, row.member, member_request(row.member))}

    return emit(conv.owner_id, "chat.conversation.upsert", subjects, render, ref=f"conv:{conv.pk}",
                ids={"conversation_id": conv.pk}, guard=_chat_guard(conv))


def chat_conversation_removed(conv: Any, members: Iterable[Any], reason: str) -> int:
    """A group deleted, or these members removed / left. The owner gets it only when a group is deleted."""
    from z_chat.models import Conversation

    subjects = [member_subject(m.pk) for m in members if getattr(m, "owner_id", conv.owner_id) == conv.owner_id]
    if reason == "deleted" and conv.kind == Conversation.Kind.GROUP:
        subjects.insert(0, owner_subject(conv.owner_id))
    return emit(conv.owner_id, "chat.conversation.removed", subjects,
                lambda _s: {"conversation_id": conv.pk, "reason": reason}, ref=f"conv:{conv.pk}",
                guard=_chat_guard(conv))


def chat_member_flags(conv: Any, row: Any) -> int:
    """
    v1.8 G2 (specs/v18.md §3.10, core C47 A1): a member changed pinned, muted or "mark as unread" on one device
    (`set_member_flags`): `chat.conversation.upsert` with `reason: "flags"` to that member's own subject only, so
    their other devices follow. A conversation snapshot (ConversationJSON as REST gives it), not a read mark: "mark as
    unread" moves `last_read_at` back on purpose. Never the owner (these are the member's own list flags; a direct
    chat also keeps guard (a)).
    """
    from z_chat.services import conversation_json

    member = row.member
    if member.owner_id != conv.owner_id:  # staff moved them to another company (L53): nothing to sync here
        return 0
    subject = member_subject(member.pk)
    return emit(conv.owner_id, "chat.conversation.upsert", [subject],
                lambda _s: {"conversation": conversation_json(conv, row, member, member_request(member)),
                            "reason": "flags"},
                ref=f"conv:{conv.pk}", ids={"conversation_id": conv.pk}, guard=_chat_guard(conv))


def chat_prefs(owner: Any, data: dict[str, list[str]] | None = None) -> int:
    """
    v1.8 G2, owner side (specs/v18.md §3.10, core C47 A1): the owner's chat list settings changed (`PUT
    /api/chat/prefs/`, or a group PATCH with `pinned` / `muted`): `chat.prefs` to `o<id>` only, data = `owner_prefs()`
    (`{"pins", "muted", "marked"}`), the same answer `GET /api/chat/prefs/` gives. Callers send it only when that
    answer really changed, and may pass the answer they already read.
    """
    from z_chat.services import owner_prefs

    data = owner_prefs(owner) if data is None else data
    return emit(owner.pk, "chat.prefs", [owner_subject(owner.pk)], lambda _s: dict(data), ref=f"prefs:{owner.pk}")


def chat_settings(owner: Any) -> int:
    """The owner changed `allow_member_dm` / `allow_files`: the owner and every active member."""
    from z_chat.services import settings_for

    row = settings_for(owner)
    Member = apps.get_model("z_devices", "Member")
    subjects = [owner_subject(owner.pk)] + [
        member_subject(pk) for pk in Member.objects.filter(owner=owner, is_active=True).values_list("pk", flat=True)
    ]
    data = {"allow_member_dm": row.allow_member_dm, "allow_files": row.allow_files}
    return emit(owner.pk, "chat.settings", subjects, lambda _s: dict(data), ref=f"settings:{owner.pk}")


# --- admin chat (z_devices.Message) --------------------------------------------------------------------------------


def _is_private_task(task: Any) -> bool:
    """A `private` personal task (D3). Reads the v1.7 fields when they exist (tasks B adds them)."""
    return (task is not None and getattr(task, "kind", "") == "personal"
            and getattr(task, "visibility", "") == "private")


def _message_json(message: Any, subject: str) -> dict[str, Any] | None:
    from z_devices.serializers import MessageSerializer

    kind = parse_subject(subject)
    if kind is None:
        return None
    request = owner_request(message.owner) if kind[0] == "o" else member_request(message.member)
    data = dict(MessageSerializer(message, context={"request": request}).data)
    data.setdefault("edited_at", _iso(getattr(message, "edited_at", None)))  # DECISIONS L10 (REST has it since K5)
    return data


def _admin_audience(message: Any, member_id: int | None = None) -> list[str]:
    """The owner + the line's member (`member_id` overrides it: the old member of a moved card), unless email-only."""
    from z_devices.models import Message

    member_id = message.member_id if member_id is None else member_id
    subjects = [owner_subject(message.owner_id)]
    if member_id and message.channel != Message.Channel.EMAIL and _of_company(message.owner_id, [member_id]):
        subjects.append(member_subject(member_id))
    return subjects


def _admin_guard(message: Any) -> str:
    task_id = getattr(message, "about_task_id", None)
    if not task_id:
        return ""
    return GUARD_PRIVATE_TASK_LINE if _is_private_task(message.about_task) else ""


def _admin_line(type: str, message: Any, extra: dict[str, Any], sender_only: Iterable[str] = ()) -> int:
    """`sender_only`: keys of `extra` that only the line's sender sees (core C49: `client_ref`); null for the rest."""
    from z_devices.models import Message

    sender = (owner_subject(message.owner_id) if message.sender == Message.Sender.OWNER
              else member_subject(message.member_id) if message.member_id else "")

    def render(subject: str) -> dict[str, Any] | None:
        msg = _message_json(message, subject)
        mine = {k: (extra[k] if subject == sender else None) for k in sender_only}
        return None if msg is None else {"member_id": message.member_id, "message": msg, **extra, **mine}

    return emit(message.owner_id, type, _admin_audience(message), render, ref=f"admin:{message.pk}",
                ids={"member_id": message.member_id, "message_id": message.pk}, guard=_admin_guard(message))


def admin_line_new(message: Any, client_ref: str | None = None) -> int:
    _push("admin_line", message)
    # core C49: `client_ref` is echoed to its sender only (null in the other side's row).
    return _admin_line("admin_chat.message.new", message, {"client_ref": client_ref or None},
                       sender_only=("client_ref",))


def admin_line_updated(message: Any) -> int:
    return _admin_line("admin_chat.message.updated", message, {})


def admin_line_deleted(message: Any, member_id: int | None = None) -> int:
    """
    `admin_chat.message.deleted` (core C45, DECISIONS L70): the line left `member_id`'s admin chat (default: the
    message's member), clients drop it. Either it is hard-deleted (the card of an undone approve's repeat copy) or it
    is a task card moved to someone else (reassign, an any-mode take, its undo): then `admin_line_new` for the new
    member follows. Audience as `admin_chat.message.new` for that member; data `{member_id, message_id}`. Call it
    before the row (or its task) is deleted: the privacy guard reads `about_task`.
    """
    member_id = message.member_id if member_id is None else member_id
    data = {"member_id": member_id, "message_id": message.pk}
    return emit(message.owner_id, "admin_chat.message.deleted", _admin_audience(message, member_id),
                lambda _s: dict(data), ref=f"admin:{message.pk}", guard=_admin_guard(message))


def admin_card_moved(message: Any, old_member_id: int | None) -> int:
    """A task card `Message` now belongs to another member (C45): `deleted` for the old member, then `new` for the
    new one (owner included in both, so the line moves between the owner's member chats). No phone push: a task card
    is said by the task's own push (`member_feed.admin_line` skips `Kind.TASK`)."""
    if message is None or not old_member_id or message.member_id == old_member_id:
        return 0
    return admin_line_deleted(message, old_member_id) + admin_line_new(message)


def _read_guard(ids: list[int]) -> str:
    """Guard (c) for `admin_chat.read`: any of these lines about a `private` personal task (one query)."""
    from z_devices.models import Message

    lines = Message.objects.filter(pk__in=ids, about_task__isnull=False).select_related("about_task")
    return GUARD_PRIVATE_TASK_LINE if any(_is_private_task(m.about_task) for m in lines) else ""


def admin_read(member: Any, side: str, state: str, ids: Iterable[int], at: Any = None) -> int:
    from django.utils import timezone

    id_list = sorted(set(int(i) for i in ids))
    if not id_list:
        return 0
    when = _iso(at or timezone.now())
    subjects = [owner_subject(member.owner_id), member_subject(member.pk)]
    return emit(member.owner_id, "admin_chat.read", subjects,
                lambda _s: {"member_id": member.pk, "side": side, "state": state, "ids": id_list, "at": when},
                ref=f"admin-read:{member.pk}", guard=_read_guard(id_list))


# --- tasks (payloads: tasks.md §5, §8) -----------------------------------------------------------------------------


def task_people_ids(task: Any) -> list[int]:
    """Every person on the task (the legacy `Task.member` included) who is still in the task's company (L53)."""
    ids = list(task.people.values_list("member_id", flat=True))
    if getattr(task, "member_id", None):
        ids.append(task.member_id)
    return _of_company(task.owner_id, ids)


def task_audience(task: Any, people: Iterable[int] | None = None) -> list[str]:
    """Owner (assigned; a personal task only when `owner_can_read`) + every person on the task (F-05c)."""
    subjects = [] if getattr(task, "kind", "assigned") == "personal" and getattr(task, "visibility", "") != \
        "owner_can_read" else [owner_subject(task.owner_id)]
    ids = task_people_ids(task) if people is None else _of_company(task.owner_id, people)
    return subjects + [member_subject(i) for i in ids]


def _task_guard(task: Any) -> str:
    return GUARD_PRIVATE_TASK if _is_private_task(task) else ""


def default_task_json(task: Any, request: Any, viewer_member_id: int | None) -> dict[str, Any]:
    """Task JSON for one viewer = what `GET /api/tasks/<id>/` answers them. Uses the v1.7 serializer when the task
    API is in (be-data D3), else today's `TaskSerializer` (legacy shape)."""
    try:
        from z_devices.serializers_tasks import TaskV2Serializer, v2_context  # type: ignore[import-not-found]
    except ImportError:
        from z_devices.serializers import TaskSerializer, task_context

        context = task_context(request, None, [task])
        context["viewer_member_id"] = viewer_member_id
        return dict(TaskSerializer(task, context=context).data)
    return dict(TaskV2Serializer(task, context=v2_context(request, viewer_member_id, [task])).data)


# The task lane (D7) may point this at its own renderer; signature (task, request, viewer_member_id) -> dict.
task_json: Callable[[Any, Any, int | None], dict[str, Any]] = default_task_json


def _actor_json(actor: Any) -> dict[str, Any] | None:
    if actor is None or isinstance(actor, dict):
        return actor
    kind = getattr(actor, "kind", "")
    member = getattr(actor, "member", None)
    if kind == "owner":
        from z_devices.work_tasks import owner_first_name

        return {"kind": "owner", "member_id": None, "name": owner_first_name(actor.owner)}
    return {"kind": "member", "member_id": getattr(member, "pk", None), "name": getattr(member, "name", "")}


def _task_render(task: Any, members: dict[str, Any], build: Callable[[dict[str, Any]], dict[str, Any]]) \
        -> Callable[[str], dict[str, Any] | None]:
    def render(subject: str) -> dict[str, Any] | None:
        kind = parse_subject(subject)
        if kind is None:
            return None
        if kind[0] == "o":
            body = task_json(task, owner_request(task.owner), None)
        else:
            member = members.get(subject)
            if member is None:
                return None
            body = task_json(task, member_request(member), member.pk)
        return build(body)

    return render


def task_upsert(task: Any, reason: str, actor: Any, added: Iterable[int] | None = None) -> int:
    """`task.upsert` + the member phone push (BE-04). `added` = the member ids a `people_changed` / `reassigned`
    gave the task to (only they hear "New task from …"; a reassign without it reads the newest activity)."""
    subjects = task_audience(task)
    members = _members_by_subject(task_people_ids(task), task.owner_id)
    rev = getattr(task, "rev", None)
    who = _actor_json(actor)
    render = _task_render(task, members, lambda body: {"task_id": task.pk, "rev": rev, "reason": reason,
                                                       "actor": who, "task": body})
    _push("task_changed", task, reason, who, added)
    return emit(task.owner_id, "task.upsert", subjects, render, ref=f"task:{task.pk}",
                ids={"task_id": task.pk, "rev": rev}, guard=_task_guard(task))


def task_push(task: Any, reason: str, actor: Any, added: Iterable[int] | None = None) -> None:
    """The member phone push of a task change **without** the live event, for a write path that doesn't call
    `task_upsert` because live is off for the company (be-tasks `task_events.upsert` returns at its `_streaming`
    check): phone pushes never depend on the live switch (core §5.2). Call it inside the saving transaction, instead
    of `task_upsert` (never both: that would queue the push twice)."""
    _push("task_changed", task, reason, _actor_json(actor), added)


def task_removed(task: Any, members: Iterable[Any], reason: str) -> int:
    """The people who lost it (+ the owner on delete, same visibility rule)."""
    subjects = [member_subject(i) for i in _of_company(task.owner_id, [getattr(m, "pk", m) for m in members])]
    if reason == "deleted":
        subjects = [s for s in task_audience(task, people=[]) if s.startswith("o")] + subjects
    rev = getattr(task, "rev", None)
    return emit(task.owner_id, "task.removed", subjects,
                lambda _s: {"task_id": task.pk, "rev": rev, "reason": reason}, ref=f"task:{task.pk}",
                guard=_task_guard(task))


def task_placed(task: Any, viewer_member_or_none: Any, board: str | None = None, updated_at: Any = None) -> int:
    """The viewer's Day board placement changed: that viewer's own subject only. `board` / `updated_at` default to
    the stored placement (tasks §4.4, `TaskPlacement`, be-data)."""
    viewer_id = getattr(viewer_member_or_none, "pk", None)
    if board is None:
        try:
            Placement = apps.get_model("z_devices", "TaskPlacement")
        except LookupError:
            Placement = None
        row = (Placement.objects.filter(task_id=task.pk, viewer_member_id=viewer_id).first()
               if Placement is not None else None)
        board = getattr(row, "lane", None)
        updated_at = updated_at or getattr(row, "updated_at", None)
    subject = member_subject(viewer_id) if viewer_id else owner_subject(task.owner_id)
    return emit(task.owner_id, "task.placed", [subject],
                lambda _s: {"task_id": task.pk, "board": board, "updated_at": _iso(updated_at)},
                ref=f"task:{task.pk}", guard=_task_guard(task))


def task_chat_line(line: Any) -> int:
    """A line in a task's thread (a `z_devices.Message` with `about_task`). Callers also call `admin_line_new` for
    the same line (DECISIONS L7)."""
    from z_devices.serializers import task_chat_line as line_json
    from z_devices.work_tasks import owner_first_name

    task = line.about_task
    _push("task_line", line)
    data = {"task_id": task.pk, "line": line_json(line, owner_first_name(task.owner))}
    return emit(task.owner_id, "task.chat.message.new", task_audience(task), lambda _s: data,
                ref=f"admin:{line.pk}", ids={"task_id": task.pk, "line_id": line.pk}, guard=_task_guard(task))


def task_chat_read(task: Any, member_or_none: Any, read_at: Any = None) -> int:
    from django.utils import timezone

    from z_devices.work_tasks import owner_first_name

    if member_or_none is None:
        reader = {"kind": "owner", "member_id": None, "name": owner_first_name(task.owner)}
    else:
        reader = {"kind": "member", "member_id": member_or_none.pk, "name": member_or_none.name}
    when = _iso(read_at or timezone.now())
    return emit(task.owner_id, "task.chat.read", task_audience(task),
                lambda _s: {"task_id": task.pk, "reader": reader, "read_at": when}, ref=f"task:{task.pk}",
                guard=_task_guard(task))


# --- owner hints ---------------------------------------------------------------------------------------------------


def feed_changed(owner_id: int, kinds: Iterable[str]) -> int:
    """Refresh the bell / owner feed now (no content; the feed endpoint stays the source)."""
    data = {"kinds": sorted(set(kinds))}
    return emit(owner_id, "feed.changed", [owner_subject(owner_id)], lambda _s: dict(data))


WORK_REASONS = ("state", "ask", "decision", "leave")


def work_changed(owner_id: int, member_id: int | None, reasons: Iterable[str]) -> int:
    """v2.0 (specs/v20.md V5, core §3.7): `work.changed {"reasons": [...]}` to `m<member>`, a hint with no content (the
    phone refetches W1). Inside the saving transaction; never on a plain heartbeat. No member (a bare PC) = no row."""
    if not member_id:
        return 0
    picked = sorted({r for r in reasons if r in WORK_REASONS})
    if not picked:
        return 0
    return emit(owner_id, "work.changed", [member_subject(member_id)], lambda _s: {"reasons": list(picked)})


# --- control (core §3.7, §4.4): always written, never replayed ------------------------------------------------------


def _control(owner_id: int, type: str, subject: str, data: dict[str, Any]) -> int:
    # Its own atomic block: inside the caller's transaction it is a savepoint; a revoke path that runs in autocommit
    # still writes the row with its change.
    with transaction.atomic():
        return emit(owner_id, type, [subject], lambda _s: dict(data))


def session_revoked(owner_id: int, subject: str, sids: Iterable[str], reason: str) -> int:
    return _control(owner_id, "session.revoked", subject, {"sids": list(sids), "reason": reason})


def member_closed(member: Any, reason: str) -> int:
    return _control(member.owner_id, "member.closed", member_subject(member.pk), {"reason": reason})


def company_closed(owner_id: int, reason: str) -> int:
    """`deleted`: a NOTIFY-only control (the account delete cascades over the outbox rows in the same transaction)."""
    if reason == "deleted":
        publish.notify_control({"o": owner_id, "reason": reason})
        return 0
    return _control(owner_id, "company.closed", owner_subject(owner_id), {"reason": reason})


def live_off(owner_id: int) -> int:
    """The company's switch went off: z_live closes every socket of the company with 4403."""
    return _control(owner_id, "live.off", owner_subject(owner_id), {"reason": "live_off"})
