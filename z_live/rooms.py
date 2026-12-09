"""
Typing rooms (contract `core.md` §3.9): who may type in and receive a room. Same rules as reading it. Django code,
shared by the API and the live process (which caches answers 60 s and drops them on `chat.conversation.*` /
`task.*` events for the room).

- `g<conversation id>`: a group or direct chat. The owner only for a group; a member only with an active row.

A member counts only while they belong to the room's company: staff can move a member to another company (L53) and
their old chat rows and task places stay behind.
- `a<member id>`: the admin chat between the owner and that member: the owner of that member, and that member.
- `t<task id>`: a task thread: the task's owner and its people. A personal task: the member, plus the owner only when
  `owner_can_read` (D3).
"""
from __future__ import annotations

import re
from typing import Any

ROOM_RE = re.compile(r"^([gat])([1-9][0-9]{0,18})$")


def parse(room: Any) -> tuple[str, int] | None:
    match = ROOM_RE.match(room) if isinstance(room, str) else None
    return (match.group(1), int(match.group(2))) if match else None


def members(room: str) -> dict[str, dict[str, Any]] | None:
    """subject -> the `by` block shown to others when that subject types (`{kind, member_id, name}`); None when the
    room doesn't exist."""
    from django.apps import apps

    parsed = parse(room)
    if parsed is None:
        return None
    kind, pk = parsed
    from z_devices.work_tasks import owner_first_name

    out: dict[str, dict[str, Any]] = {}
    if kind == "g":
        from z_chat.models import Conversation

        conv = Conversation.objects.select_related("owner").filter(pk=pk).first()
        if conv is None:
            return None
        if conv.kind == Conversation.Kind.GROUP:
            out[f"o{conv.owner_id}"] = _owner_by(conv.owner, owner_first_name)
        for p in conv.people.select_related("member").filter(left_at__isnull=True, member__is_active=True,
                                                             member__owner_id=conv.owner_id):
            out[f"m{p.member_id}"] = _member_by(p.member)
        return out
    if kind == "a":
        Member = apps.get_model("z_devices", "Member")
        member = Member.objects.select_related("owner").filter(pk=pk, is_active=True).first()
        if member is None:
            return None
        out[f"o{member.owner_id}"] = _owner_by(member.owner, owner_first_name)
        out[f"m{member.pk}"] = _member_by(member)
        return out
    Task = apps.get_model("z_devices", "Task")
    task = Task.objects.select_related("owner").filter(pk=pk).first()
    if task is None or getattr(task, "deleted_at", None) is not None:
        return None
    personal = getattr(task, "kind", "assigned") == "personal"
    if not personal or getattr(task, "visibility", "") == "owner_can_read":
        out[f"o{task.owner_id}"] = _owner_by(task.owner, owner_first_name)
    Member = apps.get_model("z_devices", "Member")
    ids = set(task.people.values_list("member_id", flat=True))
    if task.member_id:
        ids.add(task.member_id)
    for m in Member.objects.filter(pk__in=ids, is_active=True, owner_id=task.owner_id):
        out[f"m{m.pk}"] = _member_by(m)
    return out


def can_join(subject: str, room: str) -> bool:
    found = members(room)
    return found is not None and subject in found


def _owner_by(owner: Any, first_name: Any) -> dict[str, Any]:
    return {"kind": "owner", "member_id": None, "name": first_name(owner)}


def _member_by(member: Any) -> dict[str, Any]:
    return {"kind": "member", "member_id": member.pk, "name": (member.name or "").split(" ")[0]}
