"""
The AI minutes ledger (specs/v19.md §8.4, V13, Q26).

- Month = the calendar month in the company's work time zone (`z_devices.work_time.work_zone`, the zone tasks and the
  work log use), stored as its 1st.
- Limit (seconds) = `Plan.ai_voice_minutes` x 60 (`entitlements.ai_voice_seconds`; 0 = AI voice off on the plan, never
  the fallback, S12) + staff's `extra_s` for that month.
- `reserve` before the provider call, under the month row's lock: allowed while `used_s < limit`. A transcription
  holds the longest clip (MAX_CLIP_SECONDS), never the client's own duration header (wave 9 findings 2/9: a header of
  1 ms let N calls in flight each hold 1 s), so calls at the same moment all count in full and the month can overrun
  by at most one clip (<= 60 s). The hold is a `pending` `AiUsageEvent`, written in the same transaction.
- `settle` after the call, again under the lock: moves `used_s` by (charged - held) and turns the pending event into
  the real one. A failed call charges 0 (the hold is given back).
- A hold whose call never settled (the worker was killed or timed out between the two) is released after
  STALE_PENDING: by the company's next `reserve` (same lock) and by the hourly `prune` (wave 9 finding 13), so
  `used_s` never keeps seconds for a call that never finished. It is logged as `failed` / `abandoned`, 0 s.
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
# Opus tops out at 510 kbit/s: a clip can't hold more audio seconds than bytes / this (container overhead aside). Used
# only as a floor when the provider gives no seconds, so it never charges an honest clip more than its length.
OPUS_MAX_BYTES_PER_SECOND = 510_000 // 8
# Longer than any call can live: the provider times out at 15 s (providers/google.py) and a request at 60 s.
STALE_PENDING = timedelta(minutes=2)
ABANDONED = "abandoned"
EVENT_KEEP_DAYS = 396  # 13 months (§12 run_jobs)
# The one upgrade page (portal route `/app/settings/billing`, zinwe-frontend routes.tsx): the owner's 403s
# (`ai_minutes_used`, `ai_voice_off` for a plan at 0) and the "AI minutes" emails (`usage._email`) all use it. The v1.9
# value "/dashboard/billing" was not a portal route (the catch-all sent it to the landing page), and v20's `/app/plans`
# does not exist either (wave 17 findings 4/14; the lead confirms the path, one line here).
UPGRADE_PATH = "/app/settings/billing"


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


def charge_seconds(provider_seconds: float | None, duration_ms: int, size_bytes: int = 0) -> int:
    """Transcription: ceil(provider seconds); else the larger of ceil(the client's duration) and the least the bytes
    can hold (`OPUS_MAX_BYTES_PER_SECOND`, so an understated header doesn't make a long clip cheap); at least 1 s."""
    if provider_seconds is not None and provider_seconds > 0:
        return max(1, math.ceil(provider_seconds))
    claimed = math.ceil(max(0, duration_ms) / 1000)
    from_bytes = math.ceil(max(0, size_bytes) / OPUS_MAX_BYTES_PER_SECOND)
    return max(1, claimed, from_bytes)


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


def settled_budget(owner: User, now: datetime | None = None) -> Budget:
    """This month's numbers WITHOUT the holds of calls still running (`pending` events). Read under the month row's
    lock, so a `settle` can't move seconds between the two reads. For the "AI minutes" emails (wave 17 finding 2): a
    transcription holds a full clip (60 s) whatever its length, so the plain `used_s` can sit over 80 % / 100 % for the
    few seconds a call runs although the settled month never got there."""
    month = month_of(owner, now)
    plan_s = entitlements_for(owner).ai_voice_seconds
    with transaction.atomic():
        row = (AiUsageMonth.objects.select_for_update().filter(owner=owner, month=month)
               .values_list("used_s", "extra_s").first())
        used, extra = row if row is not None else (0, 0)
        held = (AiUsageEvent.objects.filter(owner=owner, month=month, status=AiUsageEvent.Status.PENDING)
                .aggregate(s=Sum("seconds"))["s"]) or 0
    return Budget(month, plan_s, extra, max(0, used - held))


class MinutesUsed(Exception):
    """403 `ai_minutes_used`: the month's limit is reached (§8.4)."""

    def __init__(self, budget: Budget) -> None:
        super().__init__("ai_minutes_used")
        self.budget = budget


def resets_on(owner: User, month: date) -> date:
    """The day the minutes come back: the next month's 1st (v2.0 V11 `resets_on`)."""
    return resets_at(owner, month).date()


def minutes_used_body(owner: User, b: Budget, for_owner: bool) -> dict[str, Any]:
    """The 403 at the limit. v1.9 (§8.4) shape, plus the v2.0 V11 fields (specs/v20.md, additive): `resets_on` for
    everyone, and for the owner only `upgrade_plan` / `upgrade_plan_name` (the next plan, `next_plan`, null at the
    top). The wire `code` stays `ai_minutes_used`, which v1.9 clients already read (lead to confirm, wave 17 findings
    3/12).

    Members and their PCs get only `code`, `detail`, `resets_at` and `resets_on` (V11: the company's plan is the
    owner's business, so no `used_s` / `limit_s`, which give the plan size away; wave 17 finding 13). The owner keeps
    the v1.9 numbers and the upgrade fields. The detail carries V11's "They come back on <day>" line."""
    from z_auth.coupons import day_text

    day = resets_on(owner, b.month)
    body: dict[str, Any] = {
        "code": "ai_minutes_used",
        "detail": (f"Your team has used this month's AI voice minutes. They come back on {day_text(day)}. "
                   "Voice on this device still works."),
        "resets_at": resets_at(owner, b.month).isoformat(),
        "resets_on": day.isoformat(),
    }
    if for_owner:
        from z_auth.entitlements import next_plan

        body["used_s"], body["limit_s"] = b.used_s, b.limit_s
        body["upgrade_url"] = UPGRADE_PATH
        up = next_plan(entitlements_for(owner).plan)
        body["upgrade_plan"] = up.code if up is not None else None
        body["upgrade_plan_name"] = up.name if up is not None else None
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
    event_id: int  # the `pending` AiUsageEvent that holds `seconds`


def _release_stale(row: AiUsageMonth, now: datetime) -> int:
    """Give back the holds of calls that never settled (older than STALE_PENDING) on this locked month row."""
    stale = list(AiUsageEvent.objects.select_for_update()
                 .filter(owner_id=row.owner_id, month=row.month, status=AiUsageEvent.Status.PENDING,
                         created_at__lt=now - STALE_PENDING).values_list("pk", "seconds"))
    if not stale:
        return 0
    row.used_s = max(0, row.used_s - sum(seconds for _, seconds in stale))
    row.updated_at = now
    row.save(update_fields=["used_s", "updated_at"])
    AiUsageEvent.objects.filter(pk__in=[pk for pk, _ in stale]).update(
        status=AiUsageEvent.Status.FAILED, seconds=0, error=ABANDONED)
    return len(stale)


def reserve(owner: User, seconds: int, *, actor_kind: str, member_id: int | None, kind: str,
            now: datetime | None = None) -> Reservation:
    """Hold `seconds` of this month for a call about to start (a `pending` event); MinutesUsed when nothing is left.
    This company's stale holds are released first, under the same lock."""
    seconds = max(0, int(seconds))
    now = now or timezone.now()
    month = month_of(owner, now)
    plan_s = entitlements_for(owner).ai_voice_seconds
    with transaction.atomic():
        row = _locked_row(owner, month)
        _release_stale(row, now)
        b = Budget(month, plan_s, row.extra_s, row.used_s)
        refused = b.used_s >= b.limit_s
        if not refused:
            row.used_s += seconds
            row.updated_at = now
            row.save(update_fields=["used_s", "updated_at"])
            event = AiUsageEvent.objects.create(owner=owner, month=month, actor_kind=actor_kind, member_id=member_id,
                                                kind=kind, seconds=seconds, status=AiUsageEvent.Status.PENDING,
                                                created_at=now)
    if refused:  # outside the transaction, so a release above is kept
        raise MinutesUsed(b)
    return Reservation(owner.pk, month, seconds, plan_s, event.pk)


def settle(r: Reservation, charged: int, *, provider: str, status: str, error: str = "") -> int:
    """Turn a hold into the real charge (0 for a failed call) and its event into the real one. A hold already released
    as abandoned (the call outlived STALE_PENDING) is charged in full now. Returns `left_s` after it."""
    charged = max(0, int(charged))
    with transaction.atomic():
        row = AiUsageMonth.objects.select_for_update().get(owner_id=r.owner_id, month=r.month)
        event = AiUsageEvent.objects.select_for_update().filter(pk=r.event_id).first()
        held = r.seconds if event is not None and event.status == AiUsageEvent.Status.PENDING else 0
        row.used_s = max(0, row.used_s + charged - held)
        row.updated_at = timezone.now()
        row.save(update_fields=["used_s", "updated_at"])
        if event is not None:
            event.seconds, event.provider, event.status, event.error = charged, provider[:16], status, error[:24]
            event.save(update_fields=["seconds", "provider", "status", "error"])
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
    released: int = 0

    def summary(self) -> str:
        return (f"{self.events} AI voice usage rows past 13 months deleted, "
                f"{self.released} holds of unfinished calls released")


def release_stale(now: datetime | None = None) -> int:
    """Every company's holds of calls that never settled (wave 9 finding 13), each month row under its own lock."""
    now = now or timezone.now()
    keys = set(AiUsageEvent.objects.filter(status=AiUsageEvent.Status.PENDING, created_at__lt=now - STALE_PENDING)
               .values_list("owner_id", "month"))
    released = 0
    for owner_id, month in sorted(keys):
        with transaction.atomic():
            row = AiUsageMonth.objects.select_for_update().filter(owner_id=owner_id, month=month).first()
            if row is not None:
                released += _release_stale(row, now)
    return released


def prune(now: datetime | None = None) -> CleanupResult:
    """Hourly: release stale holds, then delete `AiUsageEvent` rows older than 13 months (§12). Month totals stay (a
    few numbers per company)."""
    now = now or timezone.now()
    released = release_stale(now)
    deleted, _ = AiUsageEvent.objects.filter(created_at__lt=now - timedelta(days=EVENT_KEEP_DAYS)).delete()
    return CleanupResult(deleted, released)
