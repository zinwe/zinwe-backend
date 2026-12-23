"""
`/api/push/` (contract `core.md` §5.1, member-api X1–X2, auth `T·M`): a member session (the Zinwe app, member web
settings) or the owner's `Token` (the Zinwe Business app, the dashboard's Notifications page). Never a PC token, never
a session cookie.

- `PUT /api/push/device/ {app, install_id, fcm_token, app_version, locale}` -> 200 `{id, settings}`; 400 when `app`
  doesn't match the token kind (`zinwe` <-> Member, `zinwe_business` <-> owner Token); 409 `{code: "busy"}` when two
  registrations of the same phone or token raced twice (the app tries again).
- `DELETE /api/push/device/ {app, install_id}` -> 204 (sign-out). Open while consent is pending and never version
  gated (core §4.5, §6).
- `GET` / `PATCH /api/push/settings/` -> PushSettings.

Throttles: `push_device` (30/hour) on the device routes, `push_settings` on the settings, per member for a member
(`MemberScopedThrottle`) and per owner for an owner.
"""
from __future__ import annotations

import re
from typing import Any

from rest_framework import serializers, status
from rest_framework.authentication import TokenAuthentication
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from z_devices.authentication import IsOwner

from . import push, versions
from .actor import actor
from .authentication import IsMemberApp, MemberScopedThrottle, MemberTokenAuthentication
from .consent import ConsentGate

HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class _PushView(APIView):
    authentication_classes = [TokenAuthentication, MemberTokenAuthentication]
    permission_classes = [IsOwner | IsMemberApp, ConsentGate]

    def get_throttles(self):  # type: ignore[no-untyped-def]
        # Per member for a member (DRF's user-keyed throttles would put every member in one bucket), per owner else.
        return [MemberScopedThrottle()] if actor(self.request).kind == "member" else [ScopedRateThrottle()]


class DeviceSerializer(serializers.Serializer):
    app = serializers.ChoiceField(choices=["zinwe", "zinwe_business"])
    install_id = serializers.CharField(max_length=64)
    # FCM tokens are about 160 characters; 1024 keeps the unique index far below PostgreSQL's ~2.7 KB row limit.
    fcm_token = serializers.CharField(max_length=1024)
    app_version = serializers.CharField(max_length=32, required=False, allow_blank=True, default="")
    locale = serializers.CharField(max_length=16, required=False, allow_blank=True, default="")


class DeviceDeleteSerializer(serializers.Serializer):
    app = serializers.ChoiceField(choices=["zinwe", "zinwe_business"])
    install_id = serializers.CharField(max_length=64)


def _settings_for(who: Any) -> dict[str, Any]:
    prefs = push.member_prefs(who.member_id) if who.kind == "member" else push.owner_prefs(who.owner)
    return push.settings_json(prefs)


class PushDeviceView(_PushView):
    """X1 `PUT` / `DELETE /api/push/device/`."""

    throttle_scope = "push_device"
    consent_exempt = {"DELETE"}  # sign-out must always work (core §4.5)

    def put(self, request: Request) -> Response:
        who = actor(request)
        data = DeviceSerializer(data=request.data if isinstance(request.data, dict) else {})
        data.is_valid(raise_exception=True)
        v = data.validated_data
        header = versions.parse_header(request.headers.get("X-Zinwe-App"))
        try:
            row = push.register(who, v["app"], v["install_id"].strip(), v["fcm_token"].strip(), v["app_version"],
                                v["locale"], platform=(header.platform if header and header.platform else "android"))
        except push.WrongApp as exc:
            return Response({"app": [str(exc)]}, status=status.HTTP_400_BAD_REQUEST)
        except push.Busy:
            # Two registrations of this phone at once; nothing of the request is echoed (the token stays out of logs).
            return Response({"code": "busy", "detail": "Try again."}, status=status.HTTP_409_CONFLICT)
        return Response({"id": row.pk, "settings": _settings_for(who)})

    def delete(self, request: Request) -> Response:
        data = DeviceDeleteSerializer(data=request.data if isinstance(request.data, dict) else {})
        data.is_valid(raise_exception=True)
        push.unregister(actor(request), data.validated_data["app"], data.validated_data["install_id"].strip())
        return Response(status=status.HTTP_204_NO_CONTENT)


class QuietSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=list(push.QUIET_MODES), required=False)
    start = serializers.RegexField(HHMM, required=False, error_messages={"invalid": "Use HH:MM, 24 h."})
    end = serializers.RegexField(HHMM, required=False, error_messages={"invalid": "Use HH:MM, 24 h."})
    # v2.0 V10: the kinds that still ring inside quiet hours; which values are allowed depends on the actor (the view).
    ring = serializers.ListField(child=serializers.CharField(max_length=16), required=False, max_length=4)


class SettingsSerializer(serializers.Serializer):
    kinds = serializers.DictField(child=serializers.BooleanField(), required=False)
    quiet = QuietSerializer(required=False)
    preview = serializers.BooleanField(required=False)

    def validate_kinds(self, value: dict[str, bool]) -> dict[str, bool]:
        unknown = sorted(set(value) - set(push.KINDS))
        if unknown:
            raise serializers.ValidationError(f"Unknown kinds: {', '.join(unknown)}.")
        return value


class PushSettingsView(_PushView):
    """X2 `GET` / `PATCH /api/push/settings/` (core §5.1 PushSettings)."""

    throttle_scope = "push_settings"

    def get(self, request: Request) -> Response:
        return Response(_settings_for(actor(request)))

    def patch(self, request: Request) -> Response:
        who = actor(request)
        data = SettingsSerializer(data=request.data if isinstance(request.data, dict) else {})
        data.is_valid(raise_exception=True)
        changes = dict(data.validated_data)
        ring = (changes.get("quiet") or {}).get("ring")
        if ring is not None:
            allowed = push.MEMBER_RING if who.kind == "member" else push.OWNER_RING
            bad = sorted(set(ring) - set(allowed))
            if bad:
                words = " or ".join(f'"{k}"' for k in allowed)
                return Response({"quiet": {"ring": [f"Use {words}."]}}, status=status.HTTP_400_BAD_REQUEST)
        if who.kind == "member":
            prefs = push.save_member_prefs(who.member, changes)
        else:
            prefs = push.save_owner_prefs(who.owner, changes)
        return Response(push.settings_json(prefs))
