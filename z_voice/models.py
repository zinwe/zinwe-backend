"""
The AI minutes ledger (specs/v19.md §8.4, §8.5, §11). Counts and codes only: no audio, no transcript, no command text
is ever stored here (§8.6, S9).
"""
from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone


class AiUsageMonth(models.Model):
    """
    One company's AI voice use in one calendar month of its work time zone (`month` = the 1st). `used_s` moves under
    this row's lock (`ledger.reserve` / `ledger.settle`); `extra_s` is staff's grant on top of the plan's minutes.
    """

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_usage_months")
    month = models.DateField()
    used_s = models.PositiveIntegerField(default=0)
    extra_s = models.PositiveIntegerField(default=0)
    # Staff's last extra grant (§11: "logged with who"); the analytics event `admin.ai_voice_extra` keeps the history.
    extra_note = models.CharField(max_length=200, blank=True, default="")
    extra_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="+")
    extra_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "month"], name="z_voice_one_row_per_month")]
        indexes = [models.Index(fields=["month"])]

    def __str__(self) -> str:
        return f"{self.owner_id} · {self.month:%Y-%m} · {self.used_s}s"


class AiUsageEvent(models.Model):
    """One AI voice call (transcribe or an AI command read): who, how many seconds, how it went. Kept 13 months."""

    class Kind(models.TextChoices):
        TRANSCRIBE = "transcribe", "Voice to text"
        COMMAND = "command", "Voice command"

    class Status(models.TextChoices):
        OK = "ok", "OK"
        FAILED = "failed", "Failed"
        REFUSED = "refused", "Refused"
        # Wave 9 finding 13: the hold `ledger.reserve` writes before the provider call; `settle` turns it into ok /
        # failed, or `ledger.release_stale` into failed / "abandoned" when the call never finished.
        PENDING = "pending", "In progress"

    class ActorKind(models.TextChoices):
        OWNER = "owner", "Owner"
        MEMBER = "member", "Member session"
        DEVICE = "device", "PC"

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_usage_events")
    month = models.DateField()
    actor_kind = models.CharField(max_length=8, choices=ActorKind.choices)
    member = models.ForeignKey("z_devices.Member", on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="ai_usage_events")
    kind = models.CharField(max_length=12, choices=Kind.choices)
    seconds = models.PositiveIntegerField(default=0)
    provider = models.CharField(max_length=16, blank=True, default="")
    status = models.CharField(max_length=8, choices=Status.choices)
    # A short machine code for a failed call ("deadline", "http_503" …), for the staff health card. Never text.
    error = models.CharField(max_length=24, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=["owner", "month"]), models.Index(fields=["created_at"])]

    def __str__(self) -> str:
        return f"{self.owner_id} · {self.kind} · {self.status} · {self.seconds}s"


class AiVoiceSettings(models.Model):
    """The owner's switch "AI voice for members" (§8.5; Q21: on by default). No row = on."""

    owner = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True,
                                 related_name="ai_voice_settings")
    members_enabled = models.BooleanField(default=True)
    updated_at = models.DateTimeField(default=timezone.now)

    def __str__(self) -> str:
        return f"{self.owner_id} · members {'on' if self.members_enabled else 'off'}"


class UsageNotice(models.Model):
    """
    v2.0 PLAN-02 (specs/v20.md V16): one "AI minutes" email to the owner per calendar month (`period` "2026-12", the
    company's work time zone) and level (`near` from 80 %, `used_up` at 100 %), sent by the hourly `run_jobs`. The row
    is the claim: it is committed BEFORE the email is sent (`usage._claim`), so the unique key stops a second run from
    sending again; a send that fails after the claim is not retried by this job (the `notify` retry policy covers
    it). Kept next to the ledger (the v1.9 build moved the spec's `z_auth.AiVoiceUse` into z_voice too).
    """

    class Level(models.TextChoices):
        NEAR = "near", "80 % used"
        USED_UP = "used_up", "All used"

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_usage_notices")
    period = models.CharField(max_length=7)
    level = models.CharField(max_length=8, choices=Level.choices)
    sent_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "period", "level"], name="z_voice_one_notice")]

    def __str__(self) -> str:
        return f"{self.owner_id} · {self.period} · {self.level}"
