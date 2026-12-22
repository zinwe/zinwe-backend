"""
Owner Drive routes `/api/drive/*` (v18 §3.3, §3.5, §3.9.1, §3.13) and the staff pill route.

Auth: the owner's `Token` ONLY (TokenAuthentication, never session cookies, so no browser can be tricked into a
cross-site call) + `IsOwner` (never a PC, never a member session; member-api M1 as amended by C47/A6: `/api/drive/` is
an owner-only prefix) + `IsNotStaff` (§3.13: staff "—"). Version gate: `z_apps.middleware.AppVersionGate` covers
these like every owner route the apps call (core §6 as amended by A10); the callback is exempt there.

The callback is public (`AllowAny`, no authentication class at all, so no cookie is read): the `state` is the proof.
"""
from __future__ import annotations

from typing import Any

from django.http import HttpResponseRedirect
from django.shortcuts import get_object_or_404
from rest_framework.authentication import TokenAuthentication
from rest_framework.permissions import AllowAny, BasePermission, IsAdminUser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from z_devices.authentication import IsOwner

from . import oauth, rules, status
from .config import DriveRefused, require_enabled


def refused(exc: DriveRefused) -> Response:
    return Response(exc.body(), status=exc.status)


class IsNotStaff(BasePermission):
    """v18 §3.13: staff get "—" on the owner Drive routes (a staff account has no company to connect)."""

    def has_permission(self, request: Request, view: Any) -> bool:
        return not getattr(request.user, "is_staff", False)


class _OwnerDriveView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsOwner, IsNotStaff]

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, DriveRefused):
            return refused(exc)
        return super().handle_exception(exc)


class DriveStatusView(_OwnerDriveView):
    """GET /api/drive/ -> DriveStatus (never a token). `enabled: false` when this server has no Drive config."""

    def get(self, request: Request) -> Response:
        return Response(status.status_json(request.user))


class ConnectView(_OwnerDriveView):
    """POST /api/drive/connect/ -> {auth_url, expires_in}. 10 per hour per owner."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "drive_connect"

    def post(self, request: Request) -> Response:
        return Response(oauth.start(request.user))


class PeekView(_OwnerDriveView):
    """POST /api/drive/connect/peek/ {pending} -> {google_email} (core C48(a)); 404 not_your_pending otherwise.
    Read-only: the finish screen shows the account before the owner taps Connect."""

    def post(self, request: Request) -> Response:
        data = request.data if isinstance(request.data, dict) else {}
        return Response(oauth.peek(request.user, data.get("pending")))


class FinishView(_OwnerDriveView):
    """POST /api/drive/connect/finish/ {pending} -> DriveStatus; 400 pending_expired; 403 not_your_pending."""

    def post(self, request: Request) -> Response:
        data = request.data if isinstance(request.data, dict) else {}
        return Response(oauth.finish(request.user, data.get("pending")))


class DisconnectView(_OwnerDriveView):
    """POST /api/drive/disconnect/ -> DriveStatus (revoked at Google, tokens wiped, files and rules kept)."""

    def post(self, request: Request) -> Response:
        return Response(oauth.disconnect(request.user))


class RulesView(_OwnerDriveView):
    """PUT /api/drive/rules/ {mode, rules} -> {mode, version, rules}; 400 per field."""

    def put(self, request: Request) -> Response:
        require_enabled()
        try:
            saved = rules.save(request.user, request.user, request.data)
        except rules.RulesInvalid as exc:
            return Response(exc.errors, status=400)
        return Response(saved.json())


class CallbackView(APIView):
    """GET /api/drive/callback/?code=&state= (Google's redirect) -> 302 to the Storage page (fixed target)."""

    authentication_classes: list[Any] = []
    permission_classes = [AllowAny]

    def get(self, request: Request) -> HttpResponseRedirect:
        response = HttpResponseRedirect(oauth.callback(request.query_params))
        response["Cache-Control"] = "no-store"
        response["Referrer-Policy"] = "no-referrer"
        return response


# --- staff (console CN1, v18 §3.13) ---------------------------------------------------------------------------------


class StaffCustomerDriveView(APIView):
    """GET /api/admin/customers/<id>/drive/ -> {state, connected_at, last_error_code, files_on_drive}.
    No file names, no Google email, no Drive ids, never a token."""

    permission_classes = [IsAdminUser]

    def get(self, request: Request, pk: int) -> Response:
        from django.contrib.auth import get_user_model

        from z_chat.models import ChatFile

        user = get_object_or_404(get_user_model(), pk=pk, is_staff=False)
        row = status.connection(user.pk)
        files = ChatFile.objects.filter(owner=user, store="drive", drive_state="ready", reuse_of__isnull=True).count()
        return Response({
            "state": status.state_of(row),
            "connected_at": status._iso(row.connected_at) if row is not None else None,
            "last_error_code": (row.last_error_code or None) if row is not None else None,
            "files_on_drive": files,
        })
