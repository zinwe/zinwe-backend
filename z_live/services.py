"""Housekeeping for the live outbox (contract `core.md` §8): rows older than `ZINWE_LIVE_RETENTION_HOURS` (48 h)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.db.models import Max
from django.utils import timezone


@dataclass
class CleanupResult:
    events: int = 0

    def summary(self) -> str:
        return f"{self.events} old live events deleted"


def prune() -> CleanupResult:
    """
    Hourly: delete events older than the retention. The newest row is always kept, so the live process can still tell
    a cursor that predates the kept rows (`cursor_too_old`) from one that is merely quiet (core §3.8).
    """
    from .models import LiveEvent

    hours = int(getattr(settings, "ZINWE_LIVE_RETENTION_HOURS", 48) or 48)
    newest = LiveEvent.objects.aggregate(m=Max("id"))["m"]
    if newest is None:
        return CleanupResult()
    deleted, _ = LiveEvent.objects.filter(created_at__lt=timezone.now() - timedelta(hours=hours),
                                          id__lt=newest).delete()
    return CleanupResult(deleted)
