"""Enrollment keys, endpoint devices (PCs running the Zinwe agent), their policy and events."""
from __future__ import annotations

import hashlib
import secrets
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.db import models
from django.utils import timezone

# Crockford-ish alphabet: no 0/O/1/I/L, so keys survive being read out over the phone.
_KEY_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


def generate_enrollment_key() -> str:
    """`ZNW-XXXX-XXXX-XXXX` -- 12 random chars (~59 bits)."""
    groups = ["".join(secrets.choice(_KEY_ALPHABET) for _ in range(4)) for _ in range(3)]
    return "ZNW-" + "-".join(groups)


def generate_member_code() -> str:
    """
    `ZM-XXXX-XXXX` -- 8 chars from the Crockford-ish alphabet (~40 bits).

    This is the per-member enrol secret the owner hands to one employee: unguessable
    enough to stand in for a password, short enough to type off a screen.
    """
    groups = ["".join(secrets.choice(_KEY_ALPHABET) for _ in range(4)) for _ in range(2)]
    return "ZM-" + "-".join(groups)


def hash_device_token(token: str) -> str:
    """Device tokens are stored as SHA-256 hex; the raw token only ever lives on the PC."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class EnrollmentKey(models.Model):
    """
    A reusable key the business owner pastes into the agent installer.

    One active key per owner; rotating revokes the old one. Devices that already
    enrolled keep working -- the key is only needed to join.
    """

    owner = models.ForeignKey(
        "z_auth.User", on_delete=models.CASCADE, related_name="enrollment_keys"
    )
    key = models.CharField(max_length=32, unique=True, default=generate_enrollment_key)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["owner", "is_active"])]

    def __str__(self) -> str:
        return f"{self.key} ({self.owner})"


class Member(models.Model):
    """
    One employee the owner has registered. The owner adds a member (name + email)
    on the dashboard and gets back `member_code` -- the id handed to that employee's
    PC installer. The code (plus the matching email) is what the agent enrols with,
    replacing the old org-wide enrollment key.
    """

    class Role(models.TextChoices):
        """What they do (FR-19): gives their card a colour theme on the owner's dashboard. Optional."""

        DEVELOPER = "developer", "Developer"
        DESIGNER = "designer", "Designer"
        SALES = "sales", "Sales"
        SUPPORT = "support", "Support"
        ACCOUNTS = "accounts", "Accounts"
        OPERATIONS = "operations", "Operations"
        MANAGEMENT = "management", "Management"
        OTHER = "other", "Other"

    class PictureKind(models.TextChoices):
        """FR-44: what the member's picture is. None = their initials on the role tint."""

        NONE = "", "Initials"
        AVATAR = "avatar", "Library avatar"
        PHOTO = "photo", "Photo"

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="members")
    name = models.CharField(max_length=150)
    email = models.EmailField()
    role = models.CharField(max_length=20, choices=Role.choices, blank=True, default="")
    member_code = models.CharField(max_length=16, unique=True, default=generate_member_code)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # FR-44 team pictures (z_devices.pictures): a library avatar key, or a 256 px JPEG stored under
    # MEDIA_ROOT/member-pictures/ (never served from /media/: only through a signed URL that names the version).
    picture_kind = models.CharField(max_length=8, choices=PictureKind.choices, blank=True, default="")
    picture_key = models.CharField(max_length=8, blank=True, default="")
    picture_file = models.FileField(upload_to="member-pictures/", max_length=120, blank=True, default="")
    # Bumped on every change, so the signed URL (and every client cache) changes with the picture.
    picture_version = models.PositiveIntegerField(default=0)
    picture_updated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # One member per email per owner, case-insensitively (emails are stored
            # lowercased, so a plain-field unique constraint is enough).
            models.UniqueConstraint(fields=["owner", "email"], name="uniq_member_email_per_owner")
        ]
        indexes = [models.Index(fields=["owner", "is_active"])]

    def __str__(self) -> str:
        return f"{self.name} <{self.email}> ({self.member_code})"


class Device(models.Model):
    """One Windows PC running the agent, owned by the business account that enrolled it."""

    class Platform(models.TextChoices):
        WINDOWS = "windows", "Windows"
        LINUX = "linux", "Linux"
        MACOS = "macos", "macOS"

    class WorkState(models.TextChoices):
        """
        Where the member is in their work day, reported on each heartbeat.

        Drives the owner's status column (working / on break / offline...). The
        agent is the source of truth; we just store the latest value.
        """

        NOT_STARTED = "not_started", "Not started"
        WORKING = "working", "Working"
        ON_BREAK = "on_break", "On break"
        ENDED = "ended", "Ended"

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="devices")
    enrollment_key = models.ForeignKey(
        EnrollmentKey, null=True, blank=True, on_delete=models.SET_NULL, related_name="devices"
    )
    member = models.ForeignKey(
        Member, null=True, blank=True, on_delete=models.SET_NULL, related_name="devices"
    )
    machine_id = models.CharField(
        max_length=64, help_text="Stable OS install id (Windows MachineGuid)."
    )
    hostname = models.CharField(max_length=255)
    platform = models.CharField(max_length=16, choices=Platform.choices, default=Platform.WINDOWS)
    os_version = models.CharField(max_length=128, blank=True)
    agent_version = models.CharField(max_length=32, blank=True)
    token_hash = models.CharField(max_length=64, unique=True)
    is_revoked = models.BooleanField(default=False)
    enrolled_at = models.DateTimeField(default=timezone.now)
    # v2.0 (wave 17 finding 15): when this PC joined its current member. `enroll_device` reuses the row when a PC is
    # re-enrolled to someone else, so a member's own alerts (W1, push) and the owner's per-member reads (V4) count only
    # events from this moment on: the new member never sees the old one's alerts. Null = a row from before v2.0 (no
    # bound, as before) or a PC without a member.
    member_since = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    last_ip = models.GenericIPAddressField(null=True, blank=True)

    # Work status, carried on every heartbeat (M6). `work_updated_at` is when the
    # agent last reported it, so the owner can tell a fresh "on break" from a stale one.
    work_state = models.CharField(
        max_length=16, choices=WorkState.choices, default=WorkState.NOT_STARTED
    )
    worked_seconds = models.PositiveIntegerField(default=0)
    break_seconds = models.PositiveIntegerField(default=0)
    work_updated_at = models.DateTimeField(null=True, blank=True)
    # When the current work state began (the widget's last change). The widget reports *settled*
    # seconds only, so the running stretch is added at read time (FR-03): see live_work_seconds().
    work_since = models.DateTimeField(null=True, blank=True)
    # One person, one work day, across PCs: the server decides which of a member's PCs owns the day (last Start day
    # wins, services._settle_work_day). While this PC's day has moved, `work_moved_to` is the PC it went to and
    # `work_moved_at` when; this PC's work state is then no longer counted (an older agent that keeps reporting it is
    # ignored). The PC itself stays enrolled, connected and protected: only the work session moved.
    work_moved_to = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    work_moved_at = models.DateTimeField(null=True, blank=True)
    # What this PC's timer carries on from after the day moved here, as the heartbeat hands it over: at, worked_seconds,
    # break_seconds, breaks, first_start, from_hostname. Good for that day only.
    work_carry = models.JSONField(null=True, blank=True)

    # The member's own consent to monitoring on this PC (DPDP: free, specific, informed,
    # affirmative), given on the Zinwe widget's consent screen and reported on the heartbeat.
    consent_version = models.CharField(max_length=20, blank=True)
    consent_at = models.DateTimeField(null=True, blank=True)
    # The member may also say no (owner decision 2026-10-17): then nothing is collected on this PC
    # (work hours and chat still work). "pending" = not answered yet.
    CONSENT_PENDING = "pending"
    CONSENT_GIVEN = "given"
    CONSENT_DECLINED = "declined"
    consent_declined_at = models.DateTimeField(null=True, blank=True)

    # USB read-only lockdown (a big USB copy auto-switched this PC to read-only) and the owner's
    # "Restore USB": requested_at is when they pressed it, delivered_at when a heartbeat passed it on.
    usb_locked_at = models.DateTimeField(null=True, blank=True)
    usb_restore_requested_at = models.DateTimeField(null=True, blank=True)
    usb_restore_delivered_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["hostname"]
        constraints = [
            models.UniqueConstraint(fields=["owner", "machine_id"], name="uniq_device_per_owner")
        ]

    def __str__(self) -> str:
        return f"{self.hostname} ({self.owner})"

    @staticmethod
    def new_token() -> str:
        return secrets.token_urlsafe(32)

    @property
    def consent_state(self) -> str:
        """pending / given / declined (the latest answer on this PC wins)."""
        if self.consent_declined_at is not None and (
            self.consent_at is None or self.consent_declined_at >= self.consent_at
        ):
            return self.CONSENT_DECLINED
        if self.consent_at is not None:
            return self.CONSENT_GIVEN
        return self.CONSENT_PENDING

    def live_work_seconds(self, now=None) -> tuple[int, int]:
        """
        (worked, break) seconds for today including the stretch still running (FR-03). The widget
        settles time only when the member changes state, so "Working since 09:00, no break yet"
        arrives as 0 worked seconds. Counted up to now while the PC is online, else only up to its
        last heartbeat (a PC switched off mid-day doesn't keep earning hours).
        """
        worked, on_break = int(self.worked_seconds or 0), int(self.break_seconds or 0)
        if self.work_since is None or self.work_state not in (self.WorkState.WORKING, self.WorkState.ON_BREAK):
            return worked, on_break
        now = now or timezone.now()
        end = now if self.is_online else (self.last_seen_at or self.work_since)
        running = max(0, int((min(end, now) - self.work_since).total_seconds()))
        if self.work_state == self.WorkState.WORKING:
            worked += running
        else:
            on_break += running
        return worked, on_break

    @property
    def is_online(self) -> bool:
        """Seen within ZINWE_DEVICE_OFFLINE_AFTER_SECONDS (3 missed heartbeats by default)."""
        if self.last_seen_at is None or self.is_revoked:
            return False
        window = timedelta(seconds=settings.ZINWE_DEVICE_OFFLINE_AFTER_SECONDS)
        return timezone.now() - self.last_seen_at <= window


class Policy(models.Model):
    """
    The protection rules an owner's PCs enforce. One per owner, created lazily.

    `version` goes up by one every time a rule actually changes; agents compare it
    with the `policy_version` in their heartbeat and re-fetch when it differs.
    """

    class UsbMode(models.TextChoices):
        ALLOW = "allow", "Allow"
        READ_ONLY = "read_only", "Read-only"
        BLOCK = "block", "Block"

    class WebMode(models.TextChoices):
        MONITOR = "monitor", "Monitor"  # record usage only
        BLOCK = "block", "Block"        # record usage and block the list

    # Warn-size defaults: 50 MiB for USB/LAN, 20 MiB for email attachments, 1 GiB for website uploads.
    DEFAULT_USB_WARN_BYTES = 52428800
    DEFAULT_LAN_WARN_BYTES = 52428800
    DEFAULT_EMAIL_WARN_BYTES = 20971520
    DEFAULT_UPLOAD_WARN_BYTES = 1073741824  # to one site within the agent's window

    owner = models.OneToOneField(
        "z_auth.User", on_delete=models.CASCADE, related_name="device_policy"
    )
    version = models.PositiveIntegerField(default=1)
    usb_mode = models.CharField(max_length=16, choices=UsbMode.choices, default=UsbMode.ALLOW)

    # Web usage / blocking. Monitor + empty lists = safe default (watch, block nothing).
    web_enabled = models.BooleanField(default=True)
    web_mode = models.CharField(max_length=16, choices=WebMode.choices, default=WebMode.MONITOR)
    web_categories = models.JSONField(default=list, blank=True)
    web_custom_domains = models.JSONField(default=list, blank=True)
    # Sites that stay open whatever a list says: names, and the stable id of a hidden name (blocklists.py). Never the
    # full name of a hidden site, so this column is safe to send back to the owner's browser.
    web_allow_domains = models.JSONField(default=list, blank=True)
    # Website uploads limit. Lives with the other limits on the wire ("data_transfer" block, plan module data_transfer).
    web_upload_warn_bytes = models.PositiveBigIntegerField(default=DEFAULT_UPLOAD_WARN_BYTES)

    # Data-transfer visibility. Details off by default (DPDP / consent-first).
    data_transfer_enabled = models.BooleanField(default=True)
    data_transfer_usb_warn_bytes = models.PositiveBigIntegerField(default=DEFAULT_USB_WARN_BYTES)
    data_transfer_lan_warn_bytes = models.PositiveBigIntegerField(default=DEFAULT_LAN_WARN_BYTES)
    data_transfer_email_warn_bytes = models.PositiveBigIntegerField(
        default=DEFAULT_EMAIL_WARN_BYTES
    )
    data_transfer_include_details = models.BooleanField(default=False)
    # When on, a USB copy over the usb limit auto-sets the PC to USB read-only (agent enforces).
    data_transfer_usb_lockdown = models.BooleanField(default=False)

    # Remote-software detection. Always detects; blocking is opt-in.
    remote_software_enabled = models.BooleanField(default=True)
    remote_software_blocking_enabled = models.BooleanField(default=False)
    remote_software_blocked_tools = models.JSONField(default=list, blank=True)
    remote_software_extra_tool_executables = models.JSONField(default=list, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "policies"

    def __str__(self) -> str:
        return f"Policy v{self.version} ({self.owner})"


class Message(models.Model):
    """
    A short note the owner sends one member; it surfaces on that member's widget.

    The agent polls GET /api/devices/messages/ after each heartbeat and dedupes by
    `id`, so we simply return the member's recent messages, newest first. `owner` is
    denormalised off the member for simple, index-backed owner-scoped queries and so
    the row survives even if the member FK is later repointed.
    """

    class Severity(models.TextChoices):
        INFO = "info", "Info"
        WARNING = "warning", "Warning"
        CRITICAL = "critical", "Critical"

    class Sender(models.TextChoices):
        OWNER = "owner", "Admin"
        MEMBER = "member", "Member"

    class Channel(models.TextChoices):
        """How the admin's note reaches the member. Email-only notes never go to the PC."""

        CHAT = "chat", "Chat (widget)"
        CHAT_EMAIL = "chat_email", "Chat + email"
        EMAIL = "email", "Email only"

    class Kind(models.TextChoices):
        """FR-20: a plain chat line, or the line that carries a task (its card in the thread)."""

        CHAT = "chat", "Chat"
        TASK = "task", "Task"

    owner = models.ForeignKey(
        "z_auth.User", on_delete=models.CASCADE, related_name="sent_messages"
    )
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="messages")
    # db_default too, so the previous release (which doesn't know the column) can still insert chat lines.
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.CHAT, db_default=Kind.CHAT)
    # Who wrote this line of the conversation (admin alert vs member reply).
    sender = models.CharField(max_length=10, choices=Sender.choices, default=Sender.OWNER)
    # Admin lines: widget, widget + email, or email only (member replies are always chat).
    channel = models.CharField(max_length=12, choices=Channel.choices, default=Channel.CHAT)
    title = models.CharField(max_length=120, blank=True)
    body = models.TextField(blank=True)
    severity = models.CharField(
        max_length=16, choices=Severity.choices, default=Severity.INFO
    )
    # Delivery/seen state, per side. Set true for the side that wrote the line.
    read_by_owner = models.BooleanField(default=False)
    read_by_member = models.BooleanField(default=False)
    # Receipts for the admin's lines (shown in the dashboard chat): when the member's PC first
    # pulled it, and when the member opened it in the widget's chat. Null = not yet / older rows.
    delivered_at = models.DateTimeField(null=True, blank=True)
    read_by_member_at = models.DateTimeField(null=True, blank=True)
    # v1.3.5 (F-17): a line said about one task or one of the member's own to-dos: the task's thread in the owner's
    # chat and under the task in the Zinwe window. Null = an ordinary chat line. (The task's own card line keeps
    # `kind = "task"` and no `about_*`.)
    about_task = models.ForeignKey(
        "Task", null=True, blank=True, on_delete=models.SET_NULL, related_name="talk"
    )
    about_todo = models.ForeignKey(
        "MemberTodo", null=True, blank=True, on_delete=models.SET_NULL, related_name="talk"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # v1.7 (DECISIONS L10, core 3.7): when the line's text was last edited (null = never), so a client can tell which
    # copy of a line is newer (REST vs live event). Set by the edit paths (be-core K5).
    edited_at = models.DateTimeField(null=True, blank=True)
    # v2.0 WA-01 (specs/v20.md V8, core §3.7 G4): "from WhatsApp" label; only a label, nothing about WhatsApp is kept.
    via = models.CharField(max_length=12, blank=True, default="", db_default="")
    # v2.0 (core C49, specs/v20.md V8): the sender's own id for its optimistic bubble, so a retry within 10 minutes
    # answers the line already made. Never shown to anyone but the sender (echoed on its POST answer only).
    client_ref = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["member", "-created_at"]),
            models.Index(fields=["member", "client_ref"], name="msg_member_client_ref",
                         condition=models.Q(client_ref__isnull=False)),
        ]

    def __str__(self) -> str:
        return f"{self.title} -> {self.member} ({self.severity})"


class Task(models.Model):
    """
    FR-20 v2: a piece of work the owner hands one member from the chat or the Tasks page.

    Creating it also posts a chat line (`Message.kind = "task"`, `message`) so the task sits in the thread in
    order; the member works it from their Zinwe window (device API). Status flow:
    sent -> seen -> accepted -> progress -> review (member says done, waiting for the owner's OK) -> approved,
    with the side states help (member asked for help, `help_note`) and cancelled. Rules: `work_tasks.py`.
    """

    class Status(models.TextChoices):
        SENT = "sent", "Sent"
        SEEN = "seen", "Seen"
        ACCEPTED = "accepted", "Confirmed"
        PROGRESS = "progress", "In progress"
        HELP = "help", "Needs help"
        CANTDO = "cantdo", "Can't do it"
        REVIEW = "review", "Done, waiting for your OK"
        APPROVED = "approved", "Approved"
        CANCELLED = "cancelled", "Cancelled"
        # v1.7 (TASK-06): personal tasks only (todo -> progress -> done); never sent on the legacy paths.
        TODO = "todo", "To do"
        DONE = "done", "Done"

    class Kind(models.TextChoices):
        """v1.7 (BE-02, TD1): a task the owner hands out, or a member's own (personal) task."""

        ASSIGNED = "assigned", "Assigned"
        PERSONAL = "personal", "Personal"

    class Visibility(models.TextChoices):
        """v1.7 (DECISIONS D3): assigned = team; new personal = private; to-dos moved from MemberTodo = owner_can_read."""

        TEAM = "team", "Team"
        PRIVATE = "private", "Private"
        OWNER_CAN_READ = "owner_can_read", "The owner can read it"

    class Via(models.TextChoices):
        """v1.7: the client that made the task (analytics + support)."""

        DASHBOARD = "dashboard", "Dashboard"
        BUSINESS = "business", "Business app"
        WINDOWS = "windows", "Windows app"
        CHAT = "chat", "Chat"
        VOICE = "voice", "Voice"
        ANDROID = "android", "Android app"
        EXTENSION = "extension", "Browser extension"
        WHATSAPP = "whatsapp", "WhatsApp"
        # DECISIONS L19: a member session's default (phone app / member web) when the client sends none.
        MEMBER_APP = "member_app", "Zinwe app"
        MEMBER_WEB = "member_web", "Member web"
        REPEAT = "repeat", "Repeat copy"
        LEGACY = "legacy", "Older path"

    class SourceKind(models.TextChoices):
        """v1.7 (TASK-04, P7): what the task was made from."""

        NONE = "", "Nothing"
        CHAT_LINE = "chat_line", "Group or direct chat line"
        ADMIN_LINE = "admin_line", "Admin chat line"
        PAGE = "page", "Web page"
        VOICE = "voice", "Voice"
        SHARE = "share", "Shared from another app"
        NOTE = "note", "Note"  # v1.9 BD9 (specs/v19.md §3.4, §12 row 4): "Make a task" from a note

    class Priority(models.TextChoices):
        NORMAL = "normal", "Normal"
        HIGH = "high", "High"

    class By(models.TextChoices):
        OWNER = "owner", "Owner"
        MEMBER = "member", "Member"

    class Mode(models.TextChoices):
        """v1.4 team tasks: everyone has to finish, or the first one to start takes it."""

        ALL = "all", "Everyone"
        ANY = "any", "Any one of them"

    class Repeat(models.TextChoices):
        NONE = "", "Does not repeat"
        DAY = "day", "Every day"
        WEEK = "week", "Every week"
        MONTH = "month", "Every month"

    # Not open any more: shown under Done (approved) or greyed out (cancelled).
    CLOSED = (Status.APPROVED, Status.CANCELLED)

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="tasks")
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="tasks")
    message = models.OneToOneField(
        Message, null=True, blank=True, on_delete=models.SET_NULL, related_name="task"
    )
    # v1.7: 120 -> 200 (P4: to-dos and voice / link titles are longer). The legacy paths still take 120.
    title = models.CharField(max_length=200)
    note = models.TextField(blank=True, max_length=1000)
    # Kept and written on every save (old clients read it). v1.7 clients read `due_date` + `due_time` (task_service).
    due_at = models.DateTimeField(null=True, blank=True)
    priority = models.CharField(max_length=8, choices=Priority.choices, default=Priority.NORMAL)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.SENT)
    help_note = models.TextField(blank=True, max_length=1000)
    # v1.4 team tasks (brief section 1a). `member` stays the first person, for Zinwe windows older than 1.4. db_default
    # everywhere, so the previous release can still insert tasks while a deploy rolls.
    mode = models.CharField(max_length=4, choices=Mode.choices, default=Mode.ALL, db_default=Mode.ALL)
    in_order = models.BooleanField(default=False, db_default=False)
    repeat = models.CharField(max_length=5, choices=Repeat.choices, blank=True, default="", db_default="")
    next_on = models.DateField(null=True, blank=True)
    # The task this one was copied from by its repeat (a copy is made once, when the owner approves).
    repeat_of = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="repeats")
    # The group chat its card was posted in.
    group = models.ForeignKey(
        "z_chat.Conversation", null=True, blank=True, on_delete=models.SET_NULL, related_name="tasks"
    )
    cantdo_note = models.TextField(blank=True, max_length=1000, default="", db_default="")
    reopen_note = models.TextField(blank=True, max_length=1000, default="", db_default="")
    status_changed_at = models.DateTimeField(default=timezone.now)
    status_changed_by = models.CharField(max_length=8, choices=By.choices, default=By.OWNER)
    nudged_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    # v1.6 (TASK-03): +1 on every save, never down. Clients drop an answer whose rev is not newer than the one they hold.
    rev = models.PositiveIntegerField(default=1, db_default=1)
    # v1.7 (BE-02, contract tasks 4.1; migration 0034). All nullable or db_default, so the v1.6 release can still
    # insert tasks while a deploy rolls; v1.6 rows read as assigned team tasks made through an older path.
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.ASSIGNED, db_default=Kind.ASSIGNED)
    visibility = models.CharField(
        max_length=16, choices=Visibility.choices, default=Visibility.TEAM, db_default=Visibility.TEAM
    )
    created_by = models.CharField(max_length=8, choices=By.choices, default=By.OWNER, db_default=By.OWNER)
    # The member who made a personal task.
    created_by_member = models.ForeignKey(
        Member, null=True, blank=True, on_delete=models.SET_NULL, related_name="tasks_made"
    )
    created_via = models.CharField(max_length=12, choices=Via.choices, default=Via.LEGACY, db_default=Via.LEGACY)
    source_kind = models.CharField(
        max_length=16, choices=SourceKind.choices, blank=True, default="", db_default=""
    )
    source_id = models.BigIntegerField(null=True, blank=True)
    source_url = models.URLField(max_length=2000, blank=True, default="", db_default="")
    # v2.0 (specs/v20.md V8, tasks §6.5 LN6): `source.app` of a task made from a share ("whatsapp", "gallery", ...).
    source_app = models.CharField(max_length=12, blank=True, default="", db_default="")
    # Create idempotency (same client_id from the same creator = the same task); personal tasks keep the Windows to-do
    # id here. Unique per (member, client_id) when set.
    client_id = models.CharField(max_length=64, null=True, blank=True)
    # Last-write-wins clock of the legacy to-do path (the member's clock; every v1.7 write to a personal task moves it).
    client_updated_at = models.DateTimeField(null=True, blank=True)
    # Due in the work zone: the day, and the time (null = any time that day). `due_at` is derived from them.
    due_date = models.DateField(null=True, blank=True)
    due_time = models.TimeField(null=True, blank=True)
    # Personal tasks: soft delete (the row stays as a tombstone for `changed_since` syncs and old agents).
    deleted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-updated_at", "-id"]
        indexes = [
            models.Index(fields=["owner", "status"]),
            models.Index(fields=["member", "status"]),
            models.Index(fields=["owner", "kind", "updated_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["member", "client_id"], condition=models.Q(client_id__isnull=False),
                name="uniq_task_member_client_id",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.title} -> {self.member} ({self.status})"

    def save(self, *args: Any, **kwargs: Any) -> None:
        """
        Every save of an existing task bumps `rev` in the database (F() + 1, so a stale copy can't move it down).
        v1.7 (X-19): a save that writes `due_at` also saves the due pair re-derived from it when an older writer had
        moved `due_at` alone (task_due.heal).
        """
        from .task_due import heal

        update_fields = kwargs.get("update_fields")
        if (update_fields is None or "due_at" in update_fields) and heal(self) and update_fields is not None:
            kwargs["update_fields"] = update_fields = [*update_fields, "due_date", "due_time"]
        if self._state.adding:
            return super().save(*args, **kwargs)
        if update_fields is not None and "rev" not in update_fields:
            kwargs["update_fields"] = [*update_fields, "rev"]
        self.rev = models.F("rev") + 1
        super().save(*args, **kwargs)
        self.rev = type(self).objects.filter(pk=self.pk).values_list("rev", flat=True).first() or 1

    @property
    def is_open(self) -> bool:
        return self.status not in self.CLOSED

    @property
    def is_personal(self) -> bool:
        return self.kind == self.Kind.PERSONAL


class TaskPlacement(models.Model):
    """
    v1.7 (TASK-05, TD6): where one viewer put a task on their day board, for one day. `viewer_member` null = the owner.
    `rank` is a fractional index from [0-9a-z] only, compared as a string in Python (never by the database collation,
    contract tasks 9.4 T1). A placement whose `day` is not today is ignored.
    """

    class Lane(models.TextChoices):
        TODAY = "today", "Today"
        NEXT = "next", "Next"

    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="placements")
    viewer_member = models.ForeignKey(
        Member, null=True, blank=True, on_delete=models.CASCADE, related_name="task_placements"
    )
    lane = models.CharField(max_length=8, choices=Lane.choices)
    rank = models.CharField(max_length=32)
    day = models.DateField()
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task", "viewer_member"], name="uniq_task_placement_member"),
            models.UniqueConstraint(
                fields=["task"], condition=models.Q(viewer_member__isnull=True), name="uniq_task_placement_owner"
            ),
        ]

    def __str__(self) -> str:
        return f"Task {self.task_id} on {self.viewer_member_id or 'owner'}'s {self.lane} ({self.day})"


class TaskRemoval(models.Model):
    """
    v1.7 (DECISIONS L22 b, contract tasks C31): a task left one viewer's set WITHOUT a delete: the hard-deleted repeat
    copy of an undone approve, the people an any-mode take took off, the person a reassign moved it from.
    `GET /api/tasks/?changed_since=` returns these as removal tombstones, so a syncing client drops the task.
    `member` null = the owner. No FK to the task: a hard-deleted repeat copy has no row left. `rev` is above every rev
    that viewer could have held (clients drop a tombstone whose rev is not newer, R2).
    """

    class Reason(models.TextChoices):
        DELETED = "deleted", "Deleted"
        UNASSIGNED = "unassigned", "Taken off by the owner"
        TAKEN = "taken", "Taken by someone else"

    task_id = models.BigIntegerField()
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    member = models.ForeignKey(Member, null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    kind = models.CharField(max_length=8, default="assigned")
    rev = models.PositiveIntegerField()
    reason = models.CharField(max_length=12, choices=Reason.choices)
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=["owner", "member", "at"], name="z_dev_taskremoval_seen")]

    def __str__(self) -> str:
        return f"Task {self.task_id} left {self.member_id or 'owner'} ({self.reason}, rev {self.rev})"


class TaskPerson(models.Model):
    """
    v1.4: one person on a task (every assignee, the legacy `Task.member` included). Their own progress: when they first
    saw it, started and finished their part. `flag` is "help" / "cantdo" while they wait on the owner about it.
    """

    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="people")
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="task_people")
    position = models.PositiveSmallIntegerField(default=0)
    seen_at = models.DateTimeField(null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    done_at = models.DateTimeField(null=True, blank=True)
    flag = models.CharField(max_length=8, blank=True, default="")
    flag_note = models.TextField(blank=True, max_length=1000, default="")

    class Meta:
        ordering = ["position", "id"]
        constraints = [models.UniqueConstraint(fields=["task", "member"], name="uniq_task_person")]

    def __str__(self) -> str:
        return f"{self.member_id} on task {self.task_id}"


class TaskChatRead(models.Model):
    """v1.4: how far someone read a task's chat (member null = the owner), for the unread count."""

    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="chat_reads")
    member = models.ForeignKey(Member, null=True, blank=True, on_delete=models.CASCADE, related_name="task_chat_reads")
    last_read_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["task", "member"], name="uniq_task_chat_read_member"),
            models.UniqueConstraint(
                fields=["task"], condition=models.Q(member__isnull=True), name="uniq_task_chat_read_owner"
            ),
        ]

    def __str__(self) -> str:
        return f"Task {self.task_id} read by {self.member_id or 'owner'}"


class TaskStep(models.Model):
    """One checklist line of a task; the member ticks it in their Zinwe window."""

    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="steps")
    title = models.CharField(max_length=200)
    done = models.BooleanField(default=False)
    position = models.PositiveSmallIntegerField(default=0)
    # v1.4: who ticks it (null = anyone on the task), and who ticked it when.
    owner = models.ForeignKey(Member, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    done_by = models.ForeignKey(Member, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    done_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self) -> str:
        return f"{'[x]' if self.done else '[ ]'} {self.title}"


class TaskActivity(models.Model):
    """What happened to a task, oldest first: who did it (owner/member), the action and an optional note."""

    task = models.ForeignKey(Task, on_delete=models.CASCADE, related_name="activity")
    at = models.DateTimeField(default=timezone.now)
    by = models.CharField(max_length=8, choices=Task.By.choices)
    # v1.4: which person did it (member lines on a team task); null for the owner and older rows.
    member = models.ForeignKey(Member, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    action = models.CharField(max_length=16)
    note = models.TextField(blank=True, max_length=1000)
    # v1.6 (TASK-03, task_undo.py): an undoable action (done, finished, approved, reopened, cancelled) can be undone
    # by the same person until `undo_until` (at + 5 min). `before` / `after` are the state snapshots it changed.
    undo_until = models.DateTimeField(null=True, blank=True)
    undone_at = models.DateTimeField(null=True, blank=True)
    before = models.JSONField(null=True, blank=True)
    after = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["at", "id"]
        indexes = [models.Index(fields=["task", "at"])]
        verbose_name_plural = "task activity"

    def __str__(self) -> str:
        return f"{self.by} {self.action} @ {self.at:%Y-%m-%d %H:%M}"


class MemberTodo(models.Model):
    """
    A member's own to-do from their Zinwe window. The owner can read it but never change it; it follows the member to
    a new PC. `client_id` is the id the Windows app gave it, so a retry is the same row.

    `updated_at` is the member's own change time, not the server's: the last write wins by that time, and a delete wins
    over any edit older than it. Rules: `member_todos.py`.
    """

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        DONE = "done", "Done"

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="member_todos")
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="todos")
    client_id = models.CharField(max_length=64)
    title = models.CharField(max_length=200, blank=True)
    due_date = models.DateField(null=True, blank=True)
    # [{"title": str, "done": bool}], in order.
    steps = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=4, choices=Status.choices, default=Status.OPEN)
    done_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField()
    # Soft delete: the row stays so every PC of the member learns of it, but the owner no longer sees it.
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # v1.7 (TASK-06): the personal task this to-do was moved into (migration 0035 / `move_todos`); null = not moved yet.
    moved_to = models.ForeignKey(
        Task, null=True, blank=True, on_delete=models.SET_NULL, related_name="moved_from_todos"
    )

    class Meta:
        ordering = ["-updated_at", "-id"]
        constraints = [models.UniqueConstraint(fields=["member", "client_id"], name="uniq_member_todo_client_id")]
        indexes = [models.Index(fields=["owner", "member", "-updated_at"])]

    def __str__(self) -> str:
        return f"{self.title} ({self.member}, {self.status})"


class DeviceEvent(models.Model):
    """
    Something the agent saw on a PC (a USB drive plugged in, a rule applied...).

    `client_id` is the uuid the agent generated when it queued the event; it makes
    uploads idempotent, so the agent can safely re-send after a lost response.
    """

    class Severity(models.TextChoices):
        INFO = "info", "Info"
        WARNING = "warning", "Warning"
        CRITICAL = "critical", "Critical"

    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="events")
    client_id = models.UUIDField()
    type = models.CharField(max_length=64)
    severity = models.CharField(max_length=16, choices=Severity.choices, default=Severity.INFO)
    occurred_at = models.DateTimeField()
    received_at = models.DateTimeField(auto_now_add=True)
    data = models.JSONField(default=dict, blank=True)
    # The owner marked this alert as dealt with (or sent the member a message about it).
    handled_at = models.DateTimeField(null=True, blank=True)
    handled_by = models.CharField(max_length=150, blank=True)

    class Meta:
        ordering = ["-occurred_at", "-id"]
        constraints = [
            models.UniqueConstraint(fields=["device", "client_id"], name="uniq_event_per_device")
        ]
        indexes = [models.Index(fields=["device", "occurred_at"])]

    def __str__(self) -> str:
        return f"{self.type} on {self.device_id} at {self.occurred_at:%Y-%m-%d %H:%M}"


class UsageMetric(models.Model):
    """
    One hour-bucketed usage counter for a device, feeding the owner's charts.

    The agent rolls per-hour totals per (category, key) -- e.g. category
    "web.domain" key "youtube.com", or "transfer.usb" key "" -- and uploads them.
    A completed hour is sent once; the still-accumulating current hour is re-sent
    each round with growing values, so an upload REPLACES the row for its
    (device, bucket_start, category, key), it never adds to it.
    """

    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="metrics")
    bucket_start = models.DateTimeField(help_text="Start of the UTC hour this row counts.")
    category = models.CharField(max_length=64)
    key = models.CharField(max_length=255, blank=True)
    count = models.BigIntegerField(default=0)
    bytes = models.BigIntegerField(default=0)
    seconds = models.BigIntegerField(default=0)

    class Meta:
        ordering = ["-bucket_start", "category", "key"]
        constraints = [
            models.UniqueConstraint(
                fields=["device", "bucket_start", "category", "key"],
                name="uniq_metric_per_bucket",
            )
        ]
        indexes = [models.Index(fields=["device", "bucket_start"])]

    def __str__(self) -> str:
        return f"{self.category}/{self.key} @ {self.bucket_start:%Y-%m-%d %H:00} on {self.device_id}"


class WorkLog(models.Model):
    """
    One change in a member's work day, as the owner's Activity page shows it:
    started work, went on a break (with the reason they picked), came back, ended the day.

    Recorded by the heartbeat when the reported work state changes. `at` is when the
    widget says the change happened (`work_changed_at`), else when we heard about it.
    A break shorter than one heartbeat can be missed; the totals on the device stay exact.

    A person's lines are one sequence across all their PCs, so a day that moved between PCs is one day.
    """

    class State(models.TextChoices):
        WORKING = "working", "Started / back to work"
        ON_BREAK = "on_break", "On break"
        ENDED = "ended", "Ended the day"

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="work_logs")
    device = models.ForeignKey(Device, on_delete=models.CASCADE, related_name="work_logs")
    member = models.ForeignKey(
        Member, null=True, blank=True, on_delete=models.SET_NULL, related_name="work_logs"
    )
    state = models.CharField(max_length=16, choices=State.choices)
    previous_state = models.CharField(max_length=16, blank=True)
    at = models.DateTimeField(db_index=True)
    reason = models.CharField(
        max_length=120, blank=True, help_text="Reason the member picked for a break or for logging out."
    )
    note = models.CharField(
        max_length=1000, blank=True, help_text="Message the member added to a break or to logging out."
    )

    class Approval(models.TextChoices):
        PENDING = "pending", "Waiting for you"
        APPROVED = "approved", "Approved"
        DENIED = "denied", "Not approved"

    # Breaks only: the owner approves or denies after the fact (the member is told in their widget).
    approval = models.CharField(max_length=10, choices=Approval.choices, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=280, blank=True)
    # The day moved here from another PC (a "working" line: the dashboard shows "Moved to <this PC>"). No approval,
    # no reason: a move is not a log-out.
    moved_from = models.CharField(
        max_length=255, blank=True, help_text="The PC the work day moved from, on the line that moved it."
    )
    left_off_at = models.DateTimeField(
        null=True, blank=True, help_text="When the old PC was last heard from, if that was well before the move."
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["at", "id"]
        indexes = [models.Index(fields=["owner", "at"])]

    def __str__(self) -> str:
        return f"{self.member or self.device}: {self.state} @ {self.at:%Y-%m-%d %H:%M}"


class WorkAsk(models.Model):
    """
    v2.0 APP-06 (member-api W2, §4.2, Q-M3 A): a member asked from the phone for a break or a log-out. The ask goes to
    the PC that owns the day, which switches state on its next heartbeat (or at once over the live channel) and logs
    the `WorkLog` as today, so approvals and totals never learn about phones. A pending ask older than 10 minutes is
    `expired` (agents older than 2.0 ignore `work_ask`).
    """

    class Kind(models.TextChoices):
        BREAK = "break", "Break"
        LOGOUT = "logout", "Log out"

    class State(models.TextChoices):
        PENDING = "pending", "Waiting for the PC"
        APPLIED = "applied", "Done on the PC"
        EXPIRED = "expired", "The PC didn't switch"
        REFUSED = "refused", "Refused"

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="work_asks")
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="work_asks")
    # The phone / browser session that asked (z_apps.MemberSession id; no FK, so the two apps stay apart).
    session_id = models.UUIDField(null=True, blank=True)
    kind = models.CharField(max_length=8, choices=Kind.choices)
    reason = models.CharField(max_length=120, blank=True, default="")
    note = models.CharField(max_length=1000, blank=True, default="")
    state = models.CharField(max_length=8, choices=State.choices, default=State.PENDING)
    device = models.ForeignKey(Device, null=True, blank=True, on_delete=models.SET_NULL, related_name="work_asks")
    created_at = models.DateTimeField(default=timezone.now)
    applied_at = models.DateTimeField(null=True, blank=True)
    work_log = models.ForeignKey(WorkLog, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["member", "state"])]

    def __str__(self) -> str:
        return f"{self.kind} ask by member {self.member_id} ({self.state})"


def agent_release_upload_to(instance: "AgentRelease", filename: str) -> str:
    return f"agent-releases/{instance.version}/ZinweAgent-{instance.version}.msi"


class AgentRelease(models.Model):
    """
    A Windows agent version the Zinwe team published from the admin app (Releases page).

    Every PC running an older version is offered it on its next heartbeat: it shows an
    "Update now" button and installs it in one click. A `required` release (the default)
    also pauses the member's log in / break / log out until they've updated. The MSI is
    either uploaded here (downloaded by enrolled PCs only, device-authenticated) or hosted
    elsewhere (`download_url`); either way the agent checks `sha256` before installing.
    """

    version = models.CharField(max_length=32, unique=True, help_text="e.g. 0.3.0 - must match the MSI's version.")
    notes = models.TextField(blank=True, help_text="What's new, shown to the member above the Update button.")
    required = models.BooleanField(
        default=True, help_text="Older PCs pause log in / break / log out until they install it."
    )
    is_active = models.BooleanField(default=True, help_text="Withdrawn releases are no longer offered.")
    file = models.FileField(upload_to=agent_release_upload_to, blank=True)
    download_url = models.URLField(blank=True, help_text="Hosted elsewhere instead of uploaded.")
    sha256 = models.CharField(max_length=64)
    size = models.BigIntegerField(null=True, blank=True)
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    published_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-published_at", "-id"]

    def __str__(self) -> str:
        return f"Zinwe Agent {self.version}{' (required)' if self.required else ''}"


class NotificationPrefs(models.Model):
    """
    What the owner wants to hear about in the browser while the dashboard is open (FR-15): new chat replies,
    alerts from a chosen severity up, and break / log-out requests waiting for their OK. One row per owner, made
    on first use; missing = the defaults.
    """

    class AlertLevel(models.TextChoices):
        ALL = "all", "Every alert"
        WARNING = "warning", "Warnings and critical"
        CRITICAL = "critical", "Critical only"
        OFF = "off", "None"

    owner = models.OneToOneField("z_auth.User", on_delete=models.CASCADE, related_name="notification_prefs")
    chat = models.BooleanField(default=True)
    alerts = models.CharField(max_length=10, choices=AlertLevel.choices, default=AlertLevel.WARNING)
    approvals = models.BooleanField(default=True)
    # FR-20: a member asked for help on a task, or marked one done (waiting for the owner's OK).
    tasks = models.BooleanField(default=True, db_default=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"Notifications for {self.owner}"


class PushSubscription(models.Model):
    """
    One browser that gets web push for its owner (z_devices/web_push.py): what pushManager.subscribe() gave it. The
    endpoint is the browser's address at its vendor's push service and is treated as a secret. Deleted when the owner
    turns notifications off there or logs out, and when the push service says it's gone (404 / 410).
    """

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="push_subscriptions")
    endpoint = models.URLField(max_length=1024, unique=True)
    p256dh = models.CharField(max_length=128)
    auth = models.CharField(max_length=64)
    user_agent = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    # When this browser last got a non-critical alert: at most one every 30 minutes (web_push.ALERT_PUSH_EVERY).
    last_alert_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Push for {self.owner_id}: {self.user_agent[:40] or 'a browser'}"


class ReportSchedule(models.Model):
    """
    A report the owner gets by email on a schedule (FR-22): the whole team or one person, for the period that
    just ended (today or yesterday, last week, last month or the last N days), sent around `send_hour` (local time; the
    jobs loop runs hourly). Recipients: the owner, each person their own report, and/or a few other addresses.
    `next_run_at` is when it's next due; the jobs loop (report_schedules.send_due) sends it and moves it on.
    """

    class Frequency(models.TextChoices):
        DAILY = "daily", "Every day"
        WEEKLY = "weekly", "Every week (last Monday to Sunday)"
        MONTHLY = "monthly", "Every month (last month)"
        CUSTOM = "custom", "Every few days (the last N days)"

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="report_schedules")
    # Null = the whole team.
    member = models.ForeignKey(Member, null=True, blank=True, on_delete=models.CASCADE, related_name="report_schedules")
    frequency = models.CharField(max_length=10, choices=Frequency.choices, default=Frequency.WEEKLY)
    weekday = models.PositiveSmallIntegerField(default=0, help_text="Weekly: the day it's sent, 0 = Monday.")
    month_day = models.PositiveSmallIntegerField(default=1, help_text="Monthly: the day of the month it's sent (1-28).")
    every_days = models.PositiveSmallIntegerField(
        default=14, help_text="Custom: sent every N days, covering them (2-90; with a start date 1-90, or 0 = once)."
    )
    # F-09: "Pick dates": the first send day. Without it a custom schedule starts at its next send hour.
    start_date = models.DateField(null=True, blank=True, help_text="Custom: the first day it's sent.")
    send_hour = models.PositiveSmallIntegerField(default=9, help_text="Local hour it's sent (0-23).")

    class Covers(models.TextChoices):
        TODAY = "today", "Today's work"
        YESTERDAY = "yesterday", "Yesterday's work"

    # F-10: a daily report sent in the evening covers that day; one sent in the morning, the day before.
    covers = models.CharField(
        max_length=10, choices=Covers.choices, default=Covers.YESTERDAY,
        help_text="Daily (and a one-off pick-a-date send): the day it covers.",
    )
    send_to_owner = models.BooleanField(default=True)
    send_to_members = models.BooleanField(default=False, help_text="Each person gets their own report, nobody else's.")
    extra_emails = models.JSONField(default=list, blank=True, help_text="Other addresses that get the report (max 5).")
    include_csv = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    next_run_at = models.DateTimeField(null=True, blank=True, db_index=True)
    last_sent_at = models.DateTimeField(null=True, blank=True)
    last_status = models.CharField(max_length=200, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self) -> str:
        who = self.member.name if self.member_id else "team"
        return f"{self.get_frequency_display()} report ({who}) for {self.owner}"


class ReportDelivery(models.Model):
    """One report that went out by email (FR-22): sent from the Reports page or by a schedule. The "Sent" list."""

    class Status(models.TextChoices):
        SENT = "sent", "Sent"
        PARTIAL = "partial", "Some emails failed"
        FAILED = "failed", "Failed"
        SKIPPED = "skipped", "Skipped"

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="report_deliveries")
    schedule = models.ForeignKey(ReportSchedule, null=True, blank=True, on_delete=models.SET_NULL, related_name="deliveries")
    member = models.ForeignKey(Member, null=True, blank=True, on_delete=models.SET_NULL, related_name="report_deliveries")
    period_from = models.DateField()
    period_to = models.DateField()
    recipients = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.SENT)
    detail = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"Report {self.period_from}..{self.period_to} for {self.owner} ({self.status})"


# --- v1.4 rules: work hours, holidays, leave, per-PC protection rules (brief section 1c) ---------------------------


class WorkSchedule(models.Model):
    """
    Work hours and how a day counts, at one scope: the company (every field set, made lazily with the defaults), a
    department (`scope_key` = Member.role) or one PC (`scope_key` = Device id). Department and PC rows hold only their
    own changes: null = inherit. Effective = company <- department <- PC (z_devices.work_rules).
    """

    class Scope(models.TextChoices):
        COMPANY = "company", "Company"
        DEPARTMENT = "department", "Department"
        DEVICE = "device", "One PC"

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="work_schedules")
    scope_kind = models.CharField(max_length=10, choices=Scope.choices, default=Scope.COMPANY)
    scope_key = models.CharField(max_length=32, blank=True, default="")
    days = models.CharField(max_length=7, null=True, blank=True, help_text="Mon..Sun, 1 = working day: 1111110.")
    start = models.CharField(max_length=5, null=True, blank=True, help_text="HH:MM, 24 h.")
    end = models.CharField(max_length=5, null=True, blank=True)
    late_grace_min = models.PositiveSmallIntegerField(null=True, blank=True)
    break_allowed_min = models.PositiveSmallIntegerField(null=True, blank=True)
    break_ok_over_min = models.PositiveSmallIntegerField(null=True, blank=True, help_text="0 = never ask.")
    tell_member_over = models.BooleanField(null=True, blank=True)
    tell_owner_over = models.BooleanField(null=True, blank=True)
    ok_early_end = models.BooleanField(null=True, blank=True)
    full_day_hours = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    half_start_after = models.CharField(max_length=5, null=True, blank=True)
    half_end_before = models.CharField(max_length=5, null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "scope_kind", "scope_key"], name="uniq_work_schedule_scope"),
        ]

    def __str__(self) -> str:
        return f"Work hours ({self.scope_kind}{':' + self.scope_key if self.scope_key else ''}) for {self.owner_id}"


class Holiday(models.Model):
    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="holidays")
    name = models.CharField(max_length=80)
    date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["date", "id"]
        constraints = [models.UniqueConstraint(fields=["owner", "date"], name="uniq_holiday_per_day")]

    def __str__(self) -> str:
        return f"{self.name} ({self.date})"


class Leave(models.Model):
    """A day (or half day) off a member asks for in their Zinwe window; the owner approves it in Needs you."""

    class Status(models.TextChoices):
        REQUESTED = "requested", "Waiting for your OK"
        APPROVED = "approved", "Approved"
        DECLINED = "declined", "Declined"

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="leaves")
    member = models.ForeignKey(Member, on_delete=models.CASCADE, related_name="leaves")
    date = models.DateField()
    half = models.BooleanField(default=False)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.REQUESTED)
    note = models.CharField(max_length=500, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-id"]
        constraints = [models.UniqueConstraint(fields=["member", "date"], name="uniq_leave_per_member_day")]
        indexes = [models.Index(fields=["owner", "status"])]

    def __str__(self) -> str:
        return f"Leave {self.member_id} {self.date} ({self.status})"


class PolicyOverride(models.Model):
    """
    One department's or one PC's own protection rules: only the Policy fields that differ (`data` = {model field:
    value}). The PC gets company <- department <- PC (z_devices.policy_scopes). Any change bumps Policy.version.
    """

    class Scope(models.TextChoices):
        DEPARTMENT = "department", "Department"
        DEVICE = "device", "One PC"

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="policy_overrides")
    scope_kind = models.CharField(max_length=10, choices=Scope.choices)
    scope_key = models.CharField(max_length=32)
    data = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["owner", "scope_kind", "scope_key"], name="uniq_policy_override_scope"),
        ]

    def __str__(self) -> str:
        return f"Rules for {self.scope_kind}:{self.scope_key} ({self.owner_id})"
