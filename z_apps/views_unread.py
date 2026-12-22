"""
`GET /api/unread/` (v1.9 BD9, specs/v19.md §3.4, member-api §3 new row; auth `T·M`): `{"chats", "admin_chat",
"total"}` for the extension badge (EXT-08) and later the phone apps. The owner's `Token` or a member session with the
current notice; never a PC token, never a session cookie. Throttle `device_chat`, per member for a member
(`MemberScopedThrottle`), per owner for an owner. The `X-Zinwe-App` gate (core §6) covers it like every `/api/` route.
"""
from __future__ import annotations

from rest_framework.authentication import TokenAuthentication
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from z_devices.authentication import IsOwner

from .actor import actor
from .authentication import IsMemberApp, MemberScopedThrottle, MemberTokenAuthentication
from .consent import ConsentGate
from .unread import unread_for


class UnreadView(APIView):
    authentication_classes = [TokenAuthentication, MemberTokenAuthentication]
    permission_classes = [IsOwner | IsMemberApp, ConsentGate]
    throttle_scope = "device_chat"

    def get_throttles(self):  # type: ignore[no-untyped-def]
        return [MemberScopedThrottle()] if actor(self.request).kind == "member" else [ScopedRateThrottle()]

    def get(self, request: Request) -> Response:
        response = Response(unread_for(actor(request)))
        response["Cache-Control"] = "private, no-store"
        return response
