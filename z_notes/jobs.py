"""
The hourly notes clean-up (`run_jobs`, specs/v19.md §4.5, §4.6, §12):
- wipe every Secret card past its auto-delete (expiry, or 10 minutes after a view-once card's first view): blob null,
  note deleted, `note.removed` (reason `expired`) to its audience. Reads already answer 410 before this runs;
- delete note tombstones (deleted notes, whose text was blanked at delete) and removal tombstones older than 90 days,
  together with a deleted card's reveal log rows ("who looked" stays readable to the creator for those 90 days);
- delete reveal log rows older than 1 year.

Counts only in the summary (never a title or value).

Not here yet: §3.3's 30-day purge of a removed member's private notes needs the time the member was turned off,
which no model records today (see the be-notes report).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from django.db import transaction
from django.utils import timezone

from . import secrets
from .models import Note, NoteRemoval, SecretReveal
from .services import TOMBSTONE_KEEP


@dataclass
class NotesJobResult:
    wiped: int = 0
    tombstones: int = 0
    removals: int = 0
    reveals: int = 0

    def summary(self) -> str:
        return (f"{self.wiped} Secret card(s) wiped, {self.tombstones} note tombstone(s) and {self.removals} removal "
                f"tombstone(s) older than {TOMBSTONE_KEEP.days} days deleted, {self.reveals} reveal log row(s) "
                f"deleted")


def run(now: datetime | None = None) -> NotesJobResult:
    now = now or timezone.now()
    result = NotesJobResult(wiped=secrets.wipe_due(now))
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
