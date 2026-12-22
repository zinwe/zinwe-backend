"""
The AI minutes ledger (specs/v19.md §8.4, V13, Q26).

- Month = the calendar month in the company's work time zone (`z_devices.work_time.work_zone`, the zone tasks and the
  work log use), stored as its 1st.
- Limit (seconds) = `Plan.ai_voice_minutes` x 60 (`entitlements.ai_voice_seconds`; 0 = AI voice off on the plan, never
  the fallback, S12) + staff's `extra_s` for that month.
- `reserve` before the provider call, under the month row's lock: allowed while `used_s < limit`, and it adds the
  clip's own length at once, so two calls at the same moment both count and the month can overrun by at most one
  clip (<= 60 s). `settle` after the call, again under the lock: moves `used_s` by (charged - reserved) and writes the
  `AiUsageEvent`. A failed call charges 0 (the reservation is given back).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import Count, Q, Sum
from django.utils import timezone

from z_auth.entitlements import entitlements_for
from z_auth.models import User

from .models import AiUsageEvent, AiUsageMonth, AiVoiceSettings

MAX_CLIP_SECONDS = 60
EVENT_KEEP_DAYS = 396  # 13 months (§12 run_jobs)
UPGRADE_URL = "/dashboard/billing"


def _zone(owner: User) -> tzinfo:
    from z_devices.work_time import work_zone

    return work_zone(owner)


def month_of(owner: User, now: datetime | None = None) -> date:
    """The 1st of the calendar month `now` falls in, in the company's work time zone."""
    local = (now or timezone.now()).astimezone(_zone(owner))
    return date(local.year, local.month, 1)


def resets_at(owner: User, month: date) -> datetime:
    """Midnight of the next month's 1st, in the company's work time zone."""
    nxt = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
    return timezone.make_aware(datetime(nxt.year, nxt.month, nxt.day), _zone(owner))


def charge_seconds(provider_seconds: float | None, duration_ms: int) -> int:
    """Transcription: ceil(provider seconds), else ceil(the client's duration); at least 1 s."""
    if provider_seconds is not None and provider_seconds > 0:
        return max(1, math.ceil(provider_seconds))
    return max(1, math.ceil(max(0, duration_ms) / 1000))


@dataclass(frozen=True)
class Budget:
    month: date
    plan_s: int
    extra_s: int
    used_s: int

    @property
    def limit_s(self) -> int:
        return self.plan_s + self.extra_s

    @property
    def left_s(self) -> int:
        return max(0, self.limit_s - self.used_s)


def budget(owner: User, now: datetime | None = None) -> Budget:
    """This month's numbers, read only (no row is made)."""
    month = month_of(owner, now)
    row = AiUsageMonth.objects.filter(owner=owner, month=month).values_list("used_s", "extra_s").first()
    used, extra = row if row is not None else (0, 0)
    return Budget(month, entitlements_for(owner).ai_voice_seconds, extra, used)


class MinutesUsed(Exception):
    """403 `ai_minutes_used`: the month's limit is reached (§8.4)."""

    def __init__(self, budget: Budget) -> None:
        super().__init__("ai_minutes_used")
        self.budget = budget


def minutes_used_body(owner: User, b: Budget, for_owner: bool) -> dict[str, Any]:
    body: dict[str, Any] = {
        "code": "ai_minutes_used",
        "detail": "Your team used this month's AI voice minutes. Voice on this device still works.",
        "used_s": b.used_s, "limit_s": b.limit_s, "resets_at": resets_at(owner, b.month).isoformat(),
    }
    if for_owner:
        body["upgrade_url"] = UPGRADE_URL
    return body


def _locked_row(owner: User, month: date) -> AiUsageMonth:
    """The month row under `select_for_update` (made first when missing; a racing maker's row is used)."""
    row = AiUsageMonth.objects.select_for_update().filter(owner=owner, month=month).first()
    if row is not None:
        return row
    try:
        with transaction.atomic():
            AiUsageMonth.objects.create(owner=owner, month=month)
    except IntegrityError:
        pass
    return AiUsageMonth.objects.select_for_update().get(owner=owner, month=month)


@dataclass(frozen=True)
class Reservation:
    owner_id: int
    month: date
    seconds: int
    plan_s: int


def reserve(owner: User, seconds: int, now: datetime | None = None) -> Reservation:
    """Hold `seconds` of this month for a call about to start; MinutesUsed when nothing is left."""
    seconds = max(0, int(seconds))
    month = month_of(owner, now)
    plan_s = entitlements_for(owner).ai_voice_seconds
    with transaction.atomic():
        row = _locked_row(owner, month)
        b = Budget(month, plan_s, row.extra_s, row.used_s)
        if b.used_s >= b.limit_s:
            raise MinutesUsed(b)
        row.used_s += seconds
        row.updated_at = timezone.now()
        row.save(update_fields=["used_s", "updated_at"])
    return Reservation(owner.pk, month, seconds, plan_s)


def settle(r: Reservation, charged: int, *, actor_kind: str, member_id: int | None, kind: str, provider: str,
           status: str, error: str = "") -> int:
    """Turn a reservation into the real charge (0 for a failed call) and log the call. Returns `left_s` after it."""
    charged = max(0, int(charged))
    with transaction.atomic():
        row = AiUsageMonth.objects.select_for_update().get(owner_id=r.owner_id, month=r.month)
        row.used_s = max(0, row.used_s + charged - r.seconds)
        row.updated_at = timezone.now()
        row.save(update_fields=["used_s", "updated_at"])
        AiUsageEvent.objects.create(
            owner_id=r.owner_id, month=r.month, actor_kind=actor_kind, member_id=member_id, kind=kind,
            seconds=charged, provider=provider[:16], status=status, error=error[:24],
        )
        used, extra = row.used_s, row.extra_s
    return Budget(r.month, r.plan_s, extra, used).left_s


def log_refused(owner: User, *, actor_kind: str, member_id: int | None, kind: str, now: datetime | None = None) -> None:
    """A call refused at the limit (status `refused`, 0 s): the staff page counts them."""
    AiUsageEvent.objects.create(owner=owner, month=month_of(owner, now), actor_kind=actor_kind, member_id=member_id,
                                kind=kind, seconds=0, status=AiUsageEvent.Status.REFUSED)


# --- Owner settings ------------------------------------------------------------------------------------------------


def members_enabled(owner: User) -> bool:
    """The owner's "AI voice for members" switch (no row = on, Q21)."""
    value = AiVoiceSettings.objects.filter(owner=owner).values_list("members_enabled", flat=True).first()
    return True if value is None else bool(value)


def set_members_enabled(owner: User, enabled: bool) -> bool:
    AiVoiceSettings.objects.update_or_create(owner=owner, defaults={"members_enabled": bool(enabled),
                                                                    "updated_at": timezone.now()})
    return bool(enabled)


# --- Usage for the owner's page ------------------------------------------------------------------------------------


def by_person(owner: User, month: date) -> list[dict[str, Any]]:
    """Seconds charged this month per person (the owner; each member, PC and phone together), most first."""
    from z_apps.services import owner_first_name
    from z_devices.models import Member

    rows = (AiUsageEvent.objects.filter(owner=owner, month=month, status=AiUsageEvent.Status.OK)
            .values("actor_kind", "member_id").annotate(seconds=Sum("seconds")))
    totals: dict[tuple[str, int | None], int] = {}
    for row in rows:
        kind = "owner" if row["actor_kind"] == AiUsageEvent.ActorKind.OWNER else "member"
        key = (kind, row["member_id"] if kind == "member" else None)
        totals[key] = totals.get(key, 0) + int(row["seconds"] or 0)
    names = dict(Member.objects.filter(owner=owner, pk__in=[m for _, m in totals if m is not None])
                 .values_list("pk", "name"))
    out = [{"kind": kind, "member_id": mid, "seconds": seconds,
            "name": owner_first_name(owner) if kind == "owner" else names.get(mid, "Removed member")}
           for (kind, mid), seconds in totals.items()]
    return sorted(out, key=lambda x: (-x["seconds"], x["name"]))


def month_counts(month: date) -> dict[int, dict[str, int]]:
    """Per company for the staff page: calls and failed calls this month (one query)."""
    rows = (AiUsageEvent.objects.filter(month=month).values("owner_id")
            .annotate(calls=Count("pk"), failed=Count("pk", filter=Q(status=AiUsageEvent.Status.FAILED))))
    return {r["owner_id"]: {"calls": r["calls"], "failed": r["failed"]} for r in rows}


# --- Clean-up (run_jobs) -------------------------------------------------------------------------------------------


@dataclass
class CleanupResult:
    events: int = 0

    def summary(self) -> str:
        return f"{self.events} AI voice usage rows past 13 months deleted"


def prune(now: datetime | None = None) -> CleanupResult:
    """Hourly: `AiUsageEvent` rows older than 13 months (§12). Month totals stay (a few numbers per company)."""
    cutoff = (now or timezone.now()) - timedelta(days=EVENT_KEEP_DAYS)
    deleted, _ = AiUsageEvent.objects.filter(created_at__lt=cutoff).delete()
    return CleanupResult(deleted)
