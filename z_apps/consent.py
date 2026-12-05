"""
Member consent version (contract `core.md` §4.5, F-11, LEGAL-06).

Each member session records the member notice version it accepted (`MemberSession.consent_version` / `consent_at`,
like `Device.consent_version` for PCs). The current version is `settings.ZINWE_MEMBER_CONSENT_VERSION`. While a
session's version differs from it, every member route answers 403 `{"code": "consent_required"}`, except the few that
must always work (see `ConsentGate`): reading `me/`, accepting, and every way of signing out.
"""
from __future__ import annotations

from typing import Any

from django.conf import settings
from django.utils import timezone
from rest_framework import permissions
from rest_framework.exceptions import PermissionDenied

from .models import MemberSession

NOTICE_URL = "/legal/member-notice"


def current_version() -> str:
    return (getattr(settings, "ZINWE_MEMBER_CONSENT_VERSION", "") or "").strip()[:20]


def needs_acceptance(session: MemberSession) -> bool:
    current = current_version()
    return bool(current) and (session.consent_version or "") != current


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


def consent_json(session: MemberSession) -> dict[str, Any]:
    """ConsentJSON (core §4.1)."""
    return {
        "version": session.consent_version or None,
        "accepted_at": _iso(session.consent_at),
        "current_version": current_version() or None,
        "needs_acceptance": needs_acceptance(session),
        "notice_url": NOTICE_URL,
    }


class WrongVersion(Exception):
    """`POST /api/member/consent/` with a version that isn't the current one."""


def accept(session: MemberSession, version: str) -> MemberSession:
    """Record that this session accepted `version` (it must be the current one). Logged with the version only."""
    from z_analytics.services import track

    version = (version or "").strip()
    if not version or version != current_version():
        raise WrongVersion()
    session.consent_version = version
    session.consent_at = timezone.now()
    MemberSession.objects.filter(pk=session.pk).update(
        consent_version=session.consent_version, consent_at=session.consent_at
    )
    track("member.consent", {"version": version}, actor_email=session.member.email, ref=session.member)
    return session


class ConsentRequired(PermissionDenied):
    """403 `{"code": "consent_required", "detail"}` (core §4.5, §3.13)."""

    def __init__(self) -> None:
        super().__init__({"code": "consent_required",
                          "detail": "We updated the member notice. Read it and accept it to keep using Zinwe."})


class ConsentGate(permissions.BasePermission):
    """
    On every member route: a member session that hasn't accepted the current notice gets 403 `consent_required`.
    Any other caller (owner, PC) passes, so it sits beside `IsOwner | IsMemberActor` on multi-kind routes.

    A view sets `consent_exempt = True` for the routes core §4.5 keeps open: `GET me/`, `POST consent/`,
    `POST auth/logout/`, `GET sessions/`, `DELETE sessions/<uuid>/`, `POST sessions/sign-out-all/` (signing out must
    always work, X-14), `GET /api/app/version/` and `DELETE /api/push/device/`. A per-method exemption is a set:
    `consent_exempt = {"DELETE"}`.
    """

    def has_permission(self, request: Any, view: Any) -> bool:
        session = getattr(request, "auth", None)
        if not isinstance(session, MemberSession):
            return True
        exempt = getattr(view, "consent_exempt", False)
        if exempt is True or (isinstance(exempt, (set, frozenset, tuple, list)) and request.method in exempt):
            return True
        if needs_acceptance(session):
            raise ConsentRequired()
        return True
