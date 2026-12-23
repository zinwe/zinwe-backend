from __future__ import annotations

import json
from datetime import timezone as dt_timezone
from typing import Any

from django.utils import timezone
from rest_framework import serializers

from . import blocklists, web_push
from .events import EVENT_TYPE_PATTERN, build_title, event_kind
from .member_todos import MAX_STEPS as MAX_TODO_STEPS
from .models import (
    Device, DeviceEvent, Member, MemberTodo, Message, NotificationPrefs, Policy, ReportSchedule, Task, WorkLog,
)


class EnrollSerializer(serializers.Serializer):
    """The per-member enrol payload the agent posts: email + member id, no org key."""

    email = serializers.EmailField(max_length=254)
    member_id = serializers.CharField(max_length=16)
    machine_id = serializers.CharField(max_length=64)
    hostname = serializers.CharField(max_length=255)
    platform = serializers.ChoiceField(choices=Device.Platform.choices, default=Device.Platform.WINDOWS)
    os_version = serializers.CharField(max_length=128, required=False, allow_blank=True, default="")
    agent_version = serializers.CharField(max_length=32, required=False, allow_blank=True, default="")

    def validate_member_id(self, value: str) -> str:
        return value.strip().upper()

    def validate_email(self, value: str) -> str:
        return value.strip().lower()

    def validate_machine_id(self, value: str) -> str:
        return value.strip().lower()


class MemberCreateSerializer(serializers.Serializer):
    """POST /api/devices/members/ -- the owner registers one employee."""

    name = serializers.CharField(max_length=150)
    email = serializers.EmailField(max_length=254)
    role = serializers.ChoiceField(choices=Member.Role.choices, required=False, allow_blank=True, default="")


class MemberUpdateSerializer(serializers.Serializer):
    """
    PATCH /api/devices/members/<id>/ -- the owner sets what a member does (FR-19) and/or switches the member apps
    on or off for them (v1.7 BE-03, core §4.3). At least one of the two.
    """

    role = serializers.ChoiceField(choices=Member.Role.choices, allow_blank=True, required=False)
    app_access = serializers.BooleanField(required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs:
            raise serializers.ValidationError({"role": ["This field is required."]})
        return attrs


class MemberSerializer(serializers.Serializer):
    """
    Owner view of a member: identity, the enrol id, and its current PC (if any)
    with online status. `device` is null until that member's agent has enrolled.
    """

    id = serializers.IntegerField(read_only=True)
    name = serializers.CharField(read_only=True)
    email = serializers.EmailField(read_only=True)
    member_id = serializers.CharField(source="member_code", read_only=True)
    role = serializers.CharField(read_only=True)
    is_active = serializers.BooleanField(read_only=True)
    created_at = serializers.DateTimeField(read_only=True)
    online = serializers.SerializerMethodField()
    device = serializers.SerializerMethodField()
    # Where this member downloads the agent — same link the invite email carries,
    # so the owner's "copy details / share" button can hand over everything at once.
    download_url = serializers.SerializerMethodField()
    # Unread replies from this member (the chat badges), and the newest line of the chat for its tile on the Chat
    # page: {text (one short line), sender, at}, or null with no messages or no Chat on the plan (services.chat_tiles).
    unread = serializers.SerializerMethodField()
    last_message = serializers.SerializerMethodField()
    # FR-44: null, {kind: avatar, key}, or {kind: photo, url, updated_at} (z_devices.pictures.picture_payload).
    picture = serializers.SerializerMethodField()
    # v1.7 BE-03 (core §4.3): the owner's app access switch (no row = on) and the member's signed-in phones/browsers.
    app_access = serializers.SerializerMethodField()
    app_sessions = serializers.SerializerMethodField()
    # core C48(c) (DECISIONS L73(2)): the same live sessions split {phone, browser}, so the app-access note can say
    # "1 phone and 1 browser".
    sessions_by_kind = serializers.SerializerMethodField()

    def _app(self, obj: Member) -> dict[str, Any]:
        """The list view passes every member's `app_summary`; one-member responses work theirs out here."""
        from z_apps.services import app_summary

        summary = self.context.get("app_summary")
        return summary[obj.pk] if summary is not None and obj.pk in summary else app_summary([obj.pk])[obj.pk]

    def get_app_access(self, obj: Member) -> bool:
        return self._app(obj)["app_access"]

    def get_app_sessions(self, obj: Member) -> int:
        return self._app(obj)["app_sessions"]

    def get_sessions_by_kind(self, obj: Member) -> dict[str, int]:
        return self._app(obj)["sessions_by_kind"]

    def get_picture(self, obj: Member) -> dict[str, Any] | None:
        from .pictures import picture_payload

        return picture_payload(obj, self.context.get("request"))

    def get_download_url(self, obj: Member) -> str:
        from django.conf import settings

        return settings.ZINWE_AGENT_DOWNLOAD_URL

    def _tile(self, obj: Member) -> dict[str, Any]:
        """The list view passes every member's tile in `chat_tiles`; one-member responses work theirs out here."""
        from . import services

        tiles = self.context.get("chat_tiles")
        return tiles[obj.pk] if tiles is not None else services.chat_tiles(obj.owner, [obj])[obj.pk]

    def get_unread(self, obj: Member) -> int:
        return self._tile(obj)["unread"]

    def get_last_message(self, obj: Member) -> dict[str, Any] | None:
        return self._tile(obj)["last_message"]

    def _current_device(self, obj: Member):  # type: ignore[no-untyped-def]
        from . import services

        return services.current_device_for(obj)

    def get_online(self, obj: Member) -> bool:
        device = self._current_device(obj)
        return bool(device and device.is_online)

    def get_device(self, obj: Member) -> dict[str, Any] | None:
        device = self._current_device(obj)
        if device is None:
            return None
        return {
            "id": device.id,
            "hostname": device.hostname,
            "last_seen_at": device.last_seen_at,
            "is_online": device.is_online,
            "agent_version": device.agent_version,
            "work_state": device.work_state,
            # Today's totals including the stretch still running (FR-03).
            "worked_seconds": device.live_work_seconds()[0],
            "break_seconds": device.live_work_seconds()[1],
            "consent_version": device.consent_version,
            "consent_at": device.consent_at,
            "consent_state": device.consent_state,
            "consent_declined_at": device.consent_declined_at,
            "usb_locked_at": device.usb_locked_at,
            "usb_restore_requested_at": device.usb_restore_requested_at,
        }


class MemberRotateSerializer(serializers.Serializer):
    """POST /api/devices/members/<id>/rotate/ -- {email: true} re-sends the invite with the new ID."""

    email = serializers.BooleanField(required=False, default=True)


def _file_id_field() -> serializers.UUIDField:
    """v1.5: the chat file (the sender's own upload, z_chat.files) this line carries."""
    from z_chat.files import NOT_FOUND

    return serializers.UUIDField(required=False, allow_null=True, default=None, error_messages={"invalid": NOT_FOUND})


def _file_ref_field() -> serializers.UUIDField:
    """v1.8 (spec v18 §3.8): a ready Drive file the sender may already open; the line gets a copy row of it."""
    from z_chat.files import NOT_FOUND

    return serializers.UUIDField(required=False, allow_null=True, default=None, error_messages={"invalid": NOT_FOUND})


def _no_file_and_ref(attrs: dict) -> None:
    from z_chat.files import BOTH_FILE_AND_REF

    if attrs.get("file_id") and attrs.get("file_ref"):
        raise serializers.ValidationError({"file_ref": [BOTH_FILE_AND_REF]})


def _client_ref_field() -> serializers.RegexField:
    """v1.7 (core §3.7): the id the sender made for its optimistic bubble; echoed on the POST answer. v2.0 (core C49):
    stored, so a repeat within 10 minutes answers the line already made."""
    return serializers.RegexField(r"^[A-Za-z0-9_.:-]{1,64}$", required=False, allow_null=True, default=None)


class _FileOptional:
    """v1.5: with a `file_id`, these text fields may be blank or left out. Without one they stay exactly as before."""

    optional_with_file: tuple[str, ...] = ()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[call-arg]
        data = kwargs.get("data")
        if hasattr(data, "get") and (data.get("file_id") or data.get("file_ref")):  # v1.8: file_ref too
            for name in self.optional_with_file:
                f = self.fields[name]  # type: ignore[attr-defined]
                f.required = False
                f.allow_blank = True
                f.default = ""


class MessageCreateSerializer(_FileOptional, serializers.Serializer):
    """POST /api/devices/members/<id>/message/ -- the owner sends one note (v1.5: or a file, `file_id`; then `title`
    may be left out and defaults to the file's name)."""

    optional_with_file = ("title",)

    title = serializers.CharField(max_length=120, trim_whitespace=True)
    body = serializers.CharField(
        max_length=2000, required=False, allow_blank=True, default="", trim_whitespace=False
    )
    severity = serializers.ChoiceField(
        choices=Message.Severity.choices, default=Message.Severity.INFO
    )
    # Where it goes: the widget, widget + email, or email only. Older clients send `also_email`
    # instead (true = chat_email); `channel` wins when both are given.
    channel = serializers.ChoiceField(choices=Message.Channel.choices, required=False)
    also_email = serializers.BooleanField(required=False, default=False)
    # Sent from an alert: that alert is marked handled (J5-04).
    event_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    # v1.3.5 (F-17): said about one of this member's tasks, or one of their own to-dos (at most one of the two).
    about_task = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    about_todo = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    file_id = _file_id_field()
    file_ref = _file_ref_field()  # v1.8 (spec v18 §3.8)
    client_ref = _client_ref_field()
    # v2.0 WA-01 (specs/v20.md V8): the owner's line came from WhatsApp (a label only).
    via = serializers.ChoiceField(choices=["", "whatsapp"], required=False, default="",
                                  error_messages={"invalid_choice": 'Use "whatsapp" or leave it out.'})

    def validate(self, attrs: dict) -> dict:
        _no_file_and_ref(attrs)
        if not attrs.get("channel"):
            attrs["channel"] = Message.Channel.CHAT_EMAIL if attrs["also_email"] else Message.Channel.CHAT
        if attrs.get("about_task") and attrs.get("about_todo"):
            raise serializers.ValidationError("A line is about one task or one to-do, not both.")
        return attrs


class EventEmailSerializer(serializers.Serializer):
    """POST /api/devices/events/<id>/email/ -- the dashboard's wording for the alert email."""

    label = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    suggested = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")


class MessageSerializer(serializers.ModelSerializer):
    """
    The wire shape the agent reads (and the owner's POST echoes).

    `body` is null, never "", when the owner omitted it -- the agent/widget keys
    off null to hide the second line.
    """

    class _List(serializers.ListSerializer):
        """A thread: the task cards' chat summaries load in two queries for the whole page (v1.4)."""

        def to_representation(self, data: Any) -> list[Any]:
            from .work_tasks import chat_summaries

            rows = list(data.all() if hasattr(data, "all") else data)
            tasks = [t for t in (_task_of(m) for m in rows if m.kind == Message.Kind.TASK) if t is not None]
            from z_apps.actor import viewer_member_id

            chat_summaries(tasks, viewer_member_id(self.context.get("request")))
            return super().to_representation(rows)

    body = serializers.SerializerMethodField()
    # FR-20: "task" lines carry the task (its live card in the thread); null on chat lines. Older Zinwe windows
    # ignore both fields and show the line's title + body as an ordinary message.
    task = serializers.SerializerMethodField()
    # v1.3.5 (F-17): the task / own to-do this line is about (its thread); null on ordinary lines.
    about_task = serializers.PrimaryKeyRelatedField(read_only=True)
    about_todo = serializers.PrimaryKeyRelatedField(read_only=True)
    # v1.5: the chat file this line carries (z_chat FileJSON), or null. `body` keeps the fallback text for old clients.
    file = serializers.SerializerMethodField()

    class Meta:
        model = Message
        fields = [
            "id", "sender", "channel", "kind", "title", "body", "severity", "created_at", "read_by_owner",
            "read_by_member", "delivered_at", "read_by_member_at", "task", "about_task", "about_todo", "file",
            # v1.7 (DECISIONS L10): when the shown line last changed (card title / note sync, file state); null =
            # never since it was sent. No "edited" label: it serves "which copy wins" against live events only.
            "edited_at",
            # v2.0 WA-01 (core §3.7 G4): "" or "whatsapp", a label only (old agents ignore unknown keys).
            "via",
        ]

    def get_file(self, obj: Message) -> dict[str, Any] | None:
        from z_chat.files import file_json, file_of

        f = file_of(obj)
        if f is None:
            return None
        from z_apps.actor import actor

        request = self.context.get("request")
        who = actor(request) if request is not None else None
        # The viewer from the actor rule (member-api E3): a PC gets the device routes, a member session the member ones.
        route = who.kind if who is not None else "owner"
        return file_json(f, request, route=route, viewer_member_id=who.member_id if who is not None else None)

    def get_body(self, obj: Message) -> str | None:
        return obj.body or None

    def get_task(self, obj: Message) -> dict[str, Any] | None:
        if obj.kind != Message.Kind.TASK:
            return None
        task = _task_of(obj)
        if task is None:
            return None
        talk = getattr(obj, "task_talk", None)
        if talk is not None:
            task.talk_count = talk  # from the thread query (services._with_tasks), not a query per card
        return TaskSerializer(task, context=self.context).data


MessageSerializer.Meta.list_serializer_class = MessageSerializer._List  # type: ignore[attr-defined]


class EventHandledSerializer(serializers.Serializer):
    """POST /api/devices/events/<id>/handled/ -- {handled: true|false}."""

    handled = serializers.BooleanField(required=False, default=True)


class MemberReplySerializer(_FileOptional, serializers.Serializer):
    """POST /api/devices/messages/ (Device auth) -- the member replies in the thread (v1.5: or sends a file,
    `file_id`; then `body` is its caption and may be blank)."""

    optional_with_file = ("body",)

    body = serializers.CharField(max_length=2000, trim_whitespace=True)
    file_id = _file_id_field()
    file_ref = _file_ref_field()  # v1.8 (spec v18 §3.8)
    client_ref = _client_ref_field()
    # v1.3.5 (F-17): a reply in a task's thread (their own task or own to-do); at most one of the two.
    about_task = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    about_todo = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)

    def validate(self, attrs: dict) -> dict:
        _no_file_and_ref(attrs)
        if attrs.get("about_task") and attrs.get("about_todo"):
            raise serializers.ValidationError("A line is about one task or one to-do, not both.")
        return attrs


class PushKeysSerializer(serializers.Serializer):
    """The browser's own encryption keys, base64url (PushSubscription.toJSON()): 65 bytes and 16 bytes."""

    p256dh = serializers.RegexField(r"^[A-Za-z0-9_-]{80,120}={0,2}$")
    auth = serializers.RegexField(r"^[A-Za-z0-9_-]{16,60}={0,2}$")


class PushEndpointSerializer(serializers.Serializer):
    """POST notifications/push/unsubscribe/ -- {endpoint}."""

    endpoint = serializers.URLField(max_length=1024)


class PushSubscriptionSerializer(PushEndpointSerializer):
    """POST notifications/push/subscribe/ -- {endpoint, keys: {p256dh, auth}}, as the browser gave them."""

    keys = PushKeysSerializer()

    def validate_endpoint(self, value: str) -> str:
        if not web_push.is_push_service(value):
            raise serializers.ValidationError("This isn't a browser push address.")
        return value


class NotificationPrefsSerializer(serializers.ModelSerializer):
    """GET/PATCH /api/devices/notifications/settings/ -- what the owner is notified about in the browser (FR-15)."""

    class Meta:
        model = NotificationPrefs
        fields = ["chat", "alerts", "approvals", "tasks"]


class MemberFeedbackSerializer(serializers.Serializer):
    """POST /api/devices/feedback/ (Device auth) -- the member's feedback on Zinwe, from the Zinwe window (FR-14)."""

    rating = serializers.IntegerField(min_value=1, max_value=10)
    message = serializers.CharField(required=False, allow_blank=True, max_length=2000, trim_whitespace=True)


class MemberIssueSerializer(serializers.Serializer):
    """
    POST /api/devices/issues/ (Device auth) -- Report an issue from the Zinwe window (F-13): {description, page?,
    context?, screenshot_b64?, kind?}. The screenshot is a PNG or JPG, base64, up to 5 MB once decoded. v1.6
    (HOME-01): kind = problem (default) | question | idea.
    """

    kind = serializers.ChoiceField(choices=["problem", "question", "idea"], required=False, default="problem")

    description = serializers.CharField(
        max_length=2000, trim_whitespace=True,
        error_messages={
            "required": "Tell us what went wrong.",
            "blank": "Tell us what went wrong.",
            "max_length": "Keep it under 2,000 characters.",
        },
    )
    page = serializers.CharField(required=False, allow_blank=True, max_length=120, default="")
    context = serializers.JSONField(required=False, default=dict)
    screenshot_b64 = serializers.CharField(required=False, allow_blank=True, allow_null=True, default="")

    def validate_context(self, value: Any) -> dict[str, str]:
        from z_auth.portal_serializers import clean_context

        return clean_context(value)

    def to_internal_value(self, data: Any) -> Any:
        try:
            return super().to_internal_value(data)
        except serializers.ValidationError as exc:
            # A question or a feature request with no words: say what we need, not "what went wrong".
            kind = data.get("kind") if hasattr(data, "get") else None
            detail = exc.detail if isinstance(exc.detail, dict) else None
            if kind in ("question", "idea") and detail and "description" in detail:
                msgs = [str(m) for m in detail["description"]]
                if "Tell us what went wrong." in msgs:
                    detail["description"] = ["Tell us what you need."]
                    raise serializers.ValidationError(detail) from exc
            raise

    def validate_screenshot_b64(self, value: str | None) -> tuple[bytes, str] | None:
        """The decoded image and its extension, or None."""
        import base64
        import binascii

        from django.conf import settings

        from z_auth.portal_serializers import BAD_SCREENSHOT_TYPE, SCREENSHOT_TYPES

        if not value:
            return None
        limit = settings.ZINWE_ISSUE_SCREENSHOT_MAX_BYTES
        if "," in value[:100] and value.startswith("data:"):
            value = value.split(",", 1)[1]  # a data: URL
        if len(value) > (limit // 3 + 1) * 4 + 8:
            raise serializers.ValidationError(f"The image is too large. The limit is {limit // (1024 * 1024)} MB.")
        try:
            raw = base64.b64decode(value, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise serializers.ValidationError(BAD_SCREENSHOT_TYPE) from exc
        if len(raw) > limit:
            raise serializers.ValidationError(f"The image is too large. The limit is {limit // (1024 * 1024)} MB.")
        for ext in (".png", ".jpg"):
            if any(raw.startswith(sig) for sig in SCREENSHOT_TYPES[ext]):
                return raw, ext
        raise serializers.ValidationError("Attach a PNG or JPG image.")


MAX_WORK_EVENTS = 200


class WorkEventSerializer(serializers.Serializer):
    """One change the member made in their widget (log in, break, back, log out), as it happened."""

    at = serializers.DateTimeField()
    state = serializers.ChoiceField(
        choices=[Device.WorkState.WORKING, Device.WorkState.ON_BREAK, Device.WorkState.ENDED]
    )
    # The break reason/note for a break, the log-out reason/note for a log out; empty otherwise.
    reason = serializers.CharField(max_length=120, required=False, allow_blank=True, allow_null=True, default="")
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True, allow_null=True, default="")
    # v2.0 W2 (member-api §4.2): this change carried out the phone ask the heartbeat handed over (agent >= 2.0).
    work_ask_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)


class ConsentSerializer(serializers.Serializer):
    """`consent: {"state": "given"|"declined", "version": "<notice version>"}` on the heartbeat."""

    state = serializers.ChoiceField(choices=[("given", "Given"), ("declined", "Declined")])
    version = serializers.CharField(max_length=20, required=False, allow_blank=True, allow_null=True, default="")


class HeartbeatSerializer(serializers.Serializer):
    hostname = serializers.CharField(max_length=255, required=False, allow_blank=True)
    os_version = serializers.CharField(max_length=128, required=False, allow_blank=True)
    agent_version = serializers.CharField(max_length=32, required=False, allow_blank=True)
    # Work status (M6). All optional with safe defaults so an older agent that
    # omits them still heartbeats fine.
    work_state = serializers.ChoiceField(
        choices=Device.WorkState.choices,
        required=False,
        default=Device.WorkState.NOT_STARTED,
    )
    worked_seconds = serializers.IntegerField(min_value=0, required=False, default=0)
    break_seconds = serializers.IntegerField(min_value=0, required=False, default=0)
    # When the widget's current state began, and the reason picked for a break.
    # Optional (older agents): we fall back to "now" and no reason.
    work_changed_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
    # The member's consent on the widget (which policy version, and when). Optional: older agents omit it.
    consent_version = serializers.CharField(max_length=20, required=False, allow_blank=True, allow_null=True, default="")
    consent_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
    # Newer agents: the member's answer, which may be "declined" (then nothing is collected from this PC).
    consent = ConsentSerializer(required=False, allow_null=True, default=None)
    break_reason = serializers.CharField(
        max_length=120, required=False, allow_blank=True, allow_null=True, default=""
    )
    break_note = serializers.CharField(
        max_length=1000, required=False, allow_blank=True, allow_null=True, default=""
    )
    # Why the member logged out (picked in the widget) and their note. Optional (older agents).
    end_reason = serializers.CharField(
        max_length=120, required=False, allow_blank=True, allow_null=True, default=""
    )
    end_note = serializers.CharField(
        max_length=1000, required=False, allow_blank=True, allow_null=True, default=""
    )
    # Every log in / break / back / log out the widget recorded since the last heartbeat, with its exact
    # time (newer agents). When present it replaces the "state changed between heartbeats" guess, so short
    # changes and ones made while offline are not lost. Absent/null = older agent.
    work_events = WorkEventSerializer(many=True, required=False, allow_null=True)

    def validate_work_events(self, value: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        if value is not None and len(value) > MAX_WORK_EVENTS:
            raise serializers.ValidationError(f"Send at most {MAX_WORK_EVENTS} work events per heartbeat.")
        return value


class WorkLogQuerySerializer(serializers.Serializer):
    """GET /api/devices/work-log/?date=YYYY-MM-DD&member=<pk>."""

    date = serializers.DateField(required=False)
    member = serializers.IntegerField(min_value=1, required=False)


class BreakDecisionSerializer(serializers.Serializer):
    """POST /api/devices/work-log/<id>/decision/ -- approve or deny one break."""

    decision = serializers.ChoiceField(choices=[("approved", "Approve"), ("denied", "Deny")])
    # v1.7 BE-04 (core §5.5): a tap on a phone notification sends true, so a late tap never overwrites an answer
    # given elsewhere (409 `already_decided`). Default false = today's "deciding again overwrites".
    only_if_pending = serializers.BooleanField(required=False, default=False)
    # FIX-012: the limit is the model's (WorkLog.decision_note, 280); the dashboard dialog must match it.
    NOTE_MAX = WorkLog._meta.get_field("decision_note").max_length
    note = serializers.CharField(required=False, allow_blank=True, default="")

    def validate_note(self, value: str) -> str:
        if len(value) > self.NOTE_MAX:
            raise serializers.ValidationError(
                f"Keep the note to {self.NOTE_MAX} characters or fewer (this one has {len(value)})."
            )
        return value


class WorkLogSerializer(serializers.ModelSerializer):
    hostname = serializers.CharField(source="device.hostname", read_only=True)
    member_name = serializers.SerializerMethodField()

    class Meta:
        model = WorkLog
        fields = [
            "id", "device_id", "hostname", "member_id", "member_name", "state", "previous_state", "at",
            "reason", "note", "approval", "decided_at", "decision_note", "moved_from", "left_off_at",
        ]

    def get_member_name(self, obj: WorkLog) -> str | None:
        return obj.member.name if obj.member_id else None


class DeviceSerializer(serializers.ModelSerializer):
    is_online = serializers.BooleanField(read_only=True)
    # The member's pk (Member.id), so the dashboard can pair each PC with its person.
    member_id = serializers.IntegerField(read_only=True, allow_null=True)
    member_name = serializers.SerializerMethodField()
    consent_state = serializers.CharField(read_only=True)
    # Today's totals including the stretch still running (FR-03).
    worked_seconds = serializers.SerializerMethodField()
    break_seconds = serializers.SerializerMethodField()

    class Meta:
        model = Device
        fields = [
            "id", "hostname", "platform", "os_version", "agent_version",
            "enrolled_at", "last_seen_at", "is_online", "is_revoked", "member_id", "member_name",
            "work_state", "worked_seconds", "break_seconds", "work_updated_at",
            # USB read-only lockdown + the owner's "Restore USB" (J5-02); the member's consent answer (J6-03).
            "usb_locked_at", "usb_restore_requested_at", "consent_state", "consent_declined_at",
        ]

    def get_member_name(self, obj: Device) -> str | None:
        return obj.member.name if obj.member_id else None

    def get_worked_seconds(self, obj: Device) -> int:
        return obj.live_work_seconds()[0]

    def get_break_seconds(self, obj: Device) -> int:
        return obj.live_work_seconds()[1]


# --- Policy -----------------------------------------------------------------


class _StrictCharField(serializers.CharField):
    """Like CharField but refuses non-strings (plain CharField would stringify 42 -> "42")."""

    def to_internal_value(self, data: Any) -> str:
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)

    default_error_messages = {"invalid": "Must be a string."}


class _StringListField(serializers.ListField):
    """A list where every item must be a (trimmed, non-empty) string."""

    child = _StrictCharField(max_length=255, allow_blank=False, trim_whitespace=True)


class UsbRuleSerializer(serializers.Serializer):
    mode = serializers.ChoiceField(choices=Policy.UsbMode.choices)


# Every name of every list, unticked one by one, still fits (see blocklist_build's caps).
MAX_ALLOW_DOMAINS = 20000


class WebRuleSerializer(serializers.Serializer):
    """`{"enabled", "mode", "categories": [...], "custom_domains": [...], "allow_domains": [...]}`."""

    enabled = serializers.BooleanField()
    mode = serializers.ChoiceField(choices=Policy.WebMode.choices)
    categories = _StringListField()
    custom_domains = _StringListField()
    # Optional: an older dashboard leaves it out and the saved list stays. Names, or ids of hidden names.
    allow_domains = _StringListField(required=False, max_length=MAX_ALLOW_DOMAINS)

    def validate_categories(self, value: list[str]) -> list[str]:
        unknown = sorted(set(value) - set(blocklists.LIST_KEYS))
        if unknown:
            raise serializers.ValidationError(f"Unknown list: {', '.join(unknown)}.")
        return value

    def validate_allow_domains(self, value: list[str]) -> list[str]:
        bad = next((entry for entry in value if not blocklists.is_allow_entry(entry)), None)
        if bad is not None:
            raise serializers.ValidationError(f"{bad[:80]} doesn't look like a site name. Try something like example.com.")
        return value


class BlockListSitesQuerySerializer(serializers.Serializer):
    """Query params for GET /api/devices/lists/<key>/sites/."""

    q = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    page = serializers.IntegerField(min_value=1, default=1)
    page_size = serializers.IntegerField(
        min_value=1, max_value=blocklists.MAX_PAGE_SIZE, default=blocklists.DEFAULT_PAGE_SIZE
    )


class DataTransferRuleSerializer(serializers.Serializer):
    """Sizes/counts always; filenames only when `include_details` is on."""

    enabled = serializers.BooleanField()
    usb_warn_bytes = serializers.IntegerField(min_value=0)
    lan_warn_bytes = serializers.IntegerField(min_value=0)
    email_warn_bytes = serializers.IntegerField(min_value=0)
    # Optional: an older dashboard leaves it out and the saved limit stays.
    web_upload_warn_bytes = serializers.IntegerField(min_value=0, required=False)
    include_details = serializers.BooleanField()
    # Optional for back-compat: an older dashboard omits it → lockdown stays off.
    usb_lockdown = serializers.BooleanField(required=False, default=False)


class RemoteSoftwareRuleSerializer(serializers.Serializer):
    """Always detects; `blocking_enabled` opts into terminating the listed tools."""

    enabled = serializers.BooleanField()
    blocking_enabled = serializers.BooleanField()
    blocked_tools = _StringListField()
    extra_tool_executables = _StringListField()


class PolicyUpdateSerializer(serializers.Serializer):
    """
    PUT /api/devices/policy/ -- change one or more feature rules at once.

    Every feature block is optional so the dashboard can save a single feature
    (e.g. `{"usb": {"mode": "block"}}`) without resending the others. At least
    one known block must be present. New features add their block here and a
    matching branch in `services.update_policy`.
    """

    usb = UsbRuleSerializer(required=False)
    web = WebRuleSerializer(required=False)
    data_transfer = DataTransferRuleSerializer(required=False)
    remote_software = RemoteSoftwareRuleSerializer(required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs:
            raise serializers.ValidationError("Include at least one rule to change.")
        return attrs


class DevicePolicySerializer(serializers.ModelSerializer):
    """
    What the agent enforces: all four feature blocks in their wire shape plus
    `version`. The agent tolerates an omitted block, but we always send them so
    the dashboard round-trips real state.
    """

    usb = serializers.SerializerMethodField()
    web = serializers.SerializerMethodField()
    data_transfer = serializers.SerializerMethodField()
    remote_software = serializers.SerializerMethodField()

    class Meta:
        model = Policy
        fields = ["version", "usb", "web", "data_transfer", "remote_software"]

    def get_usb(self, obj: Policy) -> dict[str, str]:
        return {"mode": obj.usb_mode}

    def get_web(self, obj: Policy) -> dict[str, Any]:
        return {
            "enabled": obj.web_enabled,
            "mode": obj.web_mode,
            "categories": obj.web_categories,
            "custom_domains": obj.web_custom_domains,
            "allow_domains": blocklists.device_allow(obj.web_allow_domains),
        }

    def get_data_transfer(self, obj: Policy) -> dict[str, Any]:
        return {
            "enabled": obj.data_transfer_enabled,
            "usb_warn_bytes": obj.data_transfer_usb_warn_bytes,
            "lan_warn_bytes": obj.data_transfer_lan_warn_bytes,
            "email_warn_bytes": obj.data_transfer_email_warn_bytes,
            "web_upload_warn_bytes": obj.web_upload_warn_bytes,
            "include_details": obj.data_transfer_include_details,
            "usb_lockdown": obj.data_transfer_usb_lockdown,
        }

    def get_remote_software(self, obj: Policy) -> dict[str, Any]:
        return {
            "enabled": obj.remote_software_enabled,
            "blocking_enabled": obj.remote_software_blocking_enabled,
            "blocked_tools": obj.remote_software_blocked_tools,
            "extra_tool_executables": obj.remote_software_extra_tool_executables,
        }


class PolicySerializer(DevicePolicySerializer):
    """Owner view: the device shape plus `updated_at`. Hidden names stay ids here; `allow_sites` is what to show."""

    class Meta(DevicePolicySerializer.Meta):
        fields = [*DevicePolicySerializer.Meta.fields, "updated_at"]

    def get_web(self, obj: Policy) -> dict[str, Any]:
        return {
            **super().get_web(obj),
            "allow_domains": blocklists.owner_allow(obj.web_allow_domains),
            "allow_sites": blocklists.allow_sites(blocklists.owner_allow(obj.web_allow_domains)),
        }


# --- Events -----------------------------------------------------------------

MAX_EVENTS_PER_UPLOAD = 100
MAX_EVENT_DATA_BYTES = 4096


class EventInSerializer(serializers.Serializer):
    """One queued agent event. `id` is the agent's uuid, stored as `client_id`."""

    id = serializers.UUIDField()
    type = serializers.RegexField(
        EVENT_TYPE_PATTERN,
        max_length=64,
        error_messages={"invalid": "Use dotted lowercase names like usb.connected."},
    )
    # Naive timestamps are read as UTC (machine clocks), not the server's TIME_ZONE.
    occurred_at = serializers.DateTimeField(default_timezone=dt_timezone.utc)
    severity = serializers.ChoiceField(
        choices=DeviceEvent.Severity.choices, default=DeviceEvent.Severity.INFO
    )
    data = serializers.JSONField(default=dict)

    def validate_data(self, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise serializers.ValidationError("Must be a JSON object.")
        size = len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        if size > MAX_EVENT_DATA_BYTES:
            raise serializers.ValidationError(
                f"Too large ({size} bytes); keep it under {MAX_EVENT_DATA_BYTES} bytes."
            )
        return value


class EventUploadSerializer(serializers.Serializer):
    events = EventInSerializer(
        many=True, allow_empty=False, max_length=MAX_EVENTS_PER_UPLOAD
    )


class EventFeedQuerySerializer(serializers.Serializer):
    """Query params for GET /api/devices/events/."""

    device = serializers.IntegerField(min_value=1, required=False)
    # One team member's PCs (the dashboard's "Everyone / one person" filter).
    member = serializers.IntegerField(min_value=1, required=False)
    # Comma-separated event types, e.g. "web.blocked_attempt" -- a feature page asks only for its own,
    # so busy types elsewhere can't push its alerts out of the `limit`.
    types = serializers.CharField(max_length=1000, required=False)
    limit = serializers.IntegerField(min_value=1, max_value=200, default=50)
    # "alert" = rule confirmations left out; "confirmation" = only them. Omitted = everything.
    kind = serializers.ChoiceField(choices=[("alert", "Alerts"), ("confirmation", "Confirmations")], required=False)
    handled = serializers.BooleanField(required=False, allow_null=True, default=None)

    def validate_types(self, value: str) -> list[str]:
        types = [t.strip() for t in value.split(",") if t.strip()]
        if len(types) > 40 or any(len(t) > 64 for t in types):
            raise serializers.ValidationError("Too many or too long event types.")
        return types


class EventSerializer(serializers.ModelSerializer):
    hostname = serializers.CharField(source="device.hostname", read_only=True)
    title = serializers.SerializerMethodField()
    kind = serializers.SerializerMethodField()

    class Meta:
        model = DeviceEvent
        fields = [
            "id", "device_id", "hostname", "type", "severity", "title",
            "occurred_at", "received_at", "data", "kind", "handled_at", "handled_by",
        ]

    def get_title(self, obj: DeviceEvent) -> str:
        return build_title(obj.type, obj.data, obj.device.hostname)

    def get_kind(self, obj: DeviceEvent) -> str:
        """ "confirmation" for rule confirmations (kept out of alert counts), "alert" for everything else."""
        return event_kind(obj.type)


# --- Usage metrics ----------------------------------------------------------

MAX_METRICS_PER_UPLOAD = 1000


class MetricInSerializer(serializers.Serializer):
    """
    One hour-bucketed usage row from the agent.

    `key` may be empty (e.g. a bare "transfer.usb" total); `category` may not.
    Counts are non-negative. `bucket_start` naive timestamps are read as UTC.
    """

    bucket_start = serializers.DateTimeField(default_timezone=dt_timezone.utc)
    category = serializers.CharField(max_length=64, allow_blank=False, trim_whitespace=True)
    key = serializers.CharField(
        max_length=255, required=False, allow_blank=True, default="", trim_whitespace=True
    )
    count = serializers.IntegerField(min_value=0, required=False, default=0)
    bytes = serializers.IntegerField(min_value=0, required=False, default=0)
    seconds = serializers.IntegerField(min_value=0, required=False, default=0)


class MetricUploadSerializer(serializers.Serializer):
    """POST /api/devices/metrics/upload/ -- 1..1000 hour-bucketed rows."""

    metrics = MetricInSerializer(
        many=True, allow_empty=False, max_length=MAX_METRICS_PER_UPLOAD
    )


class MetricsQuerySerializer(serializers.Serializer):
    """Query params for the owner's GET /api/devices/metrics/."""

    member = serializers.IntegerField(min_value=1, required=False)
    device = serializers.IntegerField(min_value=1, required=False)
    days = serializers.IntegerField(min_value=1, max_value=31, default=7)
    category = serializers.CharField(max_length=64, required=False)


class MetricsTopQuerySerializer(serializers.Serializer):
    """Query params for the owner's GET /api/devices/metrics/top/ (per-key breakdown)."""

    category = serializers.CharField(max_length=64)
    member = serializers.IntegerField(min_value=1, required=False)
    device = serializers.IntegerField(min_value=1, required=False)
    days = serializers.IntegerField(min_value=1, max_value=31, default=7)
    limit = serializers.IntegerField(min_value=1, max_value=100, default=20)


# ---- FR-22: emailed and scheduled reports ---------------------------------------------------------------------


class _OwnMember(serializers.PrimaryKeyRelatedField):
    """A member of the requesting owner's team (context["owner"]); anyone else's is "not found"."""

    def get_queryset(self):  # type: ignore[no-untyped-def]
        return Member.objects.filter(owner=self.context["owner"])


class ReportSendSerializer(serializers.Serializer):
    """POST reports/send/: the period shown, who it's about, and who gets it."""

    start = serializers.DateField()
    end = serializers.DateField()
    member = _OwnMember(required=False, allow_null=True)
    send_to_owner = serializers.BooleanField(default=True)
    send_to_members = serializers.BooleanField(default=False)
    emails = serializers.ListField(child=serializers.EmailField(), required=False, default=list, max_length=5)
    include_csv = serializers.BooleanField(default=False)

    def to_internal_value(self, data):  # type: ignore[no-untyped-def]
        # The page sends "from"/"to" like the GET; "from" is a Python keyword, so map it here.
        if hasattr(data, "copy"):
            data = data.copy()
        if "from" in data and "start" not in data:
            data["start"] = data.get("from")
        if "to" in data and "end" not in data:
            data["end"] = data.get("to")
        return super().to_internal_value(data)

    def validate(self, attrs):  # type: ignore[no-untyped-def]
        if not (attrs.get("send_to_owner") or attrs.get("send_to_members") or attrs.get("emails")):
            raise serializers.ValidationError("Choose who gets the report.")
        return attrs


class ReportScheduleSerializer(serializers.ModelSerializer):
    member = _OwnMember(required=False, allow_null=True)
    member_name = serializers.SerializerMethodField()
    description = serializers.SerializerMethodField()
    weekday = serializers.IntegerField(min_value=0, max_value=6, required=False)
    month_day = serializers.IntegerField(min_value=1, max_value=28, required=False)
    # 2-90 days; with a start date (F-09 "Pick dates") 1-90, or 0 = once.
    every_days = serializers.IntegerField(min_value=0, max_value=90, required=False)
    send_hour = serializers.IntegerField(min_value=0, max_value=23, required=False)
    extra_emails = serializers.ListField(child=serializers.EmailField(), required=False, max_length=5)

    class Meta:
        model = ReportSchedule
        fields = [
            "id", "member", "member_name", "frequency", "weekday", "month_day", "every_days", "start_date", "send_hour",
            "covers", "send_to_owner", "send_to_members", "extra_emails", "include_csv", "is_active", "description",
            "next_run_at", "last_sent_at", "last_status", "created_at",
        ]
        read_only_fields = ["next_run_at", "last_sent_at", "last_status", "created_at"]

    def get_member_name(self, obj) -> str | None:  # type: ignore[no-untyped-def]
        return obj.member.name if obj.member_id else None

    def get_description(self, obj) -> str:  # type: ignore[no-untyped-def]
        from .report_schedules import describe

        return describe(obj)

    def validate_extra_emails(self, value):  # type: ignore[no-untyped-def]
        from .report_mail import clean_emails

        return clean_emails(value)

    def validate(self, attrs):  # type: ignore[no-untyped-def]
        def pick(name: str):  # type: ignore[no-untyped-def]
            if name in attrs:
                return attrs[name]
            if self.instance is not None:
                return getattr(self.instance, name)
            return ReportSchedule._meta.get_field(name).get_default()

        if not (pick("send_to_owner") or pick("send_to_members") or (pick("extra_emails") or [])):
            raise serializers.ValidationError("Choose who gets the report.")
        custom = pick("frequency") == ReportSchedule.Frequency.CUSTOM
        start, every = pick("start_date"), pick("every_days")
        if custom and start is None and every < 2:
            raise serializers.ValidationError({"every_days": ["Send it every 2 to 90 days, or pick a start date."]})
        if attrs.get("start_date") is not None and attrs["start_date"] < timezone.localdate():
            raise serializers.ValidationError({"start_date": ["Pick today or a later day."]})
        if self.instance is None and "covers" not in attrs:
            from .report_schedules import default_covers

            # F-10 / D2: a new daily report sent in the evening covers that day.
            attrs["covers"] = default_covers(pick("send_hour"))
        return attrs


class ReportDeliverySerializer(serializers.Serializer):
    id = serializers.IntegerField()
    schedule = serializers.IntegerField(source="schedule_id", allow_null=True)
    member_name = serializers.SerializerMethodField()
    period_from = serializers.DateField()
    period_to = serializers.DateField()
    recipients = serializers.ListField(child=serializers.CharField())
    status = serializers.CharField()
    detail = serializers.CharField()
    created_at = serializers.DateTimeField()

    def get_member_name(self, obj) -> str | None:  # type: ignore[no-untyped-def]
        return obj.member.name if obj.member_id else None


# --- FR-20 v2 + v1.4 team tasks ---------------------------------------------------


class TaskStepSerializer(serializers.Serializer):
    id = serializers.IntegerField(read_only=True)
    title = serializers.CharField(read_only=True)
    done = serializers.BooleanField(read_only=True)
    # v1.4: who ticks it (null = anyone on the task), who ticked it and when.
    owner_id = serializers.IntegerField(read_only=True, allow_null=True)
    done_by_id = serializers.IntegerField(read_only=True, allow_null=True)
    done_at = serializers.DateTimeField(read_only=True, allow_null=True)


class TaskActivitySerializer(serializers.Serializer):
    # v1.6 (TASK-03): the row's id (what `undo_of` names), its undo window and when it was undone.
    id = serializers.IntegerField(read_only=True)
    at = serializers.DateTimeField(read_only=True)
    by = serializers.CharField(read_only=True)
    action = serializers.CharField(read_only=True)
    note = serializers.CharField(read_only=True)
    # v1.4: the person who did it (null for the owner and lines from before 1.4).
    member_id = serializers.IntegerField(read_only=True, allow_null=True)
    member_name = serializers.SerializerMethodField()
    undo_until = serializers.DateTimeField(read_only=True, allow_null=True)
    undone_at = serializers.DateTimeField(read_only=True, allow_null=True)

    def get_member_name(self, obj: Any) -> str | None:
        return obj.member.name if obj.member_id and obj.member else None


def _agent_below_14(device: Any) -> bool:
    from .services import _parse_version

    version = _parse_version(getattr(device, "agent_version", "") or "")
    return bool(version) and version < (1, 4)


class TaskSerializer(serializers.Serializer):
    """
    The Task of the FR-20 v2 contract + the v1.4 team-task fields, for the owner's dashboard and the member's Zinwe window
    alike. Context: `request`; `device` (a device call: adds the `me` block, and a Zinwe window older than 1.4 gets
    "cantdo" as "help"); `viewer_member_id` (whose unread count; None = the owner).
    """

    id = serializers.IntegerField(read_only=True)
    member_id = serializers.IntegerField(read_only=True)
    member_name = serializers.CharField(source="member.name", read_only=True)
    # FR-44: the assignee's picture (same object as the member payloads' `picture`).
    member_picture = serializers.SerializerMethodField()
    title = serializers.CharField(read_only=True)
    note = serializers.CharField(read_only=True)
    due_at = serializers.DateTimeField(read_only=True, allow_null=True)
    priority = serializers.CharField(read_only=True)
    steps = TaskStepSerializer(many=True, read_only=True)
    status = serializers.SerializerMethodField()
    help_note = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField(read_only=True)
    updated_at = serializers.DateTimeField(read_only=True)
    status_changed_at = serializers.DateTimeField(read_only=True)
    status_changed_by = serializers.CharField(read_only=True)
    message_id = serializers.IntegerField(read_only=True, allow_null=True)
    activity = TaskActivitySerializer(many=True, read_only=True)
    # v1.3.5 (F-17): how many chat lines are about this task (its thread). Lists annotate it; a lone task counts.
    talk_count = serializers.SerializerMethodField()
    # v1.4 team tasks.
    member = serializers.IntegerField(source="member_id", read_only=True)
    mode = serializers.CharField(read_only=True)
    in_order = serializers.BooleanField(read_only=True)
    repeat = serializers.CharField(read_only=True)
    next_on = serializers.DateField(read_only=True, allow_null=True)
    group_id = serializers.IntegerField(read_only=True, allow_null=True)
    repeat_of_id = serializers.IntegerField(read_only=True, allow_null=True)
    people = serializers.SerializerMethodField()
    cantdo_note = serializers.CharField(read_only=True)
    reopen_note = serializers.CharField(read_only=True)
    nudged_at = serializers.DateTimeField(read_only=True, allow_null=True)
    chat = serializers.SerializerMethodField()
    # v1.6 (TASK-03): goes up on every change; the caller's own undo still open on this task (or null).
    rev = serializers.IntegerField(read_only=True)
    my_undo = serializers.SerializerMethodField()

    def to_representation(self, instance: Any) -> dict[str, Any]:
        data = super().to_representation(instance)
        device = self.context.get("device")
        if device is not None and device.member_id:
            from .work_tasks import me_block

            data["me"] = me_block(instance, device.member_id)
        return data

    def _legacy(self) -> bool:
        device = self.context.get("device")
        return device is not None and _agent_below_14(device)

    def get_status(self, obj: Any) -> str:
        # A Zinwe window older than 1.4 doesn't know "cantdo": it shows it as "help" (with the reason as the note).
        if obj.status == Task.Status.CANTDO and self._legacy():
            return Task.Status.HELP
        return obj.status

    def get_help_note(self, obj: Any) -> str:
        if obj.status == Task.Status.CANTDO and self._legacy():
            return obj.cantdo_note
        return obj.help_note

    def get_talk_count(self, obj: Any) -> int:
        n = getattr(obj, "talk_count", None)
        return n if n is not None else obj.talk.count()

    def get_member_picture(self, obj: Any) -> dict[str, Any] | None:
        from .pictures import picture_payload

        return picture_payload(obj.member, self.context.get("request"))

    def get_people(self, obj: Any) -> list[dict[str, Any]]:
        from .pictures import picture_payload
        from .work_tasks import people_of, person_state, person_steps, steps_of

        steps = steps_of(obj)
        out = []
        for p in people_of(obj):
            done, total = person_steps(steps, p.member_id)
            out.append({
                "member_id": p.member_id, "name": p.member.name, "role": p.member.role,
                "picture": picture_payload(p.member, self.context.get("request")),
                "state": person_state(obj, p, steps), "steps_total": total, "steps_done": done,
                "seen_at": _iso(p.seen_at), "started_at": _iso(p.started_at), "done_at": _iso(p.done_at),
                "note": p.flag_note if p.flag else "",
            })
        return out

    def get_my_undo(self, obj: Any) -> dict[str, Any] | None:
        from .task_undo import my_undo

        device = self.context.get("device")
        if device is not None:
            return my_undo(obj, device.member_id)
        # e.g. a task card inside GET /api/devices/messages/: the viewer is the request's caller (actor rule, E3).
        from z_apps.actor import viewer_member_id

        return my_undo(obj, viewer_member_id(self.context.get("request")))

    def get_chat(self, obj: Any) -> dict[str, Any]:
        from .work_tasks import chat_summaries

        if getattr(obj, "_chat", None) is None:
            chat_summaries([obj], self.context.get("viewer_member_id"))
        chat = dict(obj._chat)
        if chat.get("last"):
            chat["last"] = {**chat["last"], "at": _iso(chat["last"]["at"])}
        return chat


def _iso(value: Any) -> str | None:
    return serializers.DateTimeField().to_representation(value) if value else None


def task_context(request: Any, device: Any = None, tasks: Any = None) -> dict[str, Any]:
    """Serializer context for tasks; with `tasks`, their chat summaries are loaded in two queries."""
    viewer = device.member_id if device is not None else None
    if tasks is not None:
        from .work_tasks import chat_summaries

        chat_summaries(list(tasks), viewer)
    return {"request": request, "device": device, "viewer_member_id": viewer}


def _task_of(message: Message) -> Any:
    try:
        return message.task  # reverse one-to-one: raises when the line carries no task
    except Exception:  # noqa: BLE001 -- RelatedObjectDoesNotExist
        return None


class TaskCreateSerializer(serializers.Serializer):
    """POST /api/devices/members/<id>/tasks/ -- {title, note?, due_at?, priority?, steps?: [title]}."""

    title = serializers.CharField(max_length=120, trim_whitespace=True)
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")
    due_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
    priority = serializers.ChoiceField(choices=Task.Priority.choices, required=False, default=Task.Priority.NORMAL)
    steps = serializers.ListField(
        child=serializers.CharField(max_length=200, allow_blank=True, trim_whitespace=True),
        required=False, default=list, max_length=20,
    )


def _validate_step_items(value: list[Any], allow_done: bool) -> list[Any]:
    for item in value:
        if isinstance(item, str):
            if len(item) > 200:
                raise serializers.ValidationError("A step is up to 200 characters.")
        elif isinstance(item, dict):
            if not isinstance(item.get("title", ""), str) or len(item.get("title", "")) > 200:
                raise serializers.ValidationError("A step needs a title of up to 200 characters.")
            if "id" in item and item["id"] is not None and not isinstance(item["id"], int):
                raise serializers.ValidationError("A step id is a number.")
            if "done" in item and (not allow_done or not isinstance(item["done"], bool)):
                raise serializers.ValidationError("done is true or false.")
            owner_id = item.get("owner_id")
            if owner_id is not None and (not isinstance(owner_id, int) or isinstance(owner_id, bool)):
                raise serializers.ValidationError("A step's owner_id is a member id or null.")
        else:
            raise serializers.ValidationError("Each step is a title or {title, owner_id}.")
    return value


class TeamTaskCreateSerializer(serializers.Serializer):
    """
    POST /api/devices/tasks/ (v1.4) -- {title, note?, due_at?, priority?, member_ids?, group_id?, post_in_group?,
    mode?, in_order?, repeat?, steps?: [title | {title, owner_id}]}. With only group_id, the task goes to the group's
    people.
    """

    title = serializers.CharField(max_length=120, trim_whitespace=True)
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")
    due_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
    priority = serializers.ChoiceField(choices=Task.Priority.choices, required=False, default=Task.Priority.NORMAL)
    member_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, default=list,
                                       max_length=50)
    group_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    post_in_group = serializers.BooleanField(required=False, default=True)
    mode = serializers.ChoiceField(choices=Task.Mode.choices, required=False, default=Task.Mode.ALL)
    in_order = serializers.BooleanField(required=False, default=False)
    repeat = serializers.ChoiceField(choices=Task.Repeat.choices, required=False, allow_blank=True, default="")
    steps = serializers.ListField(child=serializers.JSONField(), required=False, default=list, max_length=20)

    def validate_steps(self, value: list[Any]) -> list[Any]:
        return _validate_step_items(value, allow_done=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if not attrs["member_ids"] and not attrs.get("group_id"):
            raise serializers.ValidationError({"member_ids": ["Pick at least one person or a group."]})
        return attrs


class TaskUpdateSerializer(serializers.Serializer):
    """
    PATCH /api/devices/tasks/<id>/ -- any of {title, note, due_at, priority, repeat, in_order,
    steps: [title | {id?, title, done?, owner_id?}]}.
    """

    title = serializers.CharField(max_length=120, trim_whitespace=True, required=False)
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True)
    due_at = serializers.DateTimeField(required=False, allow_null=True)
    priority = serializers.ChoiceField(choices=Task.Priority.choices, required=False)
    repeat = serializers.ChoiceField(choices=Task.Repeat.choices, required=False, allow_blank=True)
    in_order = serializers.BooleanField(required=False)
    steps = serializers.ListField(child=serializers.JSONField(), required=False, max_length=20)

    def validate_steps(self, value: list[Any]) -> list[Any]:
        return _validate_step_items(value, allow_done=True)


class TaskOwnerActionSerializer(serializers.Serializer):
    """
    POST /api/devices/tasks/<id>/action/ (owner) -- {action: approve|reopen|cancel|restore|nudge|reply|reassign|move_due|
    undo, note?, member_id?, from_member_id?, due_at?, undo_of?}.
    """

    action = serializers.ChoiceField(
        choices=["approve", "reopen", "cancel", "nudge", "reply", "reassign", "move_due", "restore", "undo"]
    )
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")
    member_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    from_member_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    due_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
    # v1.6 undo: the activity to undo (my_undo.activity_id); without it, the caller's latest undoable one.
    undo_of = serializers.IntegerField(required=False, allow_null=True, default=None)


class TaskDeviceActionSerializer(serializers.Serializer):
    """
    POST /api/devices/tasks/<id>/action/ (device) -- {action: seen|start|tick|untick|help|cantdo|finish (v1.4), or the
    pre-1.4 accept|done|note, or undo (v1.6); note?, step_id?, step_done?, undo_of?}.
    """

    action = serializers.ChoiceField(
        choices=["seen", "accept", "start", "help", "done", "note", "tick", "untick", "cantdo", "finish", "undo"]
    )
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")
    step_id = serializers.IntegerField(required=False, allow_null=True, default=None)
    step_done = serializers.BooleanField(required=False, allow_null=True, default=None)
    undo_of = serializers.IntegerField(required=False, allow_null=True, default=None)


class TaskChatPostSerializer(serializers.Serializer):
    """POST /api/devices/tasks/<id>/chat/ and /api/tasks/<id>/chat/ -- {body, via?}."""

    body = serializers.CharField(max_length=2000, trim_whitespace=True)
    # v2.0 WA-01 (specs/v20.md V8, core §3.7 G4): "" or "whatsapp", a label only.
    via = serializers.ChoiceField(choices=["", "whatsapp"], required=False, default="",
                                  error_messages={"invalid_choice": 'Use "whatsapp" or leave it out.'})


class TaskChatQuerySerializer(serializers.Serializer):
    """GET /api/devices/tasks/<id>/chat/?after=<line id>."""

    after = serializers.IntegerField(min_value=1, required=False, default=None)


def task_chat_line(line: Message, owner_name: str) -> dict[str, Any]:
    """One task-chat line: {id, by: {kind, member_id, name}, body, at}."""
    mine = line.sender == Message.Sender.OWNER
    return {
        "id": line.pk,
        "by": {"kind": "owner", "member_id": None, "name": owner_name} if mine
        else {"kind": "member", "member_id": line.member_id, "name": line.member.name},
        "body": line.body,
        "at": _iso(line.created_at),
        "via": line.via or "",  # v2.0 V8
    }


class TaskListQuerySerializer(serializers.Serializer):
    """GET /api/devices/tasks/?status=open|done|all&member=<id> (owner)."""

    status = serializers.ChoiceField(choices=["open", "done", "all"], required=False, default="open")
    member = serializers.IntegerField(required=False, min_value=1, default=None)


# --- A member's own to-dos ------------------------------------------------------


class MemberTodoSerializer(serializers.Serializer):
    """
    One to-do, for the member's Zinwe window and (read-only) the owner's dashboard: the legacy to-do JSON (contract tasks
    9.2). Since v1.7 a to-do is a personal task (`Task(kind=personal)`, `member_todos.py`); the shape is unchanged:
    `id` = the task id, `status` open / done (`progress` -> open), steps `{title, done}`, `updated_at` = the member's
    clock (`client_updated_at`, X-18: old agents decide last-write-wins on it), `created_at` = the task's. Due times and
    attachments are not shown to old agents.
    """

    id = serializers.IntegerField(read_only=True)
    client_id = serializers.SerializerMethodField()
    member_id = serializers.IntegerField(read_only=True)
    member_name = serializers.CharField(source="member.name", read_only=True)
    title = serializers.CharField(read_only=True)
    due_date = serializers.SerializerMethodField()
    steps = serializers.SerializerMethodField()
    status = serializers.SerializerMethodField()
    done_at = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField(read_only=True)
    updated_at = serializers.SerializerMethodField()
    deleted = serializers.SerializerMethodField()
    # v1.3.5 (F-17): chat lines about this to-do (its thread in the owner's chat); since v1.7 lines `about_task` = it.
    talk_count = serializers.SerializerMethodField()

    def get_client_id(self, obj: Task) -> str:
        return obj.client_id or ""

    def get_due_date(self, obj: Task) -> str | None:
        from .task_due import due_of

        due = due_of(obj)
        return due["date"] if due else None

    def get_steps(self, obj: Task) -> list[dict[str, Any]]:
        steps = sorted(obj.steps.all(), key=lambda s: (s.position, s.pk))
        return [{"title": s.title, "done": s.done} for s in steps]

    def get_status(self, obj: Task) -> str:
        return MemberTodo.Status.DONE if obj.status == Task.Status.DONE else MemberTodo.Status.OPEN

    def get_done_at(self, obj: Task) -> str | None:
        if obj.status != Task.Status.DONE:
            return None
        person = next((p for p in obj.people.all() if p.member_id == obj.member_id), None)
        at = (person.done_at if person is not None else None) or obj.status_changed_at
        return serializers.DateTimeField().to_representation(at)

    def get_updated_at(self, obj: Task) -> str:
        return serializers.DateTimeField().to_representation(obj.client_updated_at or obj.updated_at)

    def get_deleted(self, obj: Task) -> bool:
        return obj.deleted_at is not None

    def get_talk_count(self, obj: Task) -> int:
        n = getattr(obj, "talk_count", None)
        return n if n is not None else obj.talk.count()


class MemberTodoStepSerializer(serializers.Serializer):
    title = serializers.CharField(max_length=200, trim_whitespace=True)
    done = serializers.BooleanField(required=False, default=False)


class MemberTodoSaveSerializer(serializers.Serializer):
    """PUT /api/devices/todos/<client_id>/ -- {title, due_date?, steps?: [{title, done?}], status?, updated_at}."""

    title = serializers.CharField(max_length=200, trim_whitespace=True)
    due_date = serializers.DateField(required=False, allow_null=True, default=None)
    steps = MemberTodoStepSerializer(many=True, required=False, default=list, max_length=MAX_TODO_STEPS)
    status = serializers.ChoiceField(choices=MemberTodo.Status.choices, required=False, default=MemberTodo.Status.OPEN)
    updated_at = serializers.DateTimeField()


class MemberTodoDeleteSerializer(serializers.Serializer):
    """DELETE /api/devices/todos/<client_id>/ -- {updated_at}."""

    updated_at = serializers.DateTimeField()


class MemberTodoListQuerySerializer(serializers.Serializer):
    """GET /api/devices/todos/?status=open|done|all&member=<id> (owner)."""

    status = serializers.ChoiceField(choices=["open", "done", "all"], required=False, default="all")
    member = serializers.IntegerField(required=False, min_value=1, default=None)
