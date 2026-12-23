"""
Member sign-in and session routes (contract `member-api.md` §3 S1–S9, `core.md` §4.1–§4.5), and the owner's session
routes for one member (`core.md` §4.3, mounted under `/api/devices/members/<id>/sessions/`).

Auth codes (member-api §2.1): S1–S3 `Pub` (no credential, throttled per email + IP), S4 `M0`, S5–S9 `M`. `M` / `M0`
views take only `Member` tokens (`MemberTokenAuthentication`, never Session auth), are throttled per member
(`MemberScopedThrottle`), and pass the consent gate (`ConsentGate`, core §4.5); the routes that must always work are
`consent_exempt`. The app version gate (core §6) is the `z_apps.middleware.AppVersionGate` middleware (BE-07, K8).

IP-keyed throttles here use DRF's `get_ident()`, which honours `NUM_PROXIES` (the hop nginx appended), never the
client-sent first `X-Forwarded-For` hop of `z_main.client.get_client_ip` (core X-14). The addresses recorded
(`OneTimeCode.ip`, `MemberSession.last_ip`) come from the same place (`authentication.client_ip`).

Throttles of the signed-in routes (per member): `member_session` for me / sessions / consent, and `member_sign_out` for
the three ways of signing out, so neither shares the member's task bucket (`device_tasks`): signing out must always
work (X-14), whatever the app did with its other calls.
"""
from __future__ import annotations

from typing import Any

from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle, SimpleRateThrottle
from rest_framework.views import APIView

from z_auth import entitlements, otp
from z_auth.views import FailedLoginThrottle, LoginIpThrottle, throttled_response
from z_devices.authentication import IsOwner
from z_devices.models import Member
from . import consent, push, review, services
from .authentication import IsMemberApp, MemberScopedThrottle, MemberTokenAuthentication, client_ip
from .consent import ConsentGate
from .models import MemberPick, MemberSession

# --- request shapes ------------------------------------------------------------------------------------------------


class ClientInfoSerializer(serializers.Serializer):
    """ClientInfo (core §4.1). `extension` / `chrome` are for the v1.9 extension."""

    app = serializers.ChoiceField(choices=services.APPS, default="zinwe")
    platform = serializers.ChoiceField(choices=services.PLATFORMS, default="web")
    device_name = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    os_version = serializers.CharField(max_length=64, required=False, allow_blank=True, default="")
    app_version = serializers.CharField(max_length=32, required=False, allow_blank=True, default="")
    install_id = serializers.CharField(max_length=64, required=False, allow_blank=True, default="")


class CodeRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()


class VerifySerializer(serializers.Serializer):
    email = serializers.EmailField()
    code = serializers.CharField(max_length=12, trim_whitespace=True)
    client = ClientInfoSerializer(required=False)


class SelectSerializer(serializers.Serializer):
    pick_token = serializers.CharField(max_length=64)
    member_id = serializers.IntegerField()
    client = ClientInfoSerializer(required=False)


class ConsentSerializer(serializers.Serializer):
    version = serializers.CharField(max_length=20, allow_blank=True)


class SignOutAllSerializer(serializers.Serializer):
    keep_current = serializers.BooleanField(required=False, default=False)


def _client(data: dict[str, Any] | None) -> services.ClientInfo:
    data = dict(data or {})
    data.setdefault("app", "zinwe")
    data.setdefault("platform", "web")
    return services.ClientInfo(**{k: str(v or "") for k, v in data.items()})


def _error(exc: services.SignInError) -> Response:
    return Response(exc.payload(), status=exc.status)


# --- throttles -----------------------------------------------------------------------------------------------------


class MemberFailedLoginThrottle(FailedLoginThrottle):
    """Failed member verifies per email + IP (`member_login`), like the owner's failed sign-ins (J5-22)."""

    scope = "member_login"


class _ReviewThrottle(SimpleRateThrottle):
    """Every try with a listed reviewer email (core §4.1.1), on top of `member_login`. Applied by the view only for
    a reviewer email; `get_ident` is DRF's NUM_PROXIES-aware ident."""

    def __init__(self, scope: str, per_email: bool) -> None:
        self.scope, self.per_email = scope, per_email
        super().__init__()

    def get_cache_key(self, request: Request, view: Any) -> str | None:
        ident = self.get_ident(request)
        if self.per_email:
            ident = otp.normalise_email(str(request.data.get("email") or ""))
        return self.cache_format % {"scope": self.scope, "ident": ident}


# --- base classes --------------------------------------------------------------------------------------------------


class PublicMemberView(APIView):
    """`Pub` (member-api §2.1): no credential at all, so a token or cookie never changes what happens."""

    authentication_classes: list = []
    permission_classes = [AllowAny]


class MemberView(APIView):
    """`M` (member-api §2.1): a member session only, per-member throttle, consent gate."""

    authentication_classes = [MemberTokenAuthentication]
    permission_classes = [IsMemberApp, ConsentGate]
    throttle_classes = [MemberScopedThrottle]
    # Its own per-member bucket, never the task bucket (`device_tasks`), so busy task calls can't block these.
    throttle_scope = "member_session"

    @property
    def session(self) -> MemberSession:
        return self.request.auth


# --- S1–S3: sign in ------------------------------------------------------------------------------------------------


class CodeRequestView(PublicMemberView):
    """S1 `POST /api/member/auth/code/ {email}`: always the same 200 (no enumeration); 429 on the code limits."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "member_otp"

    def post(self, request: Request) -> Response:
        data = CodeRequestSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            services.request_code(data.validated_data["email"], ip=client_ip(request))
        except otp.OtpThrottled as exc:
            return throttled_response(exc)
        return Response({"detail": services.CODE_SENT_DETAIL, "retry_after": otp.RESEND_COOLDOWN_SECONDS})


class VerifyView(PublicMemberView):
    """S2 `POST /api/member/auth/verify/ {email, code, client}`: `SignedIn`, or `{choose, pick_token, expires_in}`."""

    throttle_classes = [MemberFailedLoginThrottle, LoginIpThrottle]
    throttle_scope_ip = "member_login_ip"

    def post(self, request: Request) -> Response:
        data = VerifySerializer(data=request.data)
        data.is_valid(raise_exception=True)
        email = otp.normalise_email(data.validated_data["email"])
        if review.is_reviewer(email):
            for throttle in (_ReviewThrottle("review_login", True), _ReviewThrottle("review_login_ip", False)):
                if not throttle.allow_request(request, self):
                    self.throttled(request, throttle.wait())
        client = _client(data.validated_data.get("client"))
        try:
            result = services.verify(email, data.validated_data["code"], client, client_ip(request))
        except services.SignInError as exc:
            if exc.code == "invalid_code":
                MemberFailedLoginThrottle().record_failure(request, self)
            return _error(exc)
        if result.pick is not None:
            return Response({
                "choose": [{"member_id": m.pk, "company": services.company_name(m.owner),
                            "owner_first_name": services.owner_first_name(m.owner)} for m in result.choices or []],
                "pick_token": str(result.pick.pk),
                "expires_in": int(MemberPick.PICK_TTL.total_seconds()),
            })
        return Response(services.signed_in_json(result.session, result.token, request))


class SelectView(PublicMemberView):
    """S3 `POST /api/member/auth/select/ {pick_token, member_id, client}`: `SignedIn`; 400 `pick_expired`."""

    throttle_classes = [LoginIpThrottle]
    throttle_scope_ip = "member_login_ip"

    def post(self, request: Request) -> Response:
        data = SelectSerializer(data=request.data)
        if not data.is_valid():
            if set(data.errors) == {"member_id"}:  # not a member id at all: not one of the pick's either
                return _error(services.pick_expired())
            return Response(data.errors, status=status.HTTP_400_BAD_REQUEST)
        try:
            session, token = services.select(
                data.validated_data["pick_token"], data.validated_data["member_id"],
                _client(data.validated_data.get("client")), client_ip(request),
            )
        except services.SignInError as exc:
            return _error(exc)
        return Response(services.signed_in_json(session, token, request))


# --- S4–S9: the signed-in member -----------------------------------------------------------------------------------


class LogoutView(MemberView):
    """S4 `POST /api/member/auth/logout/` (M0: no version gate; open while consent is pending): 204."""

    consent_exempt = True
    throttle_scope = "member_sign_out"  # signing out must always work (X-14)

    def post(self, request: Request) -> Response:
        services.logout(self.session)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MeView(MemberView):
    """S5 `GET /api/member/me/` (core §4.3, open while consent is pending)."""

    consent_exempt = True

    def get(self, request: Request) -> Response:
        session = self.session
        owner = session.owner
        from .today import ALERT_MODULES

        ent = entitlements.entitlements_for(owner)
        work = ent.has(entitlements.WORK_TIME)
        return Response({
            "member": services.member_json(session.member, request),
            "company": services.company_json(owner),
            "session": services.session_json(session, session),
            "features": sorted(ent.modules),
            # Phone push (BE-04, core §5.1): false until Firebase is configured on this server.
            "push": {"enabled": push.enabled()},
            "consent": consent.consent_json(session),
            # core §4.3 (R4: no member-token files before Drive, "drive" once it is connected, C47 A2; W1 is v2.0).
            "files_send": services.files_send(owner),
            # v2.0 V5 / V6 (APP-06, LN4): the Work tab (W1, the W2 ask) follows work hours. `alerts` says whether
            # critical alerts of their own PC (L40) can reach them at all: any alert module on the plan, with or
            # without work hours, because the W1 `alerts` list and the `/work/alerts` push flow either way (wave 17
            # finding 5). A client shows the alerts section even when `enabled` is false.
            "work_tab": {"enabled": work, "alerts": bool(ent.modules & ALERT_MODULES), "ask": work},
        })


class SessionsView(MemberView):
    """S6 `GET /api/member/sessions/`: the member's signed-in phones and browsers, `current` marked."""

    consent_exempt = True

    def get(self, request: Request) -> Response:
        rows = services.live_sessions(self.session.member_id)
        return Response([services.session_json(s, self.session) for s in rows])


class SessionView(MemberView):
    """S7 `DELETE /api/member/sessions/<uuid>/`: 204; another member's (or company's) session is 404."""

    consent_exempt = True
    throttle_scope = "member_sign_out"  # signing out must always work (X-14)

    def delete(self, request: Request, session_id: Any) -> Response:
        if not services.sign_out_one(self.session.member_id, session_id, MemberSession.RevokeReason.SIGNED_OUT):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class SignOutAllView(MemberView):
    """S8 `POST /api/member/sessions/sign-out-all/ {keep_current}`: `{"signed_out": n}` ("sign out everywhere")."""

    consent_exempt = True
    throttle_scope = "member_sign_out"  # signing out must always work (X-14)

    def post(self, request: Request) -> Response:
        data = SignOutAllSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        keep = self.session if data.validated_data["keep_current"] else None
        n = services.sign_out_all(self.session.member_id, MemberSession.RevokeReason.SIGNED_OUT_ALL, keep=keep)
        return Response({"signed_out": n})


class ConsentView(MemberView):
    """S9 `POST /api/member/consent/ {version}`: `{"consent": ConsentJSON}`; 400 on a version that isn't current."""

    consent_exempt = True

    def post(self, request: Request) -> Response:
        data = ConsentSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            session = consent.accept(self.session, data.validated_data["version"])
        except consent.WrongVersion:
            return Response({"version": [f"Accept the current member notice ({consent.current_version()})."]},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response({"consent": consent.consent_json(session)})


# --- owner: one member's sessions (core §4.3) ----------------------------------------------------------------------


class _OwnerMemberView(APIView):
    permission_classes = [IsOwner]

    def member(self, request: Request, member_id: int) -> Member:
        return get_object_or_404(Member, pk=member_id, owner=request.user)


class OwnerMemberSessionsView(_OwnerMemberView):
    """`GET /api/devices/members/<id>/sessions/`: SessionJSON without `current`; no IP shown."""

    def get(self, request: Request, member_id: int) -> Response:
        member = self.member(request, member_id)
        return Response([services.session_json(s, with_current=False) for s in services.live_sessions(member)])


class OwnerMemberSessionView(_OwnerMemberView):
    """`DELETE /api/devices/members/<id>/sessions/<uuid>/`: 204 (path 3, `owner_signed_out`)."""

    def delete(self, request: Request, member_id: int, session_id: Any) -> Response:
        member = self.member(request, member_id)
        if not services.sign_out_one(member.pk, session_id, MemberSession.RevokeReason.OWNER_SIGNED_OUT):
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class OwnerMemberSignOutAllView(_OwnerMemberView):
    """`POST /api/devices/members/<id>/sessions/sign-out-all/`: `{"signed_out": n}` (path 3)."""

    def post(self, request: Request, member_id: int) -> Response:
        member = self.member(request, member_id)
        n = services.sign_out_all(member.pk, MemberSession.RevokeReason.OWNER_SIGNED_OUT)
        return Response({"signed_out": n})
