"""
v2.0 PLAN-04 (specs/v20.md V13): the owner sends the Zinwe app link to the team.

`POST /api/devices/members/app-invite/ {"member_ids": [..]} | {"all": true}` emails each picked member "Get Zinwe on
your phone": the Play link, "Sign in with <their work email>" and the owner's first name. Plain text only (no HTML, no
inline images; DECISIONS / memory: an inline image made Gmail drop mail). It goes through `notify` like every member
email, so demo-domain addresses are logged and never delivered, and mail in tests stays in the test outbox.

- One source for the Play link: `store_url` of the `AppVersionRule` row `zinwe/android` (K8). Empty (or no row) ->
  409 `apps_not_public`, so nobody gets a link to an app they can't install yet. Staff set it at R4 step B (on dev
  they may set the closed-test opt-in link).
- Skipped, in this order: `no_email`, `app_access_off` (MemberAppAccess off), `already_on_app` (a live phone session:
  not revoked, used in the last 60 days, android / ios), `sent_today` (an invite to this member that didn't fail
  since midnight in the company's work time zone). At most one invite a member a day.
- A `member_ids` entry that isn't one of this owner's active members -> 404 for the whole call (nothing is sent).
- The throttle `app_invite` (10/hour per owner) sits on the view. The WhatsApp choice is client-side only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from django.utils import timezone

from z_auth.models import User
from z_devices.models import Member

from .models import IDLE_DAYS, MemberAppAccess, MemberSession

TEMPLATE = "member_app_invite"
MAX_IDS = 500
APPS_NOT_PUBLIC = "The Zinwe app isn't on Google Play yet."


class AppsNotPublic(Exception):
    """409 `apps_not_public`: the `zinwe/android` rule has no `store_url` yet."""


class NotYourMember(Exception):
    """404: an id that isn't one of this owner's active members."""


@dataclass
class InviteResult:
    sent: int = 0
    skipped: list[dict[str, Any]] = field(default_factory=list)

    def json(self) -> dict[str, Any]:
        return {"sent": self.sent, "skipped": self.skipped}


def play_url() -> str:
    """The member app's store link (K8 `AppVersionRule` zinwe/android), "" while the app isn't public."""
    from .models import AppVersionRule

    url = (AppVersionRule.objects.filter(app="zinwe", platform="android").values_list("store_url", flat=True)
           .first())
    return (url or "").strip()


def _day_start(owner: User, now: datetime) -> datetime:
    from z_devices.work_time import work_zone

    local = now.astimezone(work_zone(owner))
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def _members(owner: User, member_ids: list[int] | None, everyone: bool) -> list[Member]:
    active = Member.objects.filter(owner=owner, is_active=True)
    if everyone:
        return list(active.order_by("name", "pk"))
    ids = list(dict.fromkeys(member_ids or []))
    found = {m.pk: m for m in active.filter(pk__in=ids)}
    if len(found) != len(ids):
        raise NotYourMember()
    return [found[i] for i in ids]


def send(owner: User, member_ids: list[int] | None = None, everyone: bool = False,
         now: datetime | None = None) -> InviteResult:
    """Send the invites; raises AppsNotPublic / NotYourMember before anything is sent."""
    from z_notification.models import Notification

    now = now or timezone.now()
    members = _members(owner, member_ids, everyone)
    link = play_url()
    if not link:
        raise AppsNotPublic()
    ids = [m.pk for m in members]
    off = set(MemberAppAccess.objects.filter(member_id__in=ids, enabled=False).values_list("member_id", flat=True))
    from .services import PHONE_PLATFORMS

    on_app = set(MemberSession.objects.filter(member_id__in=ids, revoked_at__isnull=True,
                                              last_used_at__gte=now - timedelta(days=IDLE_DAYS),
                                              platform__in=PHONE_PLATFORMS).values_list("member_id", flat=True))
    today = set(int(r) for r in Notification.objects.filter(
        template=TEMPLATE, ref_type=Member._meta.label_lower, ref_id__in=[str(i) for i in ids],
        created_at__gte=_day_start(owner, now)).exclude(status=Notification.Status.FAILED)
        .values_list("ref_id", flat=True))
    result = InviteResult()
    for m in members:
        reason = ("no_email" if not (m.email or "").strip() else "app_access_off" if m.pk in off
                  else "already_on_app" if m.pk in on_app else "sent_today" if m.pk in today else "")
        if reason:
            result.skipped.append({"member_id": m.pk, "reason": reason})
            continue
        _email(owner, m, link)
        result.sent += 1
    return result


def _email(owner: User, member: Member, link: str) -> None:
    from z_notification.services import notify

    from .services import company_name, owner_first_name

    parts = member.name.split()
    notify("email", member.email, TEMPLATE, {
        "first_name": parts[0] if parts else "there",
        "owner_first_name": owner_first_name(owner) or "Your manager",
        "company": company_name(owner),
        "member_email": member.email,
        "play_url": link,
    }, ref=member)
