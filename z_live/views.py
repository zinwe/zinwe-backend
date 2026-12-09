"""
`POST /api/live/ticket/` and `GET /api/live/config/` (contract `core.md` §3.1, §3.3; member-api X3, auth T·D·M), and
the staff switch `GET|PATCH /api/admin/live/companies/<owner_id>/` (core §7.1).

Callers: the owner's `Token` (never a session cookie), a PC's `Device` token, a member's `Member` token. A PC with no
member gets `{"enabled": false, "reason": "no_member"}` and keeps polling (core §3.2); it never gets a ticket. A member
session that hasn't accepted the current notice gets 403 `consent_required` (core §4.5). Throttle `live_ticket`
60/min per subject (`o<id>` / `m<id>`; a member's PC and phones share it).
"""
from __future__ import annotations

import hashlib
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.authentication import TokenAuthentication
from rest_framework.permissions import IsAdminUser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from z_apps import revoke
from z_apps.actor import actor
from z_apps.authentication import IsMemberActor, MemberScopedThrottle, MemberTokenAuthentication
from z_apps.consent import ConsentGate
from z_devices.authentication import DeviceTokenAuthentication, IsDevice, IsOwner

from . import switch, tickets
from .models import LiveEvent, LiveSwitch

HEARTBEAT_S = 25


class LiveTicketThrottle(MemberScopedThrottle):
    """`live_ticket` per subject (core §3.12): `m<id>` for a member's phones, member web and PC together, `o<id>` for
    the owner, `d<id>` for a PC without a member; the client IP only for a caller with none of these."""

    scope = "live_ticket"

    def get_cache_key(self, request: Request, view: Any) -> str | None:  # type: ignore[override]
        try:
            who = actor(request)
        except Exception:  # noqa: BLE001 -- refused callers never reach the throttle; be safe anyway
            who = None
        if who is None:
            ident = self.get_ident(request)
        elif who.member_id is not None:
            ident = f"m{who.member_id}"
        elif who.kind == "owner":
            ident = f"o{who.owner.pk}"
        else:
            ident = f"d{who.device.pk if who.device is not None else 0}"
        return self.cache_format % {"scope": self.scope, "ident": ident}


class _LiveView(APIView):
    """T·D·M (member-api §2.1) without session cookies (core §3.1)."""

    authentication_classes = [TokenAuthentication, DeviceTokenAuthentication, MemberTokenAuthentication]
    # `IsDevice` too: a PC with no member is let in only to hear `no_member` (core §3.2); nothing else is open to it.
    permission_classes = [(IsOwner | IsMemberActor | IsDevice) & ConsentGate]
    throttle_classes = [LiveTicketThrottle]
    throttle_scope = "live_ticket"  # ScopedRateThrottle reads the scope from the view; without it nothing is limited

    def caller(self, request: Request) -> tuple[Any, str | None, str, str]:
        """(owner, subject or None for a PC without a member, kind, sid)."""
        who = actor(request)
        if who.kind == "owner":
            token = request.auth
            sid = "t" + hashlib.sha256(token.key.encode()).hexdigest()[:16]
            return who.owner, f"o{who.owner.pk}", "owner", sid
        if who.kind == "device":
            device = who.device
            if who.member_id is None:
                return who.owner, None, "device", ""
            return who.owner, f"m{who.member_id}", "device", revoke.device_sid(device.pk, device.token_hash)
        return who.owner, f"m{who.member_id}", "member", revoke.member_sid(who.session.pk)

    def off(self, request: Request) -> dict[str, Any] | None:
        """The `enabled: false` answer, or None when live is on for this caller."""
        owner, subject, _kind, _sid = self.caller(request)
        if not switch.server_on():
            return switch.State(False, "server_off").off_json()
        if subject is None:
            return switch.State(False, "no_member").off_json()
        state = switch.state_for(owner)
        return None if state.enabled else state.off_json()


def _public_base(request: Request) -> tuple[str, str]:
    """(ws base, http base) for /live/*: `ZINWE_LIVE_PUBLIC_URL` (local dev), else this request's host."""
    base = getattr(settings, "ZINWE_LIVE_PUBLIC_URL", "") or ""
    if not base:
        base = f"{'https' if request.is_secure() else 'http'}://{request.get_host()}"
    http = base.rstrip("/")
    ws = "wss://" + http[len("https://"):] if http.startswith("https://") else (
        "ws://" + http[len("http://"):] if http.startswith("http://") else http)
    return ws, http


def _app_header(request: Request) -> tuple[str, str, str]:
    """`X-Zinwe-App: <app>/<version> (<platform>; <build>)` -> (app, version, platform); empty without one (core §6).
    The ticket carries them so z_live can refuse a renewed poll ticket of an app below the minimum (4426, BE-07)."""
    from z_apps.versions import parse_header

    header = parse_header(request.headers.get("X-Zinwe-App"))
    if header is None:
        return "", "", ""
    return header.app[:24], header.version[:24], header.platform[:16]


def head_id() -> str:
    """The newest event id now (core §3.3 `head`)."""
    newest = LiveEvent.objects.order_by("-id").values_list("id", flat=True).first()
    return str(newest or 0)


class TicketBodySerializer(serializers.Serializer):
    client = serializers.ChoiceField(choices=["web", "windows", "android", "ios", "extension"], required=False)


class TicketView(_LiveView):
    """`POST /api/live/ticket/` (core §3.3)."""

    def post(self, request: Request) -> Response:
        body = TicketBodySerializer(data=request.data if isinstance(request.data, dict) else {})
        body.is_valid(raise_exception=True)
        off = self.off(request)
        if off is not None:
            return Response(off)
        owner, subject, kind, sid = self.caller(request)
        app, version, platform = _app_header(request)
        member_id = int(subject[1:]) if subject and subject[0] == "m" else None
        ticket = tickets.make(subject, owner.pk, member_id, kind, sid, app or body.validated_data.get("client", ""),
                              version, platform=platform)
        ws, http = _public_base(request)
        return Response({
            "enabled": True,
            "transport": "ws",
            "ticket": ticket,
            "expires_in": tickets.SOCKET_MAX_AGE,
            "ws_url": f"{ws}/live/ws",
            "poll_url": f"{http}/live/poll",
            "head": head_id(),
            "heartbeat_s": HEARTBEAT_S,
            "subject": subject,
        })


class ConfigView(_LiveView):
    """`GET /api/live/config/`: `{enabled, transport}` without a ticket (the clients' 15-minute recheck)."""

    def get(self, request: Request) -> Response:
        off = self.off(request)
        if off is not None:
            return Response(off)
        return Response({"enabled": True, "transport": "ws"})


# --- staff: per-company switch (core §7.1) --------------------------------------------------------------------------


class SwitchSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=LiveSwitch.Mode.values)


def _switch_json(owner: Any) -> dict[str, Any]:
    row = LiveSwitch.objects.filter(owner=owner).first()
    state = switch.state_for(owner)
    return {
        "owner_id": owner.pk,
        "mode": row.mode if row else LiveSwitch.Mode.DEFAULT,
        "changed_at": row.changed_at.isoformat().replace("+00:00", "Z") if row else None,
        "default": "on" if switch.default_on() else "off",
        "server_on": switch.server_on(),
        "enabled": state.enabled,
        "reason": state.reason or None,
    }


class StaffLiveSwitchView(APIView):
    """`GET|PATCH /api/admin/live/companies/<owner_id>/ {"mode": "default"|"on"|"off"}`. Staff only; logged."""

    permission_classes = [IsAdminUser]

    def get(self, request: Request, owner_id: int) -> Response:
        owner = get_object_or_404(get_user_model(), pk=owner_id, is_staff=False)
        return Response(_switch_json(owner))

    def patch(self, request: Request, owner_id: int) -> Response:
        from z_analytics.services import track

        owner = get_object_or_404(get_user_model(), pk=owner_id, is_staff=False)
        data = SwitchSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        switch.set_mode(owner, data.validated_data["mode"], by=request.user)
        track("admin.live_switch", {"owner_id": owner.pk, "mode": data.validated_data["mode"]},
              actor_email=request.user.email, ref=owner)
        return Response(_switch_json(owner), status=status.HTTP_200_OK)

