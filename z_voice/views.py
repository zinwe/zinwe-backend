"""
v1.9 voice routes (specs/v19.md §8.2, §8.5; BE-09, VOICE-02).

- `POST /api/voice/transcribe/` (T·D·M, throttle `voice` 60/hour per person): raw Opus audio (`audio/webm` or
  `audio/ogg`), `X-Zinwe-Duration-Ms`, `?lang=hi-IN,en-IN` -> `{text, lang, seconds_charged, left_s}`. At most 2 MB and
  60 s. `Content-Length` is checked before the body is read; the body is read once from the stream, never through
  `request.FILES` / `request.data`; the bytes go to the provider and are dropped (S9).
- `GET /api/voice/usage/` (T·D·M): the owner's month (`used_s`, `limit_s`, `extra_s`, `left_s`, `resets_at`,
  `by_person`), a member's / PC's `{left_s, resets_at, enabled}`.
- `GET` / `PATCH /api/voice/settings/` (the owner's Token only): `{"members_enabled": bool}`.

Every view branches on `z_apps.actor.actor(request).kind` with one arm per kind (member-api 2.2). The `X-Zinwe-App`
gate (core §6) covers `/api/voice/` through `z_apps.middleware.AppVersionGate` like every `/api/` route.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from django.conf import settings
from django.views.decorators.debug import sensitive_variables
from rest_framework import serializers, status
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from z_apps.actor import Actor, actor
from z_apps.authentication import IsMemberActor, MemberScopedThrottle, MemberTokenAuthentication
from z_apps.consent import ConsentGate
from z_devices.authentication import DeviceScopedThrottle, DeviceTokenAuthentication, IsOwner

from . import ledger, providers
from .models import AiUsageEvent

logger = logging.getLogger("zinwe.voice")

MAX_BYTES = 2 * 1024 * 1024
MAX_DURATION_MS = ledger.MAX_CLIP_SECONDS * 1000
DURATION_HEADER = "HTTP_X_ZINWE_DURATION_MS"
# What each allowed container starts with (EBML for WebM, the Ogg page mark): a body that isn't that is refused.
AUDIO_MAGIC = {"audio/webm": b"\x1a\x45\xdf\xa3", "audio/ogg": b"OggS"}
LANG = re.compile(r"^[a-z]{2,3}-[A-Z]{2}$")
DEFAULT_LANGS = ["hi-IN", "en-IN"]
MAX_LANGS = 3

BAD_AUDIO = "That recording couldn't be read. Try again or type."
TOO_LONG = "Cloud voice to text takes up to 60 seconds and 2 MB. Use voice on this device for longer."
OFF = "AI voice is off for your team. Voice on this device still works."
BUSY = "Voice to text is busy. Try again or type."


def _no_store(response: Response) -> Response:
    response["Cache-Control"] = "no-store"
    return response


def _error(code: str, detail: str, http: int) -> Response:
    return _no_store(Response({"code": code, "detail": detail}, status=http))


def actor_kind(who: Actor) -> str:
    if who.kind == "owner":
        return AiUsageEvent.ActorKind.OWNER
    if who.kind == "device":
        return AiUsageEvent.ActorKind.DEVICE
    if who.kind == "member":
        return AiUsageEvent.ActorKind.MEMBER
    raise PermissionDenied("Unknown caller.")


def voice_on(who: Actor) -> bool:
    """Cloud voice can run for this caller now: the master switch (`ZINWE_AI_VOICE_ENABLED`), a provider, and, for a
    member or PC, the owner's "AI voice for members" switch. Minutes are the ledger's question, not this one."""
    if not getattr(settings, "ZINWE_AI_VOICE_ENABLED", False) or providers.get() is None:
        return False
    if who.kind == "owner":
        return True
    if who.kind in ("member", "device"):
        return ledger.members_enabled(who.owner)
    raise PermissionDenied("Unknown caller.")


class _VoiceView(APIView):
    """T·D·M (member-api 2.1): the owner's Token, a PC with a member, a member session with the current notice."""

    authentication_classes = [TokenAuthentication, DeviceTokenAuthentication, MemberTokenAuthentication]
    permission_classes = [IsOwner | IsMemberActor, ConsentGate]

    def get_throttles(self):  # type: ignore[no-untyped-def]
        kind = actor(self.request).kind
        if kind == "member":
            return [MemberScopedThrottle()]
        if kind == "device":
            return [DeviceScopedThrottle()]
        if kind == "owner":
            return [ScopedRateThrottle()]
        raise PermissionDenied("Unknown caller.")


def _langs(raw: str) -> list[str] | None:
    if not raw.strip():
        return list(DEFAULT_LANGS)
    langs = list(dict.fromkeys(x.strip() for x in raw.split(",") if x.strip()))
    if not langs or len(langs) > MAX_LANGS or not all(LANG.match(x) for x in langs):
        return None
    return langs


def _int(value: Any) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


@sensitive_variables("audio", "answer")
def _transcribe(provider: providers.Transcriber, audio: bytes, mime: str, langs: list[str]) -> providers.Transcript:
    """The provider call, kept apart so a crash's report never shows the audio or the text (S3, S9). Any failure is
    a `ProviderError` with a short code: nothing of the provider's own answer reaches a log."""
    try:
        answer = provider.transcribe(audio, mime, langs)
    except providers.ProviderError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise providers.ProviderError(type(exc).__name__.lower()) from None
    if not isinstance(answer, providers.Transcript):
        raise providers.ProviderError("bad_answer")
    return answer


class TranscribeView(_VoiceView):
    throttle_scope = "voice"

    @sensitive_variables("audio", "answer")
    def post(self, request: Request) -> Response:
        who = actor(request)
        kind = actor_kind(who)
        member_id = who.member_id if who.kind != "owner" else None
        if not voice_on(who):
            return _error("ai_voice_off", OFF, status.HTTP_403_FORBIDDEN)
        mime = (request.META.get("CONTENT_TYPE") or "").split(";")[0].strip().lower()
        if mime not in AUDIO_MAGIC:
            return _error("bad_audio", BAD_AUDIO, status.HTTP_400_BAD_REQUEST)
        length = _int(request.META.get("CONTENT_LENGTH"))
        if length is not None and length > MAX_BYTES:
            return _error("too_long", TOO_LONG, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        if length is None or length <= 0:
            return _error("bad_audio", BAD_AUDIO, status.HTTP_400_BAD_REQUEST)
        duration_ms = _int(request.META.get(DURATION_HEADER))
        if duration_ms is not None and duration_ms > MAX_DURATION_MS:
            return _error("too_long", TOO_LONG, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        if duration_ms is None or duration_ms <= 0:
            return _error("bad_audio", BAD_AUDIO, status.HTTP_400_BAD_REQUEST)
        langs = _langs(request.query_params.get("lang", ""))
        if langs is None:
            return _no_store(Response({"lang": ["Send up to 3 language codes like hi-IN,en-IN."]},
                                      status=status.HTTP_400_BAD_REQUEST))
        # One read of the stream, at most the length the client declared (never request.body / FILES / data).
        audio = request._request.read(length)
        if len(audio) != length or not audio.startswith(AUDIO_MAGIC[mime]):
            return _error("bad_audio", BAD_AUDIO, status.HTTP_400_BAD_REQUEST)
        provider = providers.get()
        if provider is None:  # switched off between the check above and here
            return _error("ai_voice_off", OFF, status.HTTP_403_FORBIDDEN)
        try:
            held = ledger.reserve(who.owner, ledger.charge_seconds(None, duration_ms))
        except ledger.MinutesUsed as used:
            ledger.log_refused(who.owner, actor_kind=kind, member_id=member_id, kind=AiUsageEvent.Kind.TRANSCRIBE)
            return _no_store(Response(ledger.minutes_used_body(who.owner, used.budget, who.kind == "owner"),
                                      status=status.HTTP_403_FORBIDDEN))
        try:
            answer = _transcribe(provider, audio, mime, langs)
        except providers.ProviderError as exc:
            ledger.settle(held, 0, actor_kind=kind, member_id=member_id, kind=AiUsageEvent.Kind.TRANSCRIBE,
                          provider=provider.name, status=AiUsageEvent.Status.FAILED, error=exc.code)
            logger.warning("voice transcribe failed: provider=%s code=%s", provider.name, exc.code)
            response = _error("ai_busy", BUSY, status.HTTP_503_SERVICE_UNAVAILABLE)
            response._has_been_logged = True  # type: ignore[attr-defined]  # the provider failed, not us
            return response
        charged = ledger.charge_seconds(answer.seconds, duration_ms)
        left = ledger.settle(held, charged, actor_kind=kind, member_id=member_id, kind=AiUsageEvent.Kind.TRANSCRIBE,
                             provider=provider.name, status=AiUsageEvent.Status.OK)
        return _no_store(Response({"text": answer.text, "lang": answer.lang or langs[0], "seconds_charged": charged,
                                   "left_s": left}))


class UsageView(_VoiceView):
    throttle_scope = "voice_usage"

    def get(self, request: Request) -> Response:
        who = actor(request)
        b = ledger.budget(who.owner)
        resets = ledger.resets_at(who.owner, b.month).isoformat()
        if who.kind == "owner":
            return _no_store(Response({
                "month": f"{b.month:%Y-%m}", "used_s": b.used_s, "limit_s": b.limit_s, "extra_s": b.extra_s,
                "left_s": b.left_s, "resets_at": resets, "enabled": voice_on(who),
                "members_enabled": ledger.members_enabled(who.owner),
                "by_person": ledger.by_person(who.owner, b.month),
            }))
        if who.kind in ("member", "device"):
            return _no_store(Response({"left_s": b.left_s, "resets_at": resets, "enabled": voice_on(who)}))
        raise PermissionDenied("Unknown caller.")


class SettingsSerializer(serializers.Serializer):
    members_enabled = serializers.BooleanField()


class SettingsView(APIView):
    """`GET` / `PATCH /api/voice/settings/`: the owner's Token only (no cookie, no PC, no member)."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsOwner]

    def get(self, request: Request) -> Response:
        return Response({"members_enabled": ledger.members_enabled(request.user)})

    def patch(self, request: Request) -> Response:
        from z_analytics.services import track

        data = SettingsSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        enabled = ledger.set_members_enabled(request.user, data.validated_data["members_enabled"])
        track("voice.members_enabled", {"enabled": enabled}, actor_email=request.user.email)
        return Response({"members_enabled": enabled})
