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
  not revoked, used in the last 60 days, android / ios), `sent_today` (an invite to this member since midnight in the
  company's work time zone that was delivered, is still queued, or failed and is due for a retry). At most one invite
  a member a day.
- The emails are queued, never sent in the request (`invite_sends`); the request writes each member's `queued` claim
  row under a lock on the owner, so `sent_today` holds for two taps at once and for a send still on its way.
- A `member_ids` entry that isn't one of this owner's active members -> 404 for the whole call (nothing is sent).
- The throttle `app_invite` (10/hour per owner) sits on the view. The WhatsApp choice is client-side only.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from z_auth.models import User
from z_auth.send_queue import SendQueue
from z_devices.models import Member

from .models import IDLE_DAYS, MemberAppAccess, MemberSession

logger = logging.getLogger("zinwe.apps.invite")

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


def _sent_today_q() -> Q:
    """An invite that counts as sent today: delivered, still on its way (`queued`: the claim the request wrote, the
    queue hasn't sent it yet), or failed but due for a `run_jobs` retry (`next_retry_at` set: it will still arrive, so
    a re-tap would make two; wave 17 findings 5/10). Only a failure that will never be retried leaves the day open,
    so the owner's re-tap is the retry."""
    from z_notification.models import Notification

    status = Notification.Status
    return (Q(status__in=[status.QUEUED, status.SENT])
            | Q(status=status.FAILED, next_retry_at__isnull=False))


def send(owner: User, member_ids: list[int] | None = None, everyone: bool = False,
         now: datetime | None = None) -> InviteResult:
    """Pick who gets an invite and queue the emails; raises AppsNotPublic / NotYourMember before anything is queued.

    Nothing is emailed inside the request (wave 17 findings 1/9: up to 500 SMTP sends in a row could pass the proxy
    timeout and leave the owner with an error after some members were emailed). Under a lock on the owner's row (one
    invite call per company at a time, so two taps at once can't both pass `sent_today`), each picked member gets a
    `queued` Notification row: the claim `sent_today` reads at once. After commit one job on `invite_sends` sends them
    (`deliver`). `sent` in the answer is the number queued."""
    from z_notification.models import Notification

    now = now or timezone.now()
    members = _members(owner, member_ids, everyone)
    link = play_url()
    if not link:
        raise AppsNotPublic()
    ids = [m.pk for m in members]
    from .services import PHONE_PLATFORMS

    ref_type = Member._meta.label_lower
    result = InviteResult()
    with transaction.atomic():
        User.objects.select_for_update().filter(pk=owner.pk).values_list("pk", flat=True).first()
        off = set(MemberAppAccess.objects.filter(member_id__in=ids, enabled=False)
                  .values_list("member_id", flat=True))
        on_app = set(MemberSession.objects.filter(member_id__in=ids, revoked_at__isnull=True,
                                                  last_used_at__gte=now - timedelta(days=IDLE_DAYS),
                                                  platform__in=PHONE_PLATFORMS).values_list("member_id", flat=True))
        today = set(int(r) for r in Notification.objects.filter(
            template=TEMPLATE, ref_type=ref_type, ref_id__in=[str(i) for i in ids],
            created_at__gte=_day_start(owner, now)).filter(_sent_today_q()).values_list("ref_id", flat=True))
        picked: list[Member] = []
        for m in members:
            reason = ("no_email" if not (m.email or "").strip() else "app_access_off" if m.pk in off
                      else "already_on_app" if m.pk in on_app else "sent_today" if m.pk in today else "")
            if reason:
                result.skipped.append({"member_id": m.pk, "reason": reason})
            else:
                picked.append(m)
        rows = Notification.objects.bulk_create([
            Notification(channel="email", recipient=m.email.strip(), template=TEMPLATE, ref_type=ref_type,
                         ref_id=str(m.pk), status=Notification.Status.QUEUED) for m in picked])
        jobs = [(row.pk, m.pk) for row, m in zip(rows, picked)]
        if jobs:
            transaction.on_commit(lambda: _start(owner.pk, jobs, link), robust=True)
    result.sent = len(jobs)
    return result


# The invite emails: one job per call on a small set of background threads (`z_auth.send_queue`, as the member
# sign-in codes), never in the request. A full queue drops the job (logged) and the claims are marked failed with no
# retry, so the owner can send again; a worker that dies mid-job leaves `queued` claims that `run_jobs` marks failed
# after 15 minutes (z_notification/retry.py `mark_stuck`), which opens the day again the same way.
invite_sends = SendQueue("app-invite", workers=2, maxsize=200, logger="zinwe.apps.invite")
DROPPED = "Not sent: the invite queue was full. Send the invite again."


def _start(owner_id: int, jobs: list[tuple[int, int]], link: str) -> None:
    """After commit: queue the job. `ZINWE_APP_INVITE_INLINE` (tests) runs it here instead."""
    if getattr(settings, "ZINWE_APP_INVITE_INLINE", False):
        deliver(owner_id, jobs, link)
        return
    if not invite_sends.submit(deliver, owner_id, jobs, link):
        from z_notification.models import Notification

        Notification.objects.filter(pk__in=[row_id for row_id, _ in jobs],
                                    status=Notification.Status.QUEUED).update(
            status=Notification.Status.FAILED, error=DROPPED, next_retry_at=None)


def deliver(owner_id: int, jobs: list[tuple[int, int]], link: str) -> int:
    """Send each claimed invite (`queued` row, member) through `notify` on its own row. Never raises; returns how
    many were handed to `notify`. A claim no longer `queued` (already marked failed) or a member gone since is
    skipped."""
    from z_notification.models import Notification

    sent = 0
    owner = User.objects.filter(pk=owner_id).first()
    rows = {r.pk: r for r in Notification.objects.filter(pk__in=[row_id for row_id, _ in jobs])}
    people = {m.pk: m for m in Member.objects.filter(pk__in=[member_id for _, member_id in jobs], owner_id=owner_id)}
    for row_id, member_id in jobs:
        row, member = rows.get(row_id), people.get(member_id)
        if row is None or row.status != Notification.Status.QUEUED:
            continue
        if owner is None or member is None or not member.is_active:
            Notification.objects.filter(pk=row_id, status=Notification.Status.QUEUED).update(
                status=Notification.Status.FAILED, error="Not sent: the member was removed.", next_retry_at=None)
            continue
        try:
            _email(owner, member, link, row)
            sent += 1
        except Exception:  # noqa: BLE001 -- notify never raises; one bad member must not stop the rest
            logger.exception("App invite to member %s failed", member_id)
    return sent


def _email(owner: User, member: Member, link: str, row: Any = None) -> None:
    from z_notification.services import notify

    from .services import company_name, owner_first_name

    parts = member.name.split()
    notify("email", row.recipient if row is not None else member.email, TEMPLATE, {
        "first_name": parts[0] if parts else "there",
        "owner_first_name": owner_first_name(owner) or "Your manager",
        "company": company_name(owner),
        "member_email": member.email,
        "play_url": link,
    }, ref=member, row=row)
