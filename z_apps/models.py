"""
Member sign-in records (BE-03, contract `core.md` §4.2, §4.3, §8 row 2).

A member (a `z_devices.Member`, one employee of one company) signs in on a phone or in the member web with an email
code (K2) and gets a `zm_` token. The token itself is shown once; only its SHA-256 is stored here, like the PC token
(`z_devices.models.hash_device_token`). One `MemberSession` row per phone or browser.

`MemberAppAccess` is the owner's per-member switch for the apps (no row = on). It lives here, not on `Member`, so the
member apps need no `z_devices` migration (R7, contracts §13).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

# A session stays valid while it is used at least once in this many days (core §4.2).
IDLE_DAYS = 60
# `last_used_at` is written at most this often (core §4.2), so a busy phone doesn't write on every call.
TOUCH_EVERY = timedelta(minutes=5)


class MemberSession(models.Model):
    """One signed-in phone or browser of one member. Never a `User`: see `z_apps.authentication.MemberPrincipal`."""

    class Via(models.TextChoices):
        CODE = "code", "Email code"
        REVIEW = "review", "Store reviewer code"

    class RevokeReason(models.TextChoices):
        """Why a session ended (core §4.4). Values for `revoke_reason`; not bound as field choices, so a new reason
        never needs a migration."""

        SIGNED_OUT = "signed_out", "Signed out on this device"
        SIGNED_OUT_ALL = "signed_out_all", "Signed out everywhere"
        OWNER_SIGNED_OUT = "owner_signed_out", "Signed out by the owner"
        APP_ACCESS_OFF = "app_access_off", "App access turned off"
        MEMBER_INACTIVE = "member_inactive", "Member removed"
        TOO_MANY = "too_many", "Too many sessions"
        MEMBER_CHANGED = "member_changed", "Member's company or email changed by staff"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    member = models.ForeignKey("z_devices.Member", on_delete=models.CASCADE, related_name="app_sessions")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="member_app_sessions")
    token_hash = models.CharField(max_length=64, unique=True)
    app = models.CharField(max_length=16, blank=True, default="")
    platform = models.CharField(max_length=16, blank=True, default="")
    device_name = models.CharField(max_length=120, blank=True, default="")
    os_version = models.CharField(max_length=64, blank=True, default="")
    app_version = models.CharField(max_length=32, blank=True, default="")
    install_id = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    last_used_at = models.DateTimeField(default=timezone.now)
    last_ip = models.GenericIPAddressField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoke_reason = models.CharField(max_length=24, blank=True, default="")
    signed_in_via = models.CharField(max_length=8, choices=Via.choices, default=Via.CODE)
    # The member notice version this session accepted (core §4.5), like Device.consent_version for PCs.
    consent_version = models.CharField(max_length=20, blank=True, default="")
    consent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-last_used_at"]
        indexes = [models.Index(fields=["member", "revoked_at"])]

    def __str__(self) -> str:
        return f"{self.member_id} · {self.app}/{self.platform} · {self.device_name or self.install_id or self.pk}"

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    def idle_expired(self, now: datetime | None = None) -> bool:
        """Not used for `IDLE_DAYS` days (core §4.2)."""
        used = self.last_used_at or self.created_at
        return used < (now or timezone.now()) - timedelta(days=IDLE_DAYS)


class MemberAppAccess(models.Model):
    """The owner's "app access" switch for one member (core §4.3). No row = on."""

    member = models.OneToOneField(
        "z_devices.Member", primary_key=True, on_delete=models.CASCADE, related_name="app_access_row"
    )
    enabled = models.BooleanField(default=True)
    changed_at = models.DateTimeField(default=timezone.now)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        verbose_name = "member app access"
        verbose_name_plural = "member app access"

    def __str__(self) -> str:
        return f"{self.member_id}: {'on' if self.enabled else 'off'}"


class MemberPick(models.Model):
    """
    One email that belongs to several companies (core §4.1 step 2b, F-04): `verify` answers `{choose, pick_token}` and
    the app sends the chosen `member_id` back with the token. A DB row, not a signed value, because prod runs 2 API
    workers with per-process caches. **Single use** (`used_at` is set with a conditional UPDATE), bound to the email
    and to the member ids that verify found. Rows older than a day are deleted by `run_jobs` (core §8).
    """

    PICK_TTL = timedelta(minutes=5)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    email = models.EmailField()
    member_ids = models.JSONField(default=list)
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        verbose_name = "member company pick"

    def __str__(self) -> str:
        return f"{self.email} · {len(self.member_ids or [])} companies"


# Revokes that say the member's state, not the session's: the session check answers these with the state's own code
# while that state lasts (`app_access_off`, `member_inactive`, core §4.4 rows 4, 5); every other revoked session gets
# the flat `session_revoked` first, so an old token learns nothing about the member or the company.
STATE_REVOKE_REASONS = frozenset({MemberSession.RevokeReason.APP_ACCESS_OFF, MemberSession.RevokeReason.MEMBER_INACTIVE})


def app_access_on(member_id: int) -> bool:
    """The member's app access (no row = on)."""
    enabled = MemberAppAccess.objects.filter(member_id=member_id).values_list("enabled", flat=True).first()
    return True if enabled is None else bool(enabled)


# --- BE-04 phone push (core §5, §8 row 2) ---------------------------------------------------------------------------


class PushDevice(models.Model):
    """
    One phone app install that gets Firebase pushes (core §5.1): the Zinwe app of a member (a `MemberSession`) or the
    Zinwe Business app of an owner (their `Token`). Upserted by (`app`, `install_id`); every upsert re-binds the row
    to the caller (X-04), so a row never keeps another person's subject. The FCM token is a secret address: never
    logged, never shown.
    """

    class App(models.TextChoices):
        ZINWE = "zinwe", "Zinwe (members)"
        ZINWE_BUSINESS = "zinwe_business", "Zinwe Business (owners)"

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="push_devices")
    # `o<owner id>` or `m<member id>` (the live subject of the same person, core §3.2).
    subject = models.CharField(max_length=24, db_index=True)
    member = models.ForeignKey("z_devices.Member", null=True, blank=True, on_delete=models.CASCADE,
                               related_name="push_devices")
    session = models.ForeignKey(MemberSession, null=True, blank=True, on_delete=models.CASCADE,
                                related_name="push_devices")
    # The owner for a Business app row (revoke paths 8–10 delete by it); null for a member row.
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE,
                             related_name="+")
    app = models.CharField(max_length=16, choices=App.choices)
    platform = models.CharField(max_length=16, blank=True, default="android")
    install_id = models.CharField(max_length=64)
    fcm_token = models.TextField(unique=True)
    app_version = models.CharField(max_length=32, blank=True, default="")
    locale = models.CharField(max_length=16, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)
    last_success_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["app", "install_id"], name="uniq_push_device_install")]

    def __str__(self) -> str:
        return f"{self.app} · {self.subject} · {self.install_id}"


class PushPrefs(models.Model):
    """
    Phone push settings (core §5.1 `PushSettings`): one row per member (`member`), or one per owner (`owner`, member
    null). Owners' kinds live in `z_devices.NotificationPrefs` (one set of switches for browser and phone), so an
    owner row only keeps quiet hours and preview. No row = the defaults.
    """

    class Quiet(models.TextChoices):
        WORK_HOURS = "work_hours", "Outside work hours"
        CUSTOM = "custom", "Between two times"
        OFF = "off", "Never quiet"

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.CASCADE,
                              related_name="+")
    member = models.OneToOneField("z_devices.Member", null=True, blank=True, on_delete=models.CASCADE,
                                  related_name="push_prefs")
    kinds = models.JSONField(default=dict, blank=True)
    quiet_mode = models.CharField(max_length=12, choices=Quiet.choices, default=Quiet.WORK_HOURS)
    quiet_start = models.CharField(max_length=5, default="20:00")
    quiet_end = models.CharField(max_length=5, default="08:00")
    preview = models.BooleanField(default=True)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name_plural = "push prefs"
        constraints = [
            models.UniqueConstraint(fields=["owner"], condition=models.Q(member__isnull=True),
                                    name="uniq_push_prefs_owner"),
            models.CheckConstraint(
                condition=(models.Q(owner__isnull=False, member__isnull=True)
                           | models.Q(owner__isnull=True, member__isnull=False)),
                name="push_prefs_owner_xor_member",
            ),
        ]

    def __str__(self) -> str:
        return f"Push prefs for {'member ' + str(self.member_id) if self.member_id else 'owner ' + str(self.owner_id)}"


class PushSent(models.Model):
    """
    A push that must go once only (core §5.6 due reminders, key `due-day-<member>-<date>` / `due-<task>-<member>-<date>`)
    or at most once per window (an owner's non-critical phone alerts, key `alert-o<owner>`, like web push's 30-minute
    pace). Inserting the key is the claim, so two API workers never both send. Rows older than 7 days are deleted by
    `run_jobs`.
    """

    key = models.CharField(max_length=64, unique=True)
    sent_at = models.DateTimeField(default=timezone.now, db_index=True)

    def __str__(self) -> str:
        return f"{self.key} at {self.sent_at:%Y-%m-%d %H:%M}"


# --- BE-07 minimum app version (core §6, §8 row 2) ------------------------------------------------------------------


class AppVersionRule(models.Model):
    """
    The minimum and latest version of one app on one platform (core §6). An app call whose `X-Zinwe-App` version is
    below `min_version` gets 426 `update_required`. Windows keeps its own mechanism (`AgentRelease.required`): no
    `windows` row is ever enforced or accepted here. Edited by staff in the admin console (`/api/admin/app-versions/`).
    """

    app = models.CharField(max_length=24)
    platform = models.CharField(max_length=16)
    min_version = models.CharField(max_length=32, blank=True, default="")
    latest_version = models.CharField(max_length=32, blank=True, default="")
    store_url = models.URLField(max_length=300, blank=True, default="")
    message = models.CharField(max_length=200, blank=True, default="")
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["app", "platform"]
        constraints = [models.UniqueConstraint(fields=["app", "platform"], name="uniq_app_version_rule")]

    def __str__(self) -> str:
        return f"{self.app}/{self.platform} ≥ {self.min_version or 'any'}"


# --- core C49: chat line POSTs de-duplicated by `client_ref` -------------------------------------------------------


class ChatClientRef(models.Model):
    """
    One chat line a sender POSTed with a `client_ref` (core C49, DECISIONS L77(4)): a repeat of the same
    `client_ref` by the same sender to the same place within `z_apps.client_ref.WINDOW` (10 minutes) answers the line
    already made and makes nothing new. `sender` = `o<owner id>` | `m<member id>` (a member's PC, phone and member web
    are one sender); `scope` = `c<conversation id>` (team chat) | `a<member id>` (the admin chat with that member).
    `line_id` = the `z_chat.ChatMessage` (scope `c…`) or `z_devices.Message` (scope `a…`) it made. The row is the
    claim: inserting it first (unique key) means two racing repeats never both make a line. Rows past the window are
    deleted when that sender posts again and by `run_jobs`. `client_ref` is never shown to anyone.
    """

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    sender = models.CharField(max_length=16)
    scope = models.CharField(max_length=16)
    client_ref = models.CharField(max_length=64)
    line_id = models.BigIntegerField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["sender", "scope", "client_ref"], name="uniq_chat_client_ref")]
        indexes = [models.Index(fields=["sender", "created_at"], name="chat_client_ref_sender_at")]

    def __str__(self) -> str:
        return f"{self.sender} {self.scope} {self.client_ref}"
