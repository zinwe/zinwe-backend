"""
Test-only views and URLconf for the member auth tests (not a test module, never mounted in `config/urls.py`).

They stand in for the member routes K2 and later lanes add, using exactly the class sets of `member-api.md` §2.1:
`M` = MemberTokenAuthentication + IsMemberApp; `T·D·M` = Token + Device + Member with `IsOwner | IsMemberActor`;
`T·M` = Token + Member with `IsOwner | IsMemberApp`. Kept as an underscore module like `z_auth/_testing.py`; if it were
ever mounted, the real-URLconf sweep would flag its member views as unlisted openings.
"""
from __future__ import annotations

from django.urls import path
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from z_devices.authentication import DeviceScopedThrottle, DeviceTokenAuthentication, IsOwner

from .actor import actor
from .authentication import IsMemberActor, IsMemberApp, MemberScopedThrottle, MemberTokenAuthentication
from .consent import ConsentGate


class MemberProbe(APIView):
    """`M`: a member session only."""

    authentication_classes = [MemberTokenAuthentication]
    permission_classes = [IsMemberApp, ConsentGate]
    throttle_classes = [MemberScopedThrottle]
    throttle_scope = "device_tasks"

    def get(self, request: Request, item_id: int | None = None) -> Response:
        who = actor(request)
        if item_id is not None and item_id != who.member_id:
            # Stands in for "another company's / member's object": 404, never someone else's data.
            from django.http import Http404

            raise Http404
        return Response({"kind": who.kind, "member_id": who.member_id, "owner_id": who.owner.pk})

    def delete(self, request: Request, item_id: int | None = None) -> Response:
        """A write on an id route: the object is looked up for this member first, so another company gets 404."""
        who = actor(request)
        if item_id is None or item_id != who.member_id:
            from django.http import Http404

            raise Http404
        return Response(status=204)


class MixedProbe(APIView):
    """`T·D·M`: owner token, a PC with a member, or a member session; one arm per kind (member-api §2.2 rule 1)."""

    authentication_classes = [TokenAuthentication, DeviceTokenAuthentication, MemberTokenAuthentication]
    permission_classes = [IsOwner | IsMemberActor, ConsentGate]
    throttle_scope = "device_tasks"

    def get_throttles(self):  # type: ignore[no-untyped-def]
        kind = actor(self.request).kind
        if kind == "member":
            return [MemberScopedThrottle()]
        if kind == "device":
            return [DeviceScopedThrottle()]
        return []

    def get(self, request: Request) -> Response:
        who = actor(request)
        if who.kind == "owner":
            return Response({"kind": "owner", "owner_id": who.owner.pk})
        if who.kind in ("device", "member"):
            return Response({"kind": who.kind, "member_id": who.member_id})
        raise PermissionDenied


class OwnerOrMemberProbe(APIView):
    """`T·M`: owner token or a member session (push routes X1-X2); a PC token is never taken."""

    authentication_classes = [TokenAuthentication, MemberTokenAuthentication]
    permission_classes = [IsOwner | IsMemberApp, ConsentGate]
    throttle_scope = "device_tasks"

    def get_throttles(self):  # type: ignore[no-untyped-def]
        return [MemberScopedThrottle()] if actor(self.request).kind == "member" else []

    def get(self, request: Request) -> Response:
        who = actor(request)
        return Response({"kind": who.kind, "owner_id": who.owner.pk})


class OwnerProbe(APIView):
    """An owner-only view with the default auth classes."""

    permission_classes = [IsOwner]

    def get(self, request: Request) -> Response:
        return Response({"owner_id": request.user.pk})


class UnlistedMemberProbe(MemberProbe):
    """Takes a member token but is missing from the sweep's ROUTE_KINDS: the sweep must flag it."""


urlpatterns = [
    path("api/member/probe/", MemberProbe.as_view()),
    path("api/member/probe/<int:item_id>/", MemberProbe.as_view()),
    path("api/tasks/probe/", MixedProbe.as_view()),
    path("api/push/probe/", OwnerOrMemberProbe.as_view()),
    path("api/devices/owner-probe/", OwnerProbe.as_view()),
]

# Same, plus a member opening the sweep doesn't know about (and in a forbidden place).
urlpatterns_with_leak = urlpatterns + [
    path("api/devices/leaky/", UnlistedMemberProbe.as_view()),
]
