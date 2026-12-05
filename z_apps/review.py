"""
Reviewer code for app-store review (contract `core.md` §4.1.1, F-03).

Play's "App access" needs a sign-in a reviewer can use, and demo addresses never receive mail. So the lead may set
`ZINWE_REVIEW_LOGINS = "email:code,email:code"` (at most 2 pairs) for a store review and remove it after.

Rules:
- unset = off (the default on every flavour);
- only emails on a `ZINWE_DEMO_EMAIL_DOMAINS` domain count, so a real customer's email can never get a fixed code;
  any other entry is ignored and logged once (never a crash);
- a code is exactly 6 digits, not all one digit, not `123456` / `654321`;
- step 1 issues and sends nothing for a listed email (same answer as always); step 2 compares the code in constant
  time, only for that email; 5 wrong codes in an hour lock that email for the rest of the hour;
- every try is tracked (`member.review_login`, never the code) and the session records `signed_in_via = "review"`;
- removing an email from the setting ends its sessions too: the session check refuses a `review` session whose email
  is no longer listed (`session_revoked`), so the review login never outlives the review.

Accepted limits (demo accounts only): the lock is counted, not held, so tries racing in parallel on several workers
can pass 5 by a few (the `review_login` throttle bounds them; the code space is 10^6); and a listed email never gets
step 1's 429, so the reviewer email can be told apart from others.
"""
from __future__ import annotations

import hmac
import logging
from datetime import timedelta
from functools import lru_cache

from django.conf import settings
from django.utils import timezone

from z_main.demo import is_demo_email

logger = logging.getLogger("zinwe.member_review")

MAX_PAIRS = 2
LOCK_AFTER = 5
LOCK_WINDOW = timedelta(hours=1)
EVENT = "member.review_login"
_WEAK = {"123456", "654321"}


def _valid_code(code: str) -> bool:
    return len(code) == 6 and code.isdigit() and len(set(code)) > 1 and code not in _WEAK


@lru_cache(maxsize=8)
def _parse(raw: str, domains: tuple[str, ...]) -> dict[str, str]:
    out: dict[str, str] = {}
    entries = [e.strip() for e in (raw or "").split(",") if e.strip()]
    for entry in entries:
        email, sep, code = entry.rpartition(":")
        email, code = email.strip().lower(), code.strip()
        if not sep or not email or "@" not in email:
            logger.warning("ZINWE_REVIEW_LOGINS: ignored an entry that is not email:code")
            continue
        if not is_demo_email(email):
            logger.warning("ZINWE_REVIEW_LOGINS: ignored %s (not on a ZINWE_DEMO_EMAIL_DOMAINS domain)", email)
            continue
        if not _valid_code(code):
            logger.warning("ZINWE_REVIEW_LOGINS: ignored the code for %s (6 digits, not one digit repeated, "
                           "not 123456/654321)", email)
            continue
        if len(out) >= MAX_PAIRS:
            logger.warning("ZINWE_REVIEW_LOGINS: at most %d pairs; ignored %s", MAX_PAIRS, email)
            continue
        out[email] = code
    return out


def review_logins() -> dict[str, str]:
    """The valid reviewer pairs, email (lowercased) -> code. Parsed once per setting value (and logged once)."""
    from z_main.demo import demo_domains

    return dict(_parse(getattr(settings, "ZINWE_REVIEW_LOGINS", "") or "", demo_domains()))


def is_reviewer(email: str) -> bool:
    return (email or "").strip().lower() in review_logins()


def code_matches(email: str, code: str) -> bool:
    expected = review_logins().get((email or "").strip().lower())
    if expected is None:
        return False
    return hmac.compare_digest(expected.encode(), (code or "").strip().encode())


def is_locked(email: str) -> bool:
    """5 wrong codes for this reviewer email in the last hour. Counted from the tracked tries (a DB table, so every
    API worker sees the same count; the per-process cache would not)."""
    from z_analytics.models import Event

    since = timezone.now() - LOCK_WINDOW
    wrong = Event.objects.filter(
        name=EVENT, actor_email=(email or "").strip().lower(), created_at__gte=since, properties__ok=False,
    ).count()
    return wrong >= LOCK_AFTER


def track_try(email: str, ok: bool, app: str, app_version: str) -> None:
    from z_analytics.services import track

    email = (email or "").strip().lower()
    track(EVENT, {"email": email, "ok": bool(ok), "app": app or "", "app_version": app_version or ""},
          actor_email=email)
