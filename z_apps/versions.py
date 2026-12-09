"""
Minimum app version (BE-07, contract `core.md` §6).

Every app call may send `X-Zinwe-App: <app>/<version> (<platform>; <build>)`, e.g. `zinwe/1.7.0 (android; 42)`,
`zinwe_business/1.7.0 (android; 17)`, `web/1.7.0`, `extension/1.9.0`. Staff keep one `AppVersionRule` per (app,
platform) in the admin console. A call whose version is below the rule's `min_version` gets 426 `update_required`
(`z_apps.middleware.AppVersionGate`); `GET /api/app/version/` tells an app where it stands.

Rules of the comparison (core §6):
- a version is up to 4 dot-separated numbers (`1.7.10 > 1.7.9`, `1.7 == 1.7.0`);
- an unparsable version is never locked out (`update: suggested`), so a typo in our own rule can't lock anyone out;
- no header, an unknown app, or no rule for (app, platform) -> no check;
- Windows keeps its own mechanism (`AgentRelease.required`): a `windows` rule can't be saved and is never enforced.

A header without the `(<platform>; <build>)` part takes its app's usual platform (`web` -> `web`, `extension` ->
`chrome`); the phone apps always send theirs (core §6, DECISIONS L55).

Rules are read through a small per-process cache (`ZINWE_APP_VERSION_CACHE_S`, 60 s like the public endpoint; 0 in
the test run), cleared at once in the process where staff save a rule.
"""
from __future__ import annotations

import re
import threading
import time
from dataclasses import dataclass
from typing import Any

from django.conf import settings

# The apps a rule may name (core §6). `windows` is refused: the Windows app has releases (`AgentRelease.required`).
APPS = ("zinwe", "zinwe_business", "web", "extension")
PLATFORMS = ("android", "ios", "web", "chrome")
NEVER_GATED_APPS = ("windows",)
# The platform a header without one means.
DEFAULT_PLATFORM = {"web": "web", "extension": "chrome"}

UPDATE_REQUIRED = "required"
UPDATE_SUGGESTED = "suggested"
UPDATE_NONE = "none"
DEFAULT_DETAIL = "Update Zinwe to keep going."

_HEADER = re.compile(
    r"^\s*(?P<app>[a-z][a-z0-9_]{0,23})/(?P<version>[^\s()]{1,32})"
    r"(?:\s*\(\s*(?P<platform>[A-Za-z]{1,16})\s*(?:;\s*(?P<build>[^)]{0,32}))?\))?\s*$"
)
_VERSION = re.compile(r"^\d{1,9}(?:\.\d{1,9}){0,3}$")


@dataclass(frozen=True)
class AppHeader:
    app: str
    version: str
    platform: str
    build: str = ""


def parse_header(raw: Any) -> AppHeader | None:
    """`X-Zinwe-App` -> AppHeader, or None when there is none or it can't be read (then nothing is checked)."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 120:
        return None
    match = _HEADER.match(raw)
    if match is None:
        return None
    app = match["app"]
    platform = (match["platform"] or DEFAULT_PLATFORM.get(app, "")).lower()
    return AppHeader(app, match["version"], platform, (match["build"] or "").strip())


def parse_version(value: Any) -> tuple[int, int, int, int] | None:
    """`1.7.2` -> (1, 7, 2, 0); None for anything else (core §6: up to 4 dot-separated numbers)."""
    if not isinstance(value, str) or not _VERSION.match(value.strip()):
        return None
    parts = [int(p) for p in value.strip().split(".")]
    return tuple(parts + [0] * (4 - len(parts)))  # type: ignore[return-value]


def is_version(value: Any) -> bool:
    return parse_version(value) is not None


# --- rules (cached per process) -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Rule:
    app: str
    platform: str
    min_version: str
    latest_version: str
    store_url: str
    message: str


_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "rules": None}


def _ttl() -> float:
    return float(getattr(settings, "ZINWE_APP_VERSION_CACHE_S", 60))


def clear_cache() -> None:
    with _lock:
        _cache["rules"], _cache["at"] = None, 0.0


def rules() -> dict[tuple[str, str], Rule]:
    """Every rule by (app, platform), read at most once per `ZINWE_APP_VERSION_CACHE_S`."""
    now = time.monotonic()
    with _lock:
        held, at = _cache["rules"], _cache["at"]
        if held is not None and now - at < _ttl():
            return held
    from .models import AppVersionRule

    fresh = {(r.app, r.platform): Rule(r.app, r.platform, r.min_version, r.latest_version, r.store_url, r.message)
             for r in AppVersionRule.objects.all()}
    with _lock:
        _cache["rules"], _cache["at"] = fresh, now
    return fresh


def rule_for(app: str, platform: str) -> Rule | None:
    if app in NEVER_GATED_APPS:
        return None
    return rules().get((app, platform))


def update_state(rule: Rule | None, version: Any) -> str:
    """`required` / `suggested` / `none` for this version under this rule (core §6)."""
    if rule is None or not (rule.min_version or rule.latest_version):
        return UPDATE_NONE
    mine = parse_version(version)
    if mine is None:
        return UPDATE_SUGGESTED  # never lock someone out on a version we can't read
    floor = parse_version(rule.min_version)
    if floor is not None and mine < floor:
        return UPDATE_REQUIRED
    latest = parse_version(rule.latest_version)
    if latest is not None and mine < latest:
        return UPDATE_SUGGESTED
    return UPDATE_NONE


def refusal(header: AppHeader | None) -> dict[str, Any] | None:
    """The 426 body when this caller must update first, else None."""
    if header is None:
        return None
    rule = rule_for(header.app, header.platform)
    if update_state(rule, header.version) != UPDATE_REQUIRED:
        return None
    assert rule is not None
    return {
        "code": "update_required",
        "detail": rule.message or DEFAULT_DETAIL,
        "min_version": rule.min_version,
        "latest_version": rule.latest_version or rule.min_version,
        "store_url": rule.store_url,
    }


def ticket_refused(app: str, version: str, platform: str) -> bool:
    """The live process's check of a ticket (core §6 "Live"): its app version is below the rule's minimum."""
    if not app or not version:
        return False
    return update_state(rule_for(app, platform or DEFAULT_PLATFORM.get(app, "")), version) == UPDATE_REQUIRED
