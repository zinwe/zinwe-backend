"""
Member sign-in and sessions (contract `core.md` §4.1–§4.4, `member-api.md` S1–S9).

A member signs in with an emailed code (`z_auth.otp`, purpose `member_login`) and gets a `zm_` token, one
`MemberSession` per phone or browser. One email can be a member of several companies: verify then answers a pick
list and the app sends the chosen member back with a single-use `pick_token` (`MemberPick`).

Eligible membership (core §4.1, DECISIONS D7): `Member.is_active`, the company account active (`owner.is_active`) and
app access on (`MemberAppAccess`, no row = on). Every plan gets member sign-in (D7: no plan gate, so `plan_no_app` is
never answered); the owner switches access off per member.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from z_analytics.services import track
from z_auth import otp
from z_auth.send_queue import SendQueue
from z_auth.models import OneTimeCode, User
from z_devices.models import Member

from . import consent, review, revoke
from .models import IDLE_DAYS, MemberAppAccess, MemberPick, MemberSession, app_access_on
from .tokens import hash_member_token, new_member_token

logger = logging.getLogger("zinwe.member_signin")

PURPOSE = OneTimeCode.Purpose.MEMBER_LOGIN
MAX_SESSIONS = 10  # live sessions per member; the 11th sign-in revokes the oldest (`too_many`, core §4.2)
CODE_SENT_DETAIL = "If this email belongs to a Zinwe team member, we sent a code."
APPS = ("zinwe", "extension")
PLATFORMS = ("android", "web", "chrome")


# --- errors ---------------------------------------------------------------------------------------------------------


class SignInError(Exception):
    """An answer with core's body shape `{"code", "detail"}` and an HTTP status."""

    status = 400

    def __init__(self, code: str, detail: str, status: int | None = None) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail
        if status is not None:
            self.status = status

    def payload(self) -> dict[str, str]:
        return {"code": self.code, "detail": self.detail}


def invalid_code() -> SignInError:
    # One message for wrong, expired and burnt codes (and for an email that is no member at all).
    return SignInError("invalid_code", "That code isn't right or has expired. Check the email or ask for a new code.")


def pick_expired() -> SignInError:
    return SignInError("pick_expired", "That choice has expired. Sign in again.")


# --- small helpers --------------------------------------------------------------------------------------------------


def _iso(value: Any) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


def company_name(owner: User) -> str:
    company = getattr(owner, "owned_company", None)
    return ((getattr(company, "name", "") or owner.company or "").strip()
            or (owner.full_name or "").strip() or "Your company")


def owner_first_name(owner: User) -> str:
    from z_devices.work_tasks import owner_first_name as _first

    return _first(owner)


def refusal(member: Member) -> SignInError | None:
    """Why this membership can't sign in (403 with core's codes), or None when it is eligible."""
    owner = member.owner
    if not owner.is_active:
        return SignInError("member_inactive", f"Your company's Zinwe account is not active. "
                                              f"Ask {owner_first_name(owner)}.", 403)
    if not member.is_active:
        return SignInError("member_inactive", f"You're no longer on this team in Zinwe. "
                                              f"Ask {owner_first_name(owner)}.", 403)
    if not app_access_on(member.pk):
        return SignInError("app_access_off", f"{owner_first_name(owner)} turned off the Zinwe app for you.", 403)
    return None


def memberships(email: str) -> list[Member]:
    """Every member row with this email, in any company (emails are stored lowercased)."""
    return list(Member.objects.select_related("owner").filter(email=otp.normalise_email(email)).order_by("pk"))


def eligible(email: str) -> list[Member]:
    return [m for m in memberships(email) if refusal(m) is None]


# --- step 1: ask for a code -----------------------------------------------------------------------------------------


def request_code(email: str, ip: str | None) -> None:
    """
    Step 1 (S1). The code is issued (and counted against the cooldown and hourly cap) whatever the email, so the
    answer never tells whether a member exists. Who gets it is decided, and the email sent, off the request path
    (`_start_send`): an eligible member's answer must not be slower than anyone else's (core §4.1, no enumeration by
    timing). A listed reviewer email (core §4.1.1) gets no code at all. Raises `otp.OtpThrottled`.

    Known and accepted (as in the owner's code flow, `z_auth.otp`): the 5 codes/hour per email cap and the 5 wrong
    tries per code are per email, so someone who knows a member's address can use up that hour for them. It ends by
    itself after the hour; keying the cap per email + IP would let one address be tried from many IPs instead.
    """
    email = otp.normalise_email(email)
    if review.is_reviewer(email):
        return
    code = otp.issue_code(email, PURPOSE, ip=ip)
    transaction.on_commit(lambda: _start_send(email, code), robust=True)


# Member code emails: queued for a fixed set of background threads (`z_auth.send_queue`), the same job for every
# request, so a busy server never sends in the request (which would make a member's answer slower than a stranger's).
code_sends = SendQueue("member-code", workers=4, maxsize=1000, logger="zinwe.member_signin")


def _start_send(email: str, code: str) -> None:
    """After commit: queue the job that looks up who may get the code and emails it. `ZINWE_MEMBER_CODE_INLINE`
    (tests) runs it in the request."""
    if getattr(settings, "ZINWE_MEMBER_CODE_INLINE", False):
        send_code_if_eligible(email, code)
        return
    code_sends.submit(send_code_if_eligible, email, code)


def send_code_if_eligible(email: str, code: str) -> bool:
    """Email the code when an eligible membership exists (the first one's name in the greeting). Never raises."""
    try:
        people = eligible(email)
        if not people:
            return False
        send_code_email(email, code, people[0].name)
        return True
    except Exception:  # noqa: BLE001 -- the member asks for a new code; the request already answered
        logger.exception("Member sign-in code email failed")
        return False


def send_code_email(email: str, code: str, name: str) -> None:
    """Plain text + HTML; the logo is the hosted file or the text wordmark (`_brand.html`), never an inline image."""
    from z_notification.services import notify

    notify(
        "email",
        email,
        "member_login_code",
        {
            "code": code,
            "first_name": (name or "").split(" ")[0] or "there",
            "minutes": int(otp.CODE_TTL.total_seconds() // 60),
        },
        ref=("z_auth.onetimecode", PURPOSE),
        redact=[code],
    )


# --- sessions -------------------------------------------------------------------------------------------------------


@dataclass
class ClientInfo:
    app: str = "zinwe"
    platform: str = "web"
    device_name: str = ""
    os_version: str = ""
    app_version: str = ""
    install_id: str = ""


def session_json(session: MemberSession, current: MemberSession | None = None, *, with_current: bool = True
                 ) -> dict[str, Any]:
    """SessionJSON (core §4.1). The owner's view leaves `current` out (and never shows an IP)."""
    out: dict[str, Any] = {
        "id": str(session.pk),
        "app": session.app,
        "platform": session.platform,
        "device_name": session.device_name,
        "app_version": session.app_version,
        "signed_in_at": _iso(session.created_at),
        "last_used_at": _iso(session.last_used_at),
    }
    if with_current:
        out["current"] = current is not None and session.pk == current.pk
    return out


def live_sessions(member: Member | int):
    """The member's signed-in phones and browsers: not revoked and used in the last 60 days, newest use first."""
    member_id = member if isinstance(member, int) else member.pk
    since = timezone.now() - timedelta(days=IDLE_DAYS)
    return MemberSession.objects.filter(member_id=member_id, revoked_at__isnull=True, last_used_at__gte=since
                                        ).order_by("-last_used_at", "-created_at")


def picture_url(member: Member, request: Any = None) -> str | None:
    from z_devices.pictures import picture_payload

    picture = picture_payload(member, request)
    return picture.get("url") if picture and picture.get("kind") == "photo" else None


def member_json(member: Member, request: Any = None) -> dict[str, Any]:
    from z_devices.pictures import picture_payload

    return {
        "id": member.pk,
        "name": member.name,
        "email": member.email,
        "role": member.role,
        "picture_url": picture_url(member, request),
        "picture": picture_payload(member, request),
    }


def company_json(owner: User) -> dict[str, str]:
    return {"name": company_name(owner), "owner_first_name": owner_first_name(owner)}


_UNREAD = object()


def files_send(owner: User, drive_state: Any = _UNREAD) -> str:
    """How a member's phone or browser may send files (core §4.3 `files_send`, member-api Q-M1 B): "none" until the
    company's Google Drive is connected, then "drive" (v1.8 A2). One place for `GET /api/member/me/` and
    `GET /api/member/today/`.
    Query budget: H1 is at 14 queries (15 for an owner on the free plan) against the §3.11 ceiling of 15, so the Drive
    lookup costs H1 no query of its own: `z_apps.today._member_scalars` reads the connection's state as one more
    scalar subquery of its one statement and passes it in here as `drive_state` (None = never connected). Without it
    (`GET /api/member/me/`) this reads the state itself (one query)."""
    from z_drive import status as drive_status

    if drive_state is _UNREAD:
        return drive_status.files_send(owner.pk)
    return drive_status.files_send_for(drive_state)


def signed_in_json(session: MemberSession, token: str, request: Any = None) -> dict[str, Any]:
    """SignedIn (core §4.1)."""
    return {
        "token": token,
        "session": session_json(session, session),
        "member": member_json(session.member, request),
        "company": company_json(session.owner),
        "consent": consent.consent_json(session),
    }


def create_session(member: Member, client: ClientInfo, *, via: str = MemberSession.Via.CODE,
                   ip: str | None = None) -> tuple[MemberSession, str]:
    """
    A new session for an eligible member. Returns (session, raw token); the token is shown once. A new session has not
    accepted the member notice yet (`consent.needs_acceptance`). More than `MAX_SESSIONS` live sessions: the oldest
    are revoked (`too_many`). Raises the membership's `SignInError` when it stopped being eligible meanwhile.
    """
    token = new_member_token()
    now = timezone.now()
    with transaction.atomic():
        # Serialise sign-ins of one member, so two at once can't both skip the cap, and against the owner's app access
        # switch / deactivate (`set_app_access`, `revoke.member` take the same lock): eligibility is checked again under
        # the lock, so a session can't commit after a revoke that it should have been part of (core §4.3, §4.4).
        locked = revoke.lock_member(member.pk)
        reason = refusal(locked) if locked is not None else invalid_code()
        if reason is not None:
            raise reason
        member = locked
        session = MemberSession.objects.create(
            member=member, owner_id=member.owner_id, token_hash=hash_member_token(token),
            app=client.app[:16], platform=client.platform[:16], device_name=client.device_name[:120],
            os_version=client.os_version[:64], app_version=client.app_version[:32],
            install_id=client.install_id[:64], created_at=now, last_used_at=now, last_ip=ip, signed_in_via=via,
        )
        # Only sessions the member can see count (`live_sessions`): an idle-expired one is already dead.
        live = list(live_sessions(member.pk).values_list("pk", flat=True))
        if len(live) > MAX_SESSIONS:
            revoke.member_sessions(MemberSession.objects.filter(pk__in=live[MAX_SESSIONS:]),
                                   MemberSession.RevokeReason.TOO_MANY)
        transaction.on_commit(lambda: track(
            "member.signed_in", {"app": session.app, "platform": session.platform, "via": via},
            actor_email=member.email, ref=member,
        ))
    session.member, session.owner = member, member.owner
    return session, token


# --- step 2: verify, and 2b: select ---------------------------------------------------------------------------------


@dataclass
class VerifyResult:
    session: MemberSession | None = None
    token: str = ""
    pick: MemberPick | None = None
    choices: list[Member] | None = None


def _first_refusal(people: list[Member]) -> SignInError:
    """No membership is eligible: the clearest reason (app access off before removed / company paused)."""
    reasons = [refusal(m) for m in people]
    for wanted in ("app_access_off", "member_inactive"):
        for reason in reasons:
            if reason is not None and reason.code == wanted:
                return reason
    return invalid_code()


def _pick_or_sign_in(email: str, client: ClientInfo, via: str, ip: str | None) -> VerifyResult:
    people = memberships(email)
    if not people:
        return VerifyResult()  # the caller answers invalid_code
    ok = [m for m in people if refusal(m) is None]
    if not ok:
        raise _first_refusal(people)
    if len(ok) == 1:
        session, token = create_session(ok[0], client, via=via, ip=ip)
        return VerifyResult(session=session, token=token)
    pick = MemberPick.objects.create(
        email=email, member_ids=[m.pk for m in ok], expires_at=timezone.now() + MemberPick.PICK_TTL,
    )
    return VerifyResult(pick=pick, choices=ok)


def verify(email: str, code: str, client: ClientInfo, ip: str | None) -> VerifyResult:
    """
    Step 2 (S2). Raises `SignInError`: 400 `invalid_code` (wrong / expired / burnt / no such member: one message),
    403 `app_access_off` / `member_inactive` (only after a correct code). Wrong tries burn the code after 5
    (`otp.verify_code`, called outside any transaction so a wrong try is always counted).
    """
    email = otp.normalise_email(email)
    if review.is_reviewer(email):
        return _verify_reviewer(email, code, client, ip)
    if not otp.verify_code(email, PURPOSE, code):
        raise invalid_code()
    result = _pick_or_sign_in(email, client, MemberSession.Via.CODE, ip)
    if result.session is None and result.pick is None:
        raise invalid_code()
    return result


def _verify_reviewer(email: str, code: str, client: ClientInfo, ip: str | None) -> VerifyResult:
    """Core §4.1.1: only the listed code, only for this email, 5 wrong tries lock it for an hour; every try logged."""
    if review.is_locked(email) or not review.code_matches(email, code):
        review.track_try(email, False, client.app, client.app_version)
        raise invalid_code()
    review.track_try(email, True, client.app, client.app_version)
    result = _pick_or_sign_in(email, client, MemberSession.Via.REVIEW, ip)
    if result.session is None and result.pick is None:
        raise invalid_code()
    return result


def select(pick_token: str, member_id: Any, client: ClientInfo, ip: str | None) -> tuple[MemberSession, str]:
    """
    Step 2b (S3): the chosen membership from a pick. 400 `pick_expired` when the token is unknown, expired, already
    used, or `member_id` isn't one of that pick's members. Single use across API workers: the row is claimed with a
    conditional UPDATE. A membership switched off since verify answers its 403. Returns (session, token).
    """
    import uuid as _uuid

    try:
        pick_id = _uuid.UUID(str(pick_token))
        member_id = int(member_id)
    except (TypeError, ValueError, AttributeError):
        raise pick_expired() from None
    now = timezone.now()
    pick = MemberPick.objects.filter(pk=pick_id, used_at__isnull=True, expires_at__gt=now).first()
    if pick is None or member_id not in [int(i) for i in (pick.member_ids or [])]:
        raise pick_expired()
    # The claim is its own step, committed before anything below can refuse: a pick that answered a 403 is spent too
    # (single use, core §4.1), never brought back by the refusal's rollback.
    with transaction.atomic():
        claimed = MemberPick.objects.filter(pk=pick.pk, used_at__isnull=True, expires_at__gt=now).update(used_at=now)
    if claimed != 1:
        raise pick_expired()
    member = Member.objects.select_related("owner").filter(pk=member_id, email=pick.email).first()
    if member is None:
        raise pick_expired()
    reason = refusal(member)
    if reason is not None:
        raise reason
    # A reviewer email can only have reached a pick through its reviewer code (step 1 never sends it one).
    via = MemberSession.Via.REVIEW if review.is_reviewer(pick.email) else MemberSession.Via.CODE
    return create_session(member, client, via=via, ip=ip)


# --- signing out ----------------------------------------------------------------------------------------------------


def logout(session: MemberSession) -> None:
    """S4: this phone or browser signs out (path 1)."""
    revoke.member_sessions(MemberSession.objects.filter(pk=session.pk), MemberSession.RevokeReason.SIGNED_OUT)


def sign_out_one(member_id: int, session_id: Any, reason: str) -> bool:
    """S7 / owner DELETE: one session of this member (paths 2, 3). False when it isn't this member's."""
    session = MemberSession.objects.filter(member_id=member_id, pk=session_id).first()
    if session is None:
        return False
    revoke.member_sessions(MemberSession.objects.filter(pk=session.pk), reason)
    return True


def sign_out_all(member_id: int, reason: str, keep: MemberSession | None = None) -> int:
    """S8 / owner sign-out-all: every live session of this member, maybe keeping the caller's (paths 2, 3). Counts
    only the sessions the lists show (`live_sessions`); an idle-expired one is refused already and stays as it is."""
    queryset = live_sessions(member_id)
    if keep is not None:
        queryset = queryset.exclude(pk=keep.pk)
    return revoke.member_sessions(queryset, reason)


# --- the owner's app access switch ----------------------------------------------------------------------------------


def set_app_access(member: Member, enabled: bool, by: User | None = None) -> None:
    """
    PATCH `app_access` (core §4.3, §4.4 path 4). Off: every session of the member revoked (`app_access_off`) and their
    push rows deleted; new sign-ins are refused. The member's PCs keep working (app access is about phones and the
    member web). On: only allows signing in again (revoked sessions stay revoked).
    """
    with transaction.atomic():
        revoke.lock_member(member.pk)  # the lock `create_session` takes: no sign-in commits past this revoke
        MemberAppAccess.objects.update_or_create(
            member=member, defaults={"enabled": bool(enabled), "changed_at": timezone.now(), "changed_by": by},
        )
        if not enabled:
            revoke.member_sessions(MemberSession.objects.filter(member=member),
                                   MemberSession.RevokeReason.APP_ACCESS_OFF)
            revoke._delete_push(member_id=member.pk)
        transaction.on_commit(lambda: track(
            "member.app_access", {"enabled": bool(enabled), "email": member.email},
            actor_email=by.email if by else "", ref=member,
        ))


# core C48(c): which live sessions count as a phone in `sessions_by_kind`; every other platform (member web, the
# Chrome extension) is a browser, so `phone + browser == app_sessions` always.
PHONE_PLATFORMS = ("android", "ios")


def app_summary(member_ids: list[int]) -> dict[int, dict[str, Any]]:
    """`app_access`, `app_sessions` (live sessions) and `sessions_by_kind` ({phone, browser}, core C48(c), DECISIONS
    L73(2)) for the owner's member list, in two queries."""
    off = set(MemberAppAccess.objects.filter(member_id__in=member_ids, enabled=False).values_list("member_id", flat=True))
    since = timezone.now() - timedelta(days=IDLE_DAYS)
    kinds: dict[int, dict[str, int]] = {mid: {"phone": 0, "browser": 0} for mid in member_ids}
    rows = (MemberSession.objects.filter(member_id__in=member_ids, revoked_at__isnull=True, last_used_at__gte=since)
            .values("member_id", "platform").annotate(n=Count("pk")).values_list("member_id", "platform", "n"))
    for mid, platform, n in rows:
        kinds[mid]["phone" if platform in PHONE_PLATFORMS else "browser"] += n
    return {
        mid: {"app_access": mid not in off, "app_sessions": kinds[mid]["phone"] + kinds[mid]["browser"],
              "sessions_by_kind": kinds[mid]}
        for mid in member_ids
    }


# --- clean-up (run_jobs) --------------------------------------------------------------------------------------------


@dataclass
class CleanupResult:
    sessions: int = 0
    picks: int = 0

    def summary(self) -> str:
        return f"{self.sessions} old member sessions, {self.picks} old company picks deleted"


def prune() -> CleanupResult:
    """
    Hourly (core §8): delete member sessions revoked more than 30 days ago or idle for over 30 days past their 60-day
    expiry, and company picks older than a day.
    """
    now = timezone.now()
    old = now - timedelta(days=30)
    _, sessions = MemberSession.objects.filter(
        Q(revoked_at__lt=old) | Q(last_used_at__lt=now - timedelta(days=IDLE_DAYS + 30))
    ).delete()
    _, picks = MemberPick.objects.filter(created_at__lt=now - timedelta(days=1)).delete()
    return CleanupResult(sessions.get("z_apps.MemberSession", 0), picks.get("z_apps.MemberPick", 0))
