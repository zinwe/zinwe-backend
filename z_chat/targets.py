"""
Where a file is registered to go (v1.8 FILE-02, spec v18 §3.6; item Z3b).

A register call (`POST {P}` on the owner, PC and member file prefixes) may name its `target`:

- `{"kind": "group", "id": <group id>}`
- `{"kind": "direct", "id": <conversation id>}` (a member's direct chat; the owner never reaches one: 404)
- `{"kind": "admin", "id": <member id>}` from the owner; `{"kind": "admin", "id": null}` from a member (their chat
  with the owner)
- `{"kind": "task", "id": <task id>}`
- `{"kind": "new_task", "personal": true|false}`: files picked on the add-task sheet before the task exists
- `{"kind": "note", "id": <note id>}` (v1.9 BD5b, specs/v19.md §6): a note the caller may edit (not a Secret card).
  A note the owner can't read (a member's private note, or one shared with named people but not the owner) is the
  DR7 case of notes (DECISIONS L69(a)): its new files stay on the sender's PC, as for a private task.

The caller must be able to post there (the same checks as the line, attach or create call), else 404 (nothing about
the place leaks). The answer is a `z_drive.rules.Target` for `decide()` (DR7: a direct chat, a `private` personal task
and a new personal task never go to Drive) plus the `target_*` fields the row keeps, so `files.bind` can check the
attach later.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from z_drive.rules import Target

BAD_TARGET = "Send target as {kind, id}: group, direct, admin, task, new_task or note."
NOTE_RISKY = "This type of file can't go in a note."
BAD_PERSONAL = "Say whether the new task is personal (true or false)."
NOT_FOUND = "Not found."


class TargetRefused(Exception):
    """400 on `target`, or 404 (the caller can't post there)."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message

    def body(self) -> dict[str, Any]:
        return {"detail": self.message} if self.status == 404 else {"target": [self.message]}


@dataclass(frozen=True)
class Resolved:
    target: Target
    fields: dict[str, Any]  # target_kind / target_id / target_personal for the ChatFile row

    @property
    def is_task(self) -> bool:
        return self.target.kind in ("task", "new_task")

    @property
    def is_note(self) -> bool:
        return self.target.kind == "note"


def _id(raw: dict[str, Any]) -> int:
    value = raw.get("id")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise TargetRefused(400, BAD_TARGET)
    return value


def _gone() -> TargetRefused:
    return TargetRefused(404, NOT_FOUND)


def resolve(raw: Any, actor: Any) -> Resolved:
    """`actor` = a `z_devices.task_service.Actor` (owner, a PC with its member, or a member session)."""
    from . import services

    if not isinstance(raw, dict):
        raise TargetRefused(400, BAD_TARGET)
    kind = raw.get("kind")
    owner = actor.owner
    member = actor.member
    if kind == "note":
        return _note(raw, actor)
    if kind in ("group", "direct"):
        conv_id = _id(raw)
        if actor.is_owner:
            if kind == "direct":
                raise _gone()  # the owner never reaches a direct chat, whatever its id
            conv = services.group_for_owner(owner, conv_id)
            if conv is None:
                raise _gone()
            row = None
        else:
            if member is None:
                raise _gone()
            found = services.conversation_for_member(member, conv_id)
            if found is None or found[0].kind != kind:
                raise _gone()
            conv, row = found
        if not services.can_post(conv, row, None if actor.is_owner else member):
            raise _gone()
        return Resolved(Target(kind, conv.pk), {"target_kind": kind, "target_id": conv.pk})
    if kind == "admin":
        if actor.is_owner:
            member_id = _id(raw)
            from z_devices.models import Member

            if not Member.objects.filter(owner=owner, pk=member_id, is_active=True).exists():
                raise _gone()
            return Resolved(Target("admin", member_id), {"target_kind": "admin", "target_id": member_id})
        if member is None:
            raise _gone()
        given = raw.get("id")
        if given is not None and given != member.pk:
            raise _gone()
        return Resolved(Target("admin", None), {"target_kind": "admin", "target_id": None})
    if kind == "task":
        from z_devices import task_service
        from z_devices.models import Task

        task_id = _id(raw)
        try:
            task = task_service._file_task(actor, task_id)
        except (task_service.TaskNotFound, task_service.TaskForbidden):
            raise _gone() from None
        private = task.kind == Task.Kind.PERSONAL and task.visibility == Task.Visibility.PRIVATE
        return Resolved(Target("task", task.pk, private=private), {"target_kind": "task", "target_id": task.pk})
    if kind == "new_task":
        personal = raw.get("personal")
        if not isinstance(personal, bool):
            raise TargetRefused(400, BAD_PERSONAL)
        # The owner makes assigned tasks only (owners have no personal tasks, L45); a member makes personal ones only.
        if personal == actor.is_owner:
            raise _gone()
        return Resolved(Target("new_task", None, personal=personal),
                        {"target_kind": "new_task", "target_id": None, "target_personal": personal})
    raise TargetRefused(400, BAD_TARGET)


def _note(raw: dict[str, Any], actor: Any) -> Resolved:
    """v1.9 BD5b (specs/v19.md §6): a note the caller may add files to: in its audience, alive, not a Secret card, and
    editable by the caller (the same checks as `POST /api/notes/<id>/files/`); anything else 404. `private` = the
    owner is not in the note's audience (DECISIONS L69(a), DR7): such a note's new files never go to Google Drive."""
    from z_notes.access import audience, may_edit, owner_subject
    from z_notes.models import Note
    from z_notes.services import get_note
    from z_notes.viewer import Viewer

    note_id = _id(raw)
    if actor.is_owner:
        viewer = Viewer("owner", actor.owner)
    elif actor.member is None:
        raise _gone()
    else:
        viewer = Viewer("member", actor.owner, actor.member, "device" if actor.device is not None else "member")
    note = get_note(viewer, note_id)
    if note is None or note.kind == Note.Kind.SECRET or not may_edit(viewer, note):
        raise _gone()
    private = owner_subject(note.owner_id) not in audience(note)
    return Resolved(Target("note", note.pk, private=private), {"target_kind": "note", "target_id": note.pk})
