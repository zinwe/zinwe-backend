"""
v2.0 (specs/v20.md V9, V13): the share-in target picker and the owner's "send the app link" call.

- V9 `GET /api/member/share/targets/` (M: a `Member` token, consent gate, `member_session` 120/min) and
  `GET /api/devices/share/targets/` (O: the owner's DRF `Token` only, no staff, no throttle). Shape: `z_apps.share`.
- V13 `POST /api/devices/members/app-invite/` (O, throttle `app_invite` 10/hour per owner). Logic: `z_apps.invite`.

Every route sits behind the minimum app version gate (`z_apps.middleware.AppVersionGate`, core §6): 426 first.
"""
from __future__ import annotations

from typing import Any

from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import invite, share
from .views import MemberView
from .views_today import IsCompanyOwner


def _no_store(response: Response) -> Response:
    response["Cache-Control"] = "no-store"
    return response


class MemberShareTargetsView(MemberView):
    """V9 `GET /api/member/share/targets/`: where the member can send a shared text, link or file."""

    def get(self, request: Request) -> Response:
        try:
            query = share.parse(request.query_params)
        except share.BadQuery as exc:
            return Response(exc.body(), status=status.HTTP_400_BAD_REQUEST)
        return _no_store(Response(share.for_member(self.session, query, request)))


class OwnerShareTargetsView(APIView):
    """V9 `GET /api/devices/share/targets/`: the same shape for the owner (Business app)."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsCompanyOwner]

    def get(self, request: Request) -> Response:
        try:
            query = share.parse(request.query_params)
        except share.BadQuery as exc:
            return Response(exc.body(), status=status.HTTP_400_BAD_REQUEST)
        return _no_store(Response(share.for_owner(request.user, query, request)))


def _invite_body(data: Any) -> tuple[list[int] | None, bool, dict[str, list[str]] | None]:
    """`{"member_ids": [..]}` (1..500 ids) or `{"all": true}`, never both and never neither."""
    if not isinstance(data, dict):
        return None, False, {"member_ids": ['Send {"member_ids": [...]} or {"all": true}.']}
    everyone = data.get("all") is True
    raw = data.get("member_ids")
    if everyone and raw is not None:
        return None, False, {"all": ['Send either "member_ids" or "all", not both.']}
    if everyone:
        return None, True, None
    if "all" in data and data.get("all") is not False:
        return None, False, {"all": ["Use true."]}
    if not isinstance(raw, list) or not raw:
        return None, False, {"member_ids": ["Pick at least one member."]}
    if len(raw) > invite.MAX_IDS:
        return None, False, {"member_ids": [f"Pick at most {invite.MAX_IDS} members."]}
    if any(isinstance(i, bool) or not isinstance(i, int) or i < 1 for i in raw):
        return None, False, {"member_ids": ["Use member ids (whole numbers)."]}
    return raw, False, None


class OwnerAppInviteView(APIView):
    """V13 `POST /api/devices/members/app-invite/`: email the Zinwe app link to picked members (or all)."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsCompanyOwner]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "app_invite"

    def post(self, request: Request) -> Response:
        member_ids, everyone, error = _invite_body(request.data)
        if error:
            return Response(error, status=status.HTTP_400_BAD_REQUEST)
        try:
            result = invite.send(request.user, member_ids=member_ids, everyone=everyone)
        except invite.NotYourMember:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        except invite.AppsNotPublic:
            return Response({"code": "apps_not_public", "detail": invite.APPS_NOT_PUBLIC},
                            status=status.HTTP_409_CONFLICT)
        return Response(result.json())
