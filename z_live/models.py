"""
The live channel's outbox and per-company switch (contract `core.md` §3.14, §7.1, §8 row 1).

`LiveEvent` is one row per recipient of one change, written **inside** the transaction that saved the change
(`z_live.publish.emit`). The live process (`z_live.app`) reads new rows on a NOTIFY (PostgreSQL) or every 0.5 s
(SQLite) and writes them to the open sockets; a phone that was asleep reads the rows it missed (kept 48 h).
"""
from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone


class LiveEvent(models.Model):
    """One event for one subject (`o<owner id>` or `m<member id>`, core §3.2)."""

    id = models.BigAutoField(primary_key=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    recipient = models.CharField(max_length=24)
    type = models.CharField(max_length=40)
    # What the row is about (`chat:5531`, `admin:501`, `task:812`, `conv:12`), so a delete scrub finds earlier rows
    # without a JSON lookup (core §3.14, F-13, X-03).
    ref = models.CharField(max_length=32, blank=True, default="", db_index=True)
    data = models.JSONField(null=True, blank=True)
    # `data` cut to the id keys (more than 200 recipients, or over 16 KB for this one): the client reloads (R5).
    fetch = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        indexes = [models.Index(fields=["recipient", "id"], name="z_live_recipient_id")]

    def __str__(self) -> str:
        # Never the payload (it can hold message text).
        return f"{self.type} #{self.pk} -> {self.recipient}"


class LiveSwitch(models.Model):
    """Staff's per-company switch (core §7.1). No row = `default` (env `ZINWE_LIVE_DEFAULT`)."""

    class Mode(models.TextChoices):
        DEFAULT = "default", "Default (server setting)"
        ON = "on", "On"
        OFF = "off", "Off"

    owner = models.OneToOneField(
        settings.AUTH_USER_MODEL, primary_key=True, on_delete=models.CASCADE, related_name="live_switch"
    )
    mode = models.CharField(max_length=8, choices=Mode.choices, default=Mode.DEFAULT)
    changed_at = models.DateTimeField(default=timezone.now)
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        verbose_name = "live switch"
        verbose_name_plural = "live switches"

    def __str__(self) -> str:
        return f"{self.owner_id}: {self.mode}"
