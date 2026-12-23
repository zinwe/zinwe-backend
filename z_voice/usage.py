"""
v2.0 PLAN-02 / PLAN-04 (specs/v20.md V16): what the owner's plan holds and how much AI voice is used this month, the
member's numberless AI voice state, and the "AI minutes" emails.

- `readout(owner)` is `GET /api/auth/usage/` (owner `Token` only): period, plan, AI voice (limit = the plan's minutes
  + staff's extra for the month, as the ledger counts it), PCs, history, chat history, file size, and the next plan
  (by `sort_order`, never a price).
- `state` = `ok` below 80 %, `near` from 80 %, `used_up` at 100 %, `off` when the limit is 0. `percent` is floored and
  shows at most 100 (a call already started may run one clip over, §8.4).
- `member_state(session)` is `GET /api/member/me/` `ai_voice.state`: the same words, never a number. A member for
  whom cloud voice can't run at all (the server switch, the owner's "AI voice for members" switch, a plan at 0) gets
  `off`, so the app can hide the cloud option.
- `send_nudges()` runs hourly (`run_jobs`): one plain-text email to the owner per month and level (`near`, `used_up`),
  never a push. The `UsageNotice` row is written first under its unique key, so two runs can't both send; an owner
  who jumps straight to `used_up` gets that email only (`near` is marked as well). The level is read from SETTLED
  seconds (`ledger.settled_budget`): the hold of a call still running never counts, so a running call can't send an
  early email that would use up that level for the month. The email links the same page as the owner's 403
  (`ledger.UPGRADE_PATH`).
"""
from __future__ import annotations

import calendar
import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from z_auth.entitlements import devices_used, entitlements_for, next_plan
from z_auth.models import Plan, User

from . import ledger
from .models import AiUsageMonth, UsageNotice

NEAR_PERCENT = 80
OK, NEAR, USED_UP, OFF = "ok", "near", "used_up", "off"
TEMPLATES = {NEAR: "ai_minutes_near", USED_UP: "ai_minutes_used_up"}


def state_of(b: ledger.Budget) -> str:
    if b.limit_s <= 0:
        return OFF
    if b.used_s >= b.limit_s:
        return USED_UP
    if b.used_s * 100 >= NEAR_PERCENT * b.limit_s:
        return NEAR
    return OK


def percent_of(b: ledger.Budget) -> int:
    if b.limit_s <= 0:
        return 0
    return min(100, b.used_s * 100 // b.limit_s)


def _plan_json(plan: Plan | None) -> dict[str, str]:
    if plan is None:
        return {"code": Plan.FREE, "name": "Free forever"}
    return {"code": plan.code, "name": plan.name}


def _next_plan_json(plan: Plan | None) -> dict[str, Any] | None:
    nxt = next_plan(plan)
    if nxt is None:
        return None
    return {"code": nxt.code, "name": nxt.name, "ai_voice_minutes": int(nxt.ai_voice_minutes),
            "max_devices": int(nxt.max_devices or 0)}


def ai_voice_json(b: ledger.Budget) -> dict[str, Any]:
    return {"limit_minutes": b.limit_s // 60, "used_seconds": b.used_s, "used_minutes": math.ceil(b.used_s / 60),
            "percent": percent_of(b), "state": state_of(b)}


def readout(owner: User, now: datetime | None = None) -> dict[str, Any]:
    """`GET /api/auth/usage/` (V16)."""
    ent = entitlements_for(owner)
    b = ledger.budget(owner, now)
    last = date(b.month.year, b.month.month, calendar.monthrange(b.month.year, b.month.month)[1])
    return {
        "period": {"from": b.month.isoformat(), "to": last.isoformat(),
                   "resets_on": ledger.resets_on(owner, b.month).isoformat()},
        "plan": _plan_json(ent.plan),
        "ai_voice": ai_voice_json(b),
        "pcs": {"used": devices_used(owner), "limit": ent.max_devices},
        "history_days": ent.history_days,
        "chat_history_days": ent.chat_history_days,
        "file_max_mb": ent.file_max_mb,
        "next_plan": _next_plan_json(ent.plan),
    }


def member_state(session: Any) -> str:
    """`GET /api/member/me/` `ai_voice.state` (V16, LN4): words only, never the company's numbers."""
    from z_apps.actor import Actor

    from .views import off_reason

    who = Actor("member", session.owner, session.member, None, session)
    b = ledger.budget(session.owner)
    if off_reason(who, b) is not None:
        return OFF
    return state_of(b)


# --- Nudges (run_jobs) ---------------------------------------------------------------------------------------------


@dataclass
class NudgeResult:
    sent: int = 0

    def summary(self) -> str:
        return f"{self.sent} AI minutes emails sent"


def _period(month: date) -> str:
    return f"{month:%Y-%m}"


def _claim(owner: User, period: str, level: str, now: datetime) -> bool:
    """Write the notice row(s) for this level; False when this level was already sent (or a racing run won)."""
    try:
        with transaction.atomic():
            UsageNotice.objects.create(owner=owner, period=period, level=level, sent_at=now)
            if level == USED_UP:  # an owner who jumps past 80 % never gets the 80 % email afterwards
                UsageNotice.objects.get_or_create(owner=owner, period=period, level=NEAR, defaults={"sent_at": now})
    except IntegrityError:
        return False
    return True


def _email(owner: User, level: str, b: ledger.Budget) -> None:
    from z_apps.services import owner_first_name
    from z_auth.coupons import day_text
    from z_notification.services import notify

    ent = entitlements_for(owner)
    nxt = next_plan(ent.plan)
    notify("email", owner.email, TEMPLATES[level], {
        "first_name": owner_first_name(owner) or "there",
        "plan_name": _plan_json(ent.plan)["name"],
        "used_minutes": math.ceil(b.used_s / 60),
        "limit_minutes": b.limit_s // 60,
        "percent": percent_of(b),
        "resets_on": day_text(ledger.resets_on(owner, b.month)),
        "next_plan_name": nxt.name if nxt is not None else "",
        "next_plan_minutes": int(nxt.ai_voice_minutes) if nxt is not None else 0,
        "plan_url": f"{settings.ZINWE_APP_URL}{ledger.UPGRADE_PATH}",  # the same page as the owner's 403
    }, ref=owner)


def send_nudges(now: datetime | None = None) -> NudgeResult:
    """Hourly: every company whose month reached 80 % or 100 % and wasn't told at that level yet gets one email."""
    now = now or timezone.now()
    result = NudgeResult()
    today = now.date()
    since = date(today.year - (today.month == 1), (today.month - 2) % 12 + 1, 1)  # the 1st of last month
    rows = (AiUsageMonth.objects.filter(month__gte=since, used_s__gt=0, owner__is_active=True)
            .select_related("owner").order_by("owner_id", "-month"))
    seen: set[int] = set()
    for row in rows:
        if row.owner_id in seen:
            continue
        seen.add(row.owner_id)
        owner = row.owner
        # Settled seconds only: a call still running holds a full clip (wave 17 finding 2), and a level once claimed
        # is used up for the month, so a hold must never send "near" / "used up" early.
        b = ledger.settled_budget(owner, now)
        level = state_of(b)
        if level not in TEMPLATES:
            continue
        period = _period(b.month)
        if UsageNotice.objects.filter(owner=owner, period=period, level=level).exists():
            continue
        if _claim(owner, period, level, now):
            _email(owner, level, b)
            result.sent += 1
    return result
