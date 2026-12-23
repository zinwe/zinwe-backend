"""
v1.9 voice routes (specs/v19.md §8.2, §8.5; BE-09, VOICE-02).

- `POST /api/voice/transcribe/` (T·D·M, throttle `voice` 60/hour per person: a member's PC and phone share one
  bucket, `VoiceThrottle`): raw Opus audio (`audio/webm` or `audio/ogg`), `X-Zinwe-Duration-Ms`, `?lang=hi-IN,en-IN`
  -> `{text, lang, seconds_charged, left_s}`. At most 2 MB and 60 s. The view refuses on the declared
  `Content-Length` before it reads the stream, reads it once, never through `request.FILES` / `request.data`; the
  bytes go to the provider and are dropped (S9).
  Under ASGI, Django's handler has already read the whole body into a `SpooledTemporaryFile` before any view runs
  (in memory up to `FILE_UPLOAD_MAX_MEMORY_SIZE`, 2.5 MB; above that, a temp file on disk). So "audio stays in
  memory" for a body over 2.5 MB holds only with nginx's `location = /api/voice/transcribe/ { client_max_body_size
  2m; client_body_buffer_size 2m; }` (specs/v19.md §13) in front: that location must be live before
  `ZINWE_AI_VOICE_ENABLED` is switched on in any flavour (wave 9 finding 11).
- A PC without a member gets 403 `no_member` (§8.2) on every route here; a plan with 0 AI voice minutes and no extra
  minutes is "AI voice off" (403 `ai_voice_off`, usage `enabled: false`), not "minutes used" (wave 9 findings 3/12).
- `POST /api/voice/command/` (T·D·M, throttle `voice`): a draft task / note / message from a command (§8.3,
  `command.py`); writes nothing but the AI minutes rows (S10).
- `GET /api/voice/usage/` (T·D·M): the owner's month (`used_s`, `limit_s`, `extra_s`, `left_s`, `resets_at`,
  `by_person`), a member's / PC's `{left_s, resets_at, enabled}`.
- `GET` / `PATCH /api/voice/settings/` (the owner's Token only): `{"members_enabled": bool}`.
- v2.0 V16: `GET /api/auth/usage/` (the owner's Token only, routed in `config/urls.py`): the plan usage readout.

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
from z_devices.authentication import DeviceTokenAuthentication, IsNotStaff, IsOwner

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


NO_MEMBER = "This PC isn't linked to a member."


def off_reason(who: Actor, b: ledger.Budget | None = None) -> str | None:
    """Why cloud voice can't run for this caller now, or None when it can: `switch` (the master switch
    `ZINWE_AI_VOICE_ENABLED` or no provider), `members` (a member or PC while the owner's "AI voice for members" is
    off), `plan` (the plan has 0 AI voice minutes and staff gave no extra this month: "off on the plan", §8.4, not
    "used"). Minutes left are the ledger's question, not this one."""
    if not getattr(settings, "ZINWE_AI_VOICE_ENABLED", False) or providers.get() is None:
        return "switch"
    if who.kind in ("member", "device"):
        if not ledger.members_enabled(who.owner):
            return "members"
    elif who.kind != "owner":
        raise PermissionDenied("Unknown caller.")
    if (b or ledger.budget(who.owner)).limit_s <= 0:
        return "plan"
    return None


def voice_on(who: Actor, b: ledger.Budget | None = None) -> bool:
    return off_reason(who, b) is None


def _off(who: Actor, reason: str) -> Response:
    body: dict[str, Any] = {"code": "ai_voice_off", "detail": OFF}
    if reason == "plan" and who.kind == "owner":
        body["upgrade_url"] = ledger.UPGRADE_PATH  # the owner can change the plan; members can't
    return _no_store(Response(body, status=status.HTTP_403_FORBIDDEN))


class VoiceThrottle(MemberScopedThrottle):
    """
    The `voice` / `voice_usage` scopes per PERSON (§8.2), not per credential (wave 9 finding 14): a member's PC
    (`Device`) and their phone / member web (`MemberSession`) share `member-<id>`, so a member with a PC and a phone
    gets 60 an hour, not 120; the owner is `owner-<id>`. Anything else (never reached past the permissions) falls back
    to the client IP. A `MemberScopedThrottle` (same `member-<id>` key for a member session), so the auth sweep's
    member-throttle rule holds.
    """

    def get_cache_key(self, request: Request, view: Any) -> str | None:
        try:
            who = actor(request)
        except PermissionDenied:
            who = None
        if who is not None and who.kind == "owner":
            ident = f"owner-{who.owner.pk}"
        elif who is not None and who.member_id is not None:
            ident = f"member-{who.member_id}"
        else:
            ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class _VoiceView(APIView):
    """T·D·M (member-api 2.1): the owner's Token, a PC with a member, a member session with the current notice."""

    authentication_classes = [TokenAuthentication, DeviceTokenAuthentication, MemberTokenAuthentication]
    permission_classes = [IsOwner | IsMemberActor, ConsentGate]
    throttle_classes = [VoiceThrottle]

    def check_permissions(self, request: Request) -> None:
        """§8.2: a PC without a member is 403 `no_member` (wave 9 finding 5), not the shared permission's generic 403.
        Here and not in `IsMemberActor`, so the other T·D·M routes keep their answers."""
        try:
            who = actor(request)
        except PermissionDenied:
            who = None  # anonymous or unknown: the permissions below answer it
        if who is not None and who.kind == "device" and who.member is None:
            raise PermissionDenied({"code": "no_member", "detail": NO_MEMBER})
        super().check_permissions(request)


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
        reason = off_reason(who)
        if reason is not None:
            return _off(who, reason)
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
            # Hold the longest clip, never the client's own header (wave 9 findings 2/9); settle charges the real time.
            held = ledger.reserve(who.owner, ledger.MAX_CLIP_SECONDS, actor_kind=kind, member_id=member_id,
                                  kind=AiUsageEvent.Kind.TRANSCRIBE)
        except ledger.MinutesUsed as used:
            ledger.log_refused(who.owner, actor_kind=kind, member_id=member_id, kind=AiUsageEvent.Kind.TRANSCRIBE)
            return _no_store(Response(ledger.minutes_used_body(who.owner, used.budget, who.kind == "owner"),
                                      status=status.HTTP_403_FORBIDDEN))
        try:
            answer = _transcribe(provider, audio, mime, langs)
        except providers.ProviderError as exc:
            ledger.settle(held, 0, provider=provider.name, status=AiUsageEvent.Status.FAILED, error=exc.code)
            if exc.code == providers.TOO_LONG:
                # The clip was longer than the provider's sync limit although the header said less (wave 9 finding
                # 6): the user's answer is too_long, not "busy". Nothing charged.
                return _error("too_long", TOO_LONG, status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
            logger.warning("voice transcribe failed: provider=%s code=%s", provider.name, exc.code)
            response = _error("ai_busy", BUSY, status.HTTP_503_SERVICE_UNAVAILABLE)
            response._has_been_logged = True  # type: ignore[attr-defined]  # the provider failed, not us
            return response
        charged = ledger.charge_seconds(answer.seconds, duration_ms, len(audio))
        left = ledger.settle(held, charged, provider=provider.name, status=AiUsageEvent.Status.OK)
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
                "left_s": b.left_s, "resets_at": resets, "enabled": voice_on(who, b),
                "members_enabled": ledger.members_enabled(who.owner),
                "by_person": ledger.by_person(who.owner, b.month),
            }))
        if who.kind in ("member", "device"):
            return _no_store(Response({"left_s": b.left_s, "resets_at": resets, "enabled": voice_on(who, b)}))
        raise PermissionDenied("Unknown caller.")


COMMAND_TEXT_MAX = 1000
COMMAND_DURATION_MAX_MS = 600_000  # v2.0 V11: anything longer is a bad value (an AI read counts at most 60 s anyway)


class CommandView(_VoiceView):
    """
    `POST /api/voice/command/` (T·D·M, throttle `voice`, VOICE-03, specs/v19.md §8.3): `{"text", "lang"?, "context"?:
    {"screen"?, "conversation_id"?}, "duration_ms"?}` -> a draft (`z_voice/command.py`). `duration_ms` (v2.0 V11,
    optional, how long the spoken command was) only ever raises what an AI read counts, never lowers it. Writes nothing but the AI minutes rows
    (S10). The text never reaches a log, a table or an error body.
    """

    throttle_scope = "voice"

    @sensitive_variables("text", "data")
    def post(self, request: Request) -> Response:
        from . import command

        who = actor(request)
        actor_kind(who)  # one arm per caller kind (member-api 2.2)
        data = request.data if isinstance(request.data, dict) else None
        if data is None:
            return _no_store(Response({"text": ["Send the command as an object."]}, status=status.HTTP_400_BAD_REQUEST))
        raw = data.get("text")
        text = re.sub(r"\s+", " ", raw).strip() if isinstance(raw, str) else ""
        if not text:
            return _no_store(Response({"text": ["Say or type a command."]}, status=status.HTTP_400_BAD_REQUEST))
        if len(text) > COMMAND_TEXT_MAX:
            return _no_store(Response({"text": [f"A command is up to {COMMAND_TEXT_MAX:,} characters."]},
                                      status=status.HTTP_400_BAD_REQUEST))
        lang = data.get("lang")
        if lang not in (None, "") and (not isinstance(lang, str) or not LANG.match(lang)):
            return _no_store(Response({"lang": ["Send a language code like en-IN or hi-IN."]},
                                      status=status.HTTP_400_BAD_REQUEST))
        context = data.get("context")
        conversation_id = None
        if context is not None:
            if not isinstance(context, dict):
                return _no_store(Response({"context": ["Send the context as an object."]},
                                          status=status.HTTP_400_BAD_REQUEST))
            screen = context.get("screen")
            if screen is not None and (not isinstance(screen, str) or len(screen) > 32):
                return _no_store(Response({"context": ["The screen is a short name like tasks or chat."]},
                                          status=status.HTTP_400_BAD_REQUEST))
            raw_id = context.get("conversation_id")
            if raw_id is not None:
                if not isinstance(raw_id, int) or isinstance(raw_id, bool) or raw_id < 1:
                    return _no_store(Response({"context": ["The conversation_id is a chat's number."]},
                                              status=status.HTTP_400_BAD_REQUEST))
                conversation_id = raw_id
        raw_ms = data.get("duration_ms")
        duration_ms = None
        if raw_ms is not None:
            if not isinstance(raw_ms, int) or isinstance(raw_ms, bool) or not 0 <= raw_ms <= COMMAND_DURATION_MAX_MS:
                return _no_store(Response({"duration_ms": ["Send how long the command was, in milliseconds."]},
                                          status=status.HTTP_400_BAD_REQUEST))
            duration_ms = raw_ms
        return _no_store(Response(command.run(who, text, conversation_id, duration_ms=duration_ms)))


class SettingsSerializer(serializers.Serializer):
    members_enabled = serializers.BooleanField()


class SettingsView(APIView):
    """`GET` / `PATCH /api/voice/settings/`: the owner's Token only (no cookie, no PC, no member, never a staff
    account: it has no company; INT-19 auth sweep, same as the v1.8 owner routes)."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsOwner, IsNotStaff]

    def get(self, request: Request) -> Response:
        return Response({"members_enabled": ledger.members_enabled(request.user)})

    def patch(self, request: Request) -> Response:
        from z_analytics.services import track

        data = SettingsSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        enabled = ledger.set_members_enabled(request.user, data.validated_data["members_enabled"])
        track("voice.members_enabled", {"enabled": enabled}, actor_email=request.user.email)
        return Response({"members_enabled": enabled})


class OwnerUsageView(APIView):
    """`GET /api/auth/usage/` (v2.0 PLAN-02 / PLAN-04, specs/v20.md V16): what the owner's plan holds and this month's
    AI voice use (`z_voice/usage.py`). The owner's `Token` only: never a cookie, a PC, a member session or a staff
    account (`/api/auth/*` never takes a `Member` token, member-api §3). No price, no code."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsOwner, IsNotStaff]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "voice_usage"

    def get(self, request: Request) -> Response:
        from . import usage

        return _no_store(Response(usage.readout(request.user)))
