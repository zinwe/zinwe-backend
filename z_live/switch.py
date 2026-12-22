"""
Is the live channel on for a company? (contract `core.md` §7.1, §3.3, X-07.)

Three switches: the global env `ZINWE_LIVE_ENABLED`, the default for companies `ZINWE_LIVE_DEFAULT`, and staff's
per-company `LiveSwitch` row. `emit` reads the company row through a 60-second per-process cache (it runs on every
saved change); the ticket reads it fresh and also waits 60 s after a switch-on, so no client sits in `synced` mode
while another process's cache still says off and writes no rows for the company (X-07).
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.utils import timezone

# A company switched on less than this ago answers `company_off` (recheck in 60 s): the emit cache's lifetime.
SWITCH_ON_GRACE = timedelta(seconds=60)
RECHECK_OFF_S = 900  # core §3.3: `recheck_s` when off

_cache: dict[int, tuple[float, str, datetime | None]] = {}  # owner id -> (expires, mode, changed_at)


def cache_seconds() -> float:
    # 0 in the test run (settings), so a test that flips a switch sees it at once.
    return float(getattr(settings, "ZINWE_LIVE_SWITCH_CACHE_S", 60))


def clear_cache(owner_id: int | None = None) -> None:
    if owner_id is None:
        _cache.clear()
    else:
        _cache.pop(owner_id, None)


def server_on() -> bool:
    return bool(getattr(settings, "ZINWE_LIVE_ENABLED", True))


def default_on() -> bool:
    return (getattr(settings, "ZINWE_LIVE_DEFAULT", "off") or "off").strip().lower() == "on"


def _row(owner_id: int, cached: bool) -> tuple[str, datetime | None]:
    from .models import LiveSwitch

    now = time.monotonic()
    if cached:
        hit = _cache.get(owner_id)
        if hit is not None and hit[0] > now:
            return hit[1], hit[2]
    row = LiveSwitch.objects.filter(owner_id=owner_id).values_list("mode", "changed_at").first()
    mode, changed_at = row if row else (LiveSwitch.Mode.DEFAULT, None)
    ttl = cache_seconds()
    if cached and ttl > 0:
        _cache[owner_id] = (now + ttl, mode, changed_at)
    return mode, changed_at


def _mode_on(mode: str) -> bool:
    if mode == "on":
        return True
    if mode == "off":
        return False
    return default_on()


def company_on(owner_id: int, cached: bool = True) -> bool:
    """The company's effective switch (global switch included). `cached` = the emit path's 60 s cache."""
    if not server_on():
        return False
    mode, _ = _row(owner_id, cached)
    return _mode_on(mode)


def plan_has_live(owner: Any, ent: Any = None) -> bool:
    """Nothing to stream without the team chat module (core §3.3 `plan`, §3.14). `ent`: the owner's entitlements when
    the caller already read them (the Home summaries, BE-06), so they cost no second lookup."""
    from z_auth import entitlements

    return (ent if ent is not None else entitlements.entitlements_for(owner)).has(entitlements.TEAM_CHAT)


@dataclass(frozen=True)
class State:
    enabled: bool
    reason: str = ""          # server_off | company_off | plan (no_member is decided by the ticket view)
    recheck_s: int = RECHECK_OFF_S

    def off_json(self) -> dict[str, Any]:
        return {"enabled": False, "reason": self.reason, "recheck_s": self.recheck_s}


def state_for(owner: Any, now: datetime | None = None, ent: Any = None) -> State:
    """What the ticket and `GET /api/live/config/` answer for this company (no cache). `ent`: see `plan_has_live`."""
    if not server_on():
        return State(False, "server_off")
    if not owner.is_active:
        return State(False, "company_off")
    mode, changed_at = _row(owner.pk, cached=False)
    if not _mode_on(mode):
        return State(False, "company_off")
    # X-07: the switch went on (to "on", or to "default" while the default is on) less than 60 s ago; other processes
    # may still have it cached as off. `changed_at` is only recent after a real off -> on change (`set_mode`).
    if changed_at is not None and (now or timezone.now()) - changed_at < SWITCH_ON_GRACE:
        return State(False, "company_off", 60)
    if not plan_has_live(owner, ent):
        return State(False, "plan")
    return State(True)


def set_mode(owner: Any, mode: str, by: Any = None) -> Any:
    """Staff changes a company's switch (admin console / Django admin). Turning it off (effectively) writes the
    `live.off` control, which closes the company's sockets with 4403 (core §3.7)."""
    from . import events
    from .models import LiveSwitch

    if mode not in LiveSwitch.Mode.values:
        raise ValueError(f"unknown live mode {mode!r}")
    with transaction.atomic():
        was_on = company_on(owner.pk, cached=False)
        row, created = LiveSwitch.objects.select_for_update().get_or_create(owner=owner)
        row.mode = mode
        now_on = server_on() and _mode_on(mode)
        # `changed_at` starts the 60 s wait of a switch-on (X-07) only when the company really goes from off to on
        # (whatever the mode: "on", or "default" while the default is on), so re-saving an "on" company never sends its
        # open sockets back to polling. A new row that doesn't turn the company on is stamped one wait in the past.
        if now_on and not was_on:
            row.changed_at = timezone.now()
        elif created:
            row.changed_at = timezone.now() - SWITCH_ON_GRACE
        row.changed_by = by if getattr(by, "pk", None) else None
        row.save()
        clear_cache(owner.pk)
        if was_on and not now_on:
            events.live_off(owner.pk)
    return row
