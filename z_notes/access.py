"""
Who may see and change a note (specs/v19.md §2, §3.3). One audience rule, used by REST filters, live recipients and
(later) file access and the task `source.kind = note` check.

`audience(note)` = the creator + the owner (`share_owner`, `team`, or a non-private note of a member who left) + each
active named member (`people`) + every active member (`team`). Only members of the note's own company count (a member
moved to another company drops out at once, L53), and only active ones (a member who leaves drops out at once).

The owner never sees a member's private note (same spirit as D3 and direct chats). A member who left: their private
notes stay hidden; their `people` / `team` notes stay, the owner sees them and may edit, re-share and delete them (the
only exception to "creator only", Q3).
"""
from __future__ import annotations

from typing import Any

from django.db.models import F, Q, QuerySet

from .models import Note, NoteShare
from .viewer import Viewer


def owner_subject(owner_id: int) -> str:
    return f"o{owner_id}"


def member_subject(member_id: int) -> str:
    return f"m{member_id}"


def _left_q() -> Q:
    """A member-made note whose creator is gone (row deleted, inactive, or moved to another company)."""
    return Q(created_by_kind=Note.By.MEMBER) & (
        Q(created_by_member__isnull=True) | Q(created_by_member__is_active=False)
        | ~Q(created_by_member__owner_id=F("owner_id"))
    )


def visible(viewer: Viewer, tombstones: bool = False) -> QuerySet[Note]:
    """The notes this viewer may read (with `tombstones`: also deleted ones it could read, for syncs)."""
    qs = Note.objects.filter(owner_id=viewer.owner_id)
    if not tombstones:
        qs = qs.filter(deleted_at__isnull=True)
    if viewer.kind == "owner":
        return qs.filter(
            Q(created_by_kind=Note.By.OWNER)
            | Q(share_mode=Note.Share.TEAM)
            | Q(share_mode=Note.Share.PEOPLE, share_owner=True)
            | (~Q(share_mode=Note.Share.PRIVATE) & _left_q())
        )
    member = viewer.member
    if viewer.kind != "member" or member is None or not member.is_active or member.owner_id != viewer.owner_id:
        return qs.none()
    shared = NoteShare.objects.filter(member_id=member.pk).values("note_id")
    return qs.filter(
        Q(created_by_member_id=member.pk, created_by_kind=Note.By.MEMBER)
        | Q(share_mode=Note.Share.TEAM)
        | Q(share_mode=Note.Share.PEOPLE, pk__in=shared)
    )


def is_left(note: Note) -> bool:
    if note.created_by_kind != Note.By.MEMBER:
        return False
    m = note.created_by_member
    return m is None or not m.is_active or m.owner_id != note.owner_id


def is_creator(viewer: Viewer, note: Note) -> bool:
    if viewer.kind == "owner":
        return note.created_by_kind == Note.By.OWNER and note.owner_id == viewer.owner_id
    return (note.created_by_kind == Note.By.MEMBER and viewer.member is not None
            and note.created_by_member_id == viewer.member_id and note.owner_id == viewer.owner_id)


def may_manage(viewer: Viewer, note: Note) -> bool:
    """Change sharing, delete: the creator; the owner for a non-private note of a member who left (Q3)."""
    if is_creator(viewer, note):
        return True
    return viewer.kind == "owner" and note.share_mode != Note.Share.PRIVATE and is_left(note)


def may_edit(viewer: Viewer, note: Note) -> bool:
    """Title, body, items, link, ticks: the managers, and everyone in the audience when the creator allowed it."""
    return may_manage(viewer, note) or bool(note.can_edit)


def audience(note: Note) -> list[str]:
    """Live subjects that may read this note now (§3.3)."""
    from z_devices.models import Member

    out: list[str] = []
    owner = owner_subject(note.owner_id)
    if note.created_by_kind == Note.By.OWNER:
        out.append(owner)
    else:
        m = note.created_by_member
        if m is not None and m.is_active and m.owner_id == note.owner_id:
            out.append(member_subject(m.pk))
        if note.share_mode != Note.Share.PRIVATE and (note.share_owner or note.share_mode == Note.Share.TEAM
                                                      or is_left(note)):
            out.append(owner)
    active = Member.objects.filter(owner_id=note.owner_id, is_active=True)
    if note.share_mode == Note.Share.TEAM:
        out += [member_subject(i) for i in active.order_by("pk").values_list("pk", flat=True)]
    elif note.share_mode == Note.Share.PEOPLE:
        ids = NoteShare.objects.filter(note_id=note.pk).values("member_id")
        out += [member_subject(i) for i in active.filter(pk__in=ids).order_by("pk").values_list("pk", flat=True)]
    return list(dict.fromkeys(out))


def in_audience(note: Note, subject: str) -> bool:
    return subject in audience(note)


def owner_reads(note: Note) -> bool:
    """The owner is in the note's audience. False = DR7 for notes (DECISIONS L69(a)): its new files never go to Google
    Drive (registration `private_note`, and the attach check of wave 14 finding 5)."""
    return owner_subject(note.owner_id) in audience(note)


def note_for_task(viewer: Viewer, note_id: Any) -> Note | None:
    """For the task `source.kind = note` check (§3.4, BD9): the note when the caller is in its audience."""
    try:
        pk = int(note_id)
    except (TypeError, ValueError):
        return None
    return visible(viewer).filter(pk=pk).first()


def member_ids_of_company(owner_id: int, ids: list[int]) -> list[int]:
    from z_devices.models import Member

    found = set(Member.objects.filter(owner_id=owner_id, is_active=True, pk__in=ids).values_list("pk", flat=True))
    return [i for i in ids if i in found]



def notes_of_file(file_id: Any) -> list[int]:
    """The notes a chat file sits in: as a file in the note (`NoteFile`) or as its drawing's PNG (`NoteInk`)."""
    from .models import NoteFile, NoteInk

    ids = list(NoteFile.objects.filter(file_id=file_id).values_list("note_id", flat=True))
    ids += list(NoteInk.objects.filter(png_file_id=file_id).values_list("note_id", flat=True))
    return list(dict.fromkeys(ids))


def file_access(f: Any, *, owner: Any = None, member: Any = None) -> bool | None:
    """BD5a (§6), called by `z_chat.files.owner_may_get` / `member_may_get` before their "own file" fallback: a note's
    file is reachable by `audience(note)` only (a live, non-deleted note the caller may read). None = the file is in
    no note, so z_chat's own rules decide. The sender of a file loses it too once they leave the note's audience."""
    note_ids = notes_of_file(f.pk)
    if not note_ids:
        return None
    if member is not None:
        viewer = Viewer("member", member.owner, member, "member")
    elif owner is not None:
        viewer = Viewer("owner", owner)
    else:
        return False
    if viewer.owner_id != f.owner_id:
        return False
    return visible(viewer).filter(pk__in=note_ids).exists()
