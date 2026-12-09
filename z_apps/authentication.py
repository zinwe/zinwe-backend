"""
`Authorization: Member <token>` -- auth for the member apps (phone apps, member web; contract `core.md` §4.2).

Deliberately NOT in DEFAULT_AUTHENTICATION_CLASSES (same reasoning as the PC token, `z_devices/authentication.py`):
member views opt in, so a member token can never reach an owner view. The views that take it are exactly the rows of
`contracts/member-api.md` §3; the auth sweep (`z_apps/test_auth_sweep.py`) fails on any other opening.

The token authenticates as `(MemberPrincipal, MemberSession)`. `MemberPrincipal` is **not** a `User`, so no view that
checks for the owner (the hardened `IsOwner`, `z_apps.actor.actor`) can mistake a member for the owner.
"""
from __future__ import annotations

import ipaddress
from typing import Any

from django.utils import timezone
from rest_framework import authentication, exceptions, permissions
from rest_framework.request import Request
from rest_framework.throttling import BaseThrottle, ScopedRateThrottle

from .models import STATE_REVOKE_REASONS, TOUCH_EVERY, MemberSession, app_access_on
from .tokens import TOKEN_PREFIX, hash_member_token


class MemberPrincipal:
    """
    `request.user` for a member call. Not a `User` and not a model: `pk` is None and it has no related managers, so
    owner code paths (`request.user.members`, `Task.objects.filter(owner=request.user)`) can't run with it by
    accident. `owner` / `member` are the session's.
    """

    is_authenticated = True
    is_anonymous = False
    is_active = True
    is_staff = False
    is_superuser = False
    pk = None
    id = None

    def __init__(self, session: MemberSession) -> None:
        self.session = session
        self.owner = session.owner
        self.owner_id = session.owner_id
        self.member = session.member
        self.member_id = session.member_id

    def __str__(self) -> str:
        return f"member {self.member_id} (session {self.session.pk})"

    def __repr__(self) -> str:
        return f"<MemberPrincipal member={self.member_id} session={self.session.pk}>"

    def has_perm(self, perm: str, obj: Any = None) -> bool:  # Django admin / DjangoModelPermissions: never
        return False

    def has_perms(self, perms: Any, obj: Any = None) -> bool:
        return False

    def has_module_perms(self, app_label: str) -> bool:
        return False


class MemberAuthFailed(exceptions.AuthenticationFailed):
    """401 with core's body shape `{"code", "detail"}` (core §3.13, §4.2)."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__({"code": code, "detail": detail}, code=code)


def _owner_first_name(owner: Any) -> str:
    from z_devices.work_tasks import owner_first_name

    return owner_first_name(owner)


def client_ip(request: Request) -> str | None:
    """
    The caller's address as the throttles see it: DRF's `get_ident()`, which honours `NUM_PROXIES` (the hop nginx
    appended, core X-14), never the client-written first `X-Forwarded-For` hop of `z_main.client.get_client_ip`. Used
    for every IP z_apps records (`MemberSession.last_ip`, `OneTimeCode.ip`), so staff never see an address the caller
    chose. None when it isn't an IP address.
    """
    ident = (BaseThrottle().get_ident(request) or "").strip()
    try:
        ipaddress.ip_address(ident)
    except ValueError:
        return None
    return ident


def _revoked() -> MemberAuthFailed:
    return MemberAuthFailed("session_revoked", "You were signed out. Sign in again.")


def check_session(session: MemberSession, now: Any = None, access_on: bool | None = None) -> None:
    """
    The member session check (core §4.2), used by `MemberTokenAuthentication` and later by the live ticket and z_live:
    not revoked, not idle-expired, the company account active, the member active, app access on. Raises
    `MemberAuthFailed` with the contract's `code`.

    Order: a session that ended for its own reason (signed out, too many, owner signed it out, ...) or idled out answers
    the flat `session_revoked` / `session_expired` first, so an old token learns nothing about the member or company.
    A session revoked because the owner turned the app off or removed the member says so while that lasts (core §4.4
    rows 4, 5, `STATE_REVOKE_REASONS`), and `session_revoked` once it is over (app access back on only allows signing
    in again, core §4.3).

    `access_on`: the member's app access when the caller already read it (z_live's batched recheck); read here
    otherwise.
    """
    now = now or timezone.now()
    if session.revoked_at is not None and session.revoke_reason not in STATE_REVOKE_REASONS:
        raise _revoked()
    if session.idle_expired(now):
        raise MemberAuthFailed("session_expired", "You were signed out because this app wasn't used for a while. "
                                                  "Sign in again.")
    owner = session.owner
    member = session.member
    # Staff moved the member to another company in Django admin: this session belongs to the old one.
    if member.owner_id != session.owner_id:
        raise _revoked()
    # A store reviewer's session ends with the review: once its email is off `ZINWE_REVIEW_LOGINS` (core §4.1.1).
    if session.signed_in_via == MemberSession.Via.REVIEW:
        from . import review

        if not review.is_reviewer(member.email):
            raise _revoked()
    if not owner.is_active:
        raise MemberAuthFailed("member_inactive", f"Your company's Zinwe account is not active. "
                                                  f"Ask {_owner_first_name(owner)}.")
    if not member.is_active:
        raise MemberAuthFailed("member_inactive", f"You're no longer on this team in Zinwe. "
                                                  f"Ask {_owner_first_name(owner)}.")
    if not (app_access_on(member.pk) if access_on is None else access_on):
        raise MemberAuthFailed("app_access_off", f"{_owner_first_name(owner)} turned off the Zinwe app for you.")
    if session.revoked_at is not None:
        raise _revoked()


class MemberTokenAuthentication(authentication.BaseAuthentication):
    keyword = "Member"

    def authenticate(self, request: Request):  # type: ignore[no-untyped-def]
        parts = authentication.get_authorization_header(request).split()
        # The keyword is matched case-insensitively, as DRF's TokenAuthentication does, so `member zm_...` gets the
        # coded 401s below rather than a bare anonymous 401.
        if not parts or parts[0].decode("latin-1").lower() != self.keyword.lower():
            return None
        if len(parts) != 2:
            raise MemberAuthFailed("session_revoked", "Invalid member token header.")
        token = parts[1].decode("latin-1")
        if not token.startswith(TOKEN_PREFIX):
            raise MemberAuthFailed("session_revoked", "You were signed out. Sign in again.")
        session = (
            MemberSession.objects.select_related("owner", "member")
            .filter(token_hash=hash_member_token(token))
            .first()
        )
        if session is None:
            # Unknown = deleted after a revoke (run_jobs clean-up) or never issued: the same answer as revoked.
            raise MemberAuthFailed("session_revoked", "You were signed out. Sign in again.")
        now = timezone.now()
        check_session(session, now)
        self._touch(request, session, now)
        return MemberPrincipal(session), session

    @staticmethod
    def _touch(request: Request, session: MemberSession, now: Any) -> None:
        """`last_used_at` (and `last_ip`) at most every 5 minutes (core §4.2)."""
        if session.last_used_at is not None and now - session.last_used_at < TOUCH_EVERY:
            return
        ip = client_ip(request)
        MemberSession.objects.filter(pk=session.pk, revoked_at__isnull=True).update(last_used_at=now, last_ip=ip)
        session.last_used_at, session.last_ip = now, ip

    def authenticate_header(self, request: Request) -> str:
        # Makes DRF answer 401 (not 403): the app signs out and shows the sign-in screen.
        return self.keyword


class IsMemberApp(permissions.BasePermission):
    """A member signed in on a phone or the member web (a `MemberSession`), nothing else."""

    def has_permission(self, request: Request, view) -> bool:  # type: ignore[no-untyped-def]
        return isinstance(request.auth, MemberSession) and isinstance(request.user, MemberPrincipal)


class IsMemberActor(permissions.BasePermission):
    """A member acting for themselves: a PC with a member (`Device`), or a member session."""

    def has_permission(self, request: Request, view) -> bool:  # type: ignore[no-untyped-def]
        from .actor import actor

        try:
            who = actor(request)
        except exceptions.PermissionDenied:
            return False
        return who.kind == "member" or (who.kind == "device" and who.member_id is not None)


class MemberScopedThrottle(ScopedRateThrottle):
    """
    `throttle_scope` per member (`member-<id>`, core §4.2, member-api M4), not per IP: an office of phones behind one
    address must not share a limit. A member's phone and member web share one bucket; their PC (`device-<pk>`,
    `DeviceScopedThrottle`) is separate. Anything else falls back to the client IP.
    """

    def get_cache_key(self, request: Request, view) -> str | None:  # type: ignore[no-untyped-def]
        session = request.auth
        ident = f"member-{session.member_id}" if isinstance(session, MemberSession) else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}
