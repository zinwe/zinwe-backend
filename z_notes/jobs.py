"""
The hourly notes clean-up (`run_jobs`, specs/v19.md §4.5, §4.6, §12):
- wipe every Secret card past its auto-delete (expiry, or 10 minutes after a view-once card's first view): blob null,
  note deleted, `note.removed` (reason `expired`) to its audience. Reads already answer 410 before this runs;
- delete note tombstones (deleted notes, whose text was blanked at delete) and removal tombstones older than 90 days,
  together with a deleted card's reveal log rows ("who looked" stays readable to the creator for those 90 days);
- delete reveal log rows older than 1 year;
- §3.3 (Lead default Q3): a member switched off (or moved to another company) keeps their private notes and private
  Secret cards 30 days from `NoteMemberOff.since` (a re-activation keeps them all), then they are deleted and wiped
  like a delete. Private notes whose creator row was deleted (nobody can ever read or restore them) go at once.
  Their `team` / `people` notes stay (the owner manages them, §3.3).

Counts only in the summary (never a title or value).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from . import secrets
from .models import Note, NoteMemberOff, NoteRemoval, SecretReveal
from .services import TOMBSTONE_KEEP, soft_delete

MEMBER_OFF_KEEP = timedelta(days=30)  # §3.3 Q3
PURGE_BATCH = 2000


@dataclass
class NotesJobResult:
    wiped: int = 0
    tombstones: int = 0
    removals: int = 0
    reveals: int = 0
    left_private: int = 0

    def summary(self) -> str:
        return (f"{self.wiped} Secret card(s) wiped, {self.tombstones} note tombstone(s) and {self.removals} removal "
                f"tombstone(s) older than {TOMBSTONE_KEEP.days} days deleted, {self.reveals} reveal log row(s) "
                f"deleted, {self.left_private} private note(s) of members who left deleted")


def run(now: datetime | None = None) -> NotesJobResult:
    now = now or timezone.now()
    result = NotesJobResult(wiped=secrets.wipe_due(now))
    result.left_private = purge_left_members(now)
    cutoff = now - TOMBSTONE_KEEP
    old_ids = list(Note.objects.filter(deleted_at__lt=cutoff).values_list("pk", flat=True)[:5000])
    with transaction.atomic():
        if old_ids:
            result.reveals += SecretReveal.objects.filter(note_id__in=old_ids).delete()[0]
            result.removals += NoteRemoval.objects.filter(note_id__in=old_ids).delete()[0]
            result.tombstones = Note.objects.filter(pk__in=old_ids).delete()[1].get("z_notes.Note", 0)
        result.removals += NoteRemoval.objects.filter(at__lt=cutoff).delete()[0]
        result.reveals += SecretReveal.objects.filter(at__lt=now - secrets.REVEAL_KEEP).delete()[0]
    return result


def _private_of_left() -> Q:
    """Live private notes (cards included) whose member creator is gone from the note's company."""
    return Q(deleted_at__isnull=True, created_by_kind=Note.By.MEMBER, share_mode=Note.Share.PRIVATE)


def purge_left_members(now: datetime | None = None) -> int:
    """§3.3 Q3: start the clock for members gone without one, stop it for members who are back, then delete and wipe
    the private notes of those gone 30 days or more (and of creators whose row was deleted). One note per
    transaction (`soft_delete`, as a delete: blob wiped, text blanked, files stopped)."""
    now = now or timezone.now()
    gone = (Note.objects.filter(_private_of_left(), created_by_member__isnull=False)
            .filter(Q(created_by_member__is_active=False) | ~Q(created_by_member__owner_id=F("owner_id")))
            .values_list("owner_id", "created_by_member_id").distinct())
    for owner_id, member_id in gone:
        NoteMemberOff.objects.get_or_create(owner_id=owner_id, member_id=member_id, defaults={"since": now})
    NoteMemberOff.objects.filter(member__is_active=True, member__owner_id=F("owner_id")).delete()  # back again

    off_30_days = Exists(NoteMemberOff.objects.filter(owner_id=OuterRef("owner_id"),
                                                      member_id=OuterRef("created_by_member_id"),
                                                      since__lte=now - MEMBER_OFF_KEEP))
    wanted = Q(created_by_member__isnull=True) | Q(off_30_days)  # creator row deleted: nobody can read or restore
    pks = list(Note.objects.filter(_private_of_left()).filter(wanted).order_by("pk")
               .values_list("pk", flat=True)[:PURGE_BATCH])
    done = 0
    for pk in pks:
        with transaction.atomic():
            note = (Note.objects.select_for_update(of=("self",)).select_related("created_by_member", "secret")
                    .filter(_private_of_left(), pk=pk).first())
            if note is None:
                continue
            member = note.created_by_member
            if member is not None and member.is_active and member.owner_id == note.owner_id:
                continue  # back since the list was made: kept
            soft_delete(note, "deleted")
            done += 1
    return done
