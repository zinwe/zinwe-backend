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
