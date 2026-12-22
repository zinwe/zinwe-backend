"""
BE-06 (v1.8): the Home summary calls (specs/v18.md §3.11, §3.13; member-api H1; core C47 A10).

- `GET /api/member/today/` (H1): `M` (member-api §2.1): a `Member` token only, the consent gate, per-member throttle.
- `GET /api/owner/today/` (H2, the Business app's Home): the owner's DRF `Token` only (never a session cookie, never a
  PC or member token, never a staff account: §3.13 "S —"); `/api/owner/` is an owner-only prefix (member-api M1, A6).

Both sit behind the minimum app version gate (core §6): the `z_apps.middleware.AppVersionGate` middleware covers every
`/api/` route an app calls, so an app below the staff minimum gets 426 `update_required` before these views run.
Throttle `summary` 60/min per caller (§3.14): per member (phones and member web share it) or per owner account.
"""
from __future__ import annotations

from typing import Any

from rest_framework.authentication import TokenAuthentication
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from z_devices.authentication import IsOwner

from . import today
from .views import MemberView


class IsCompanyOwner(IsOwner):
    """`IsOwner` (a real owner account on a `Token`, never a PC or member session) that is not a staff account: staff
    have no company of their own and no business reading one through an owner route (§3.13)."""

    def has_permission(self, request: Request, view: Any) -> bool:
        return super().has_permission(request, view) and not request.user.is_staff


class MemberTodayView(MemberView):
    """H1 `GET /api/member/today/`: the member's own day, PC, open tasks and unread chats in one call."""

    throttle_scope = "summary"

    def get(self, request: Request) -> Response:
        return Response(today.member_today(self.session, request))


class OwnerTodayView(APIView):
    """H2 `GET /api/owner/today/`: the team's day for the owner's Home (Business app)."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsCompanyOwner]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "summary"

    def get(self, request: Request) -> Response:
        return Response(today.owner_today(request.user, request))
