"""
v1.8 Google Drive data (v18 §3.1). None of these is registered in the Django admin: they hold encrypted Google
tokens, the owner's Google email and Drive ids, which staff never see (v18 §2 rule 4, §3.13).
"""
from __future__ import annotations

from django.conf import settings
from django.db import models
from django.utils import timezone

MODES = ("pc", "drive", "ask")
KINDS = ("image", "video", "audio", "document", "file")
MAX_RULES = 10


def default_rules() -> list[dict]:
    """The rules a company starts with (owner Q5): videos over 100 MB stay on the PC; the mode says the rest."""
    return [{"kinds": ["video"], "over_mb": 100, "then": "pc"}]


class DriveConnection(models.Model):
    """One per company (= per owner account). No row = `never` connected."""

    class State(models.TextChoices):
        CONNECTED = "connected", "Connected"
        BROKEN = "broken", "Broken (Google refused the refresh)"
        DISCONNECTED = "disconnected", "Disconnected"

    owner = models.OneToOneField(
        settings.AUTH_USER_MODEL, primary_key=True, on_delete=models.CASCADE, related_name="drive_connection"
    )
    state = models.CharField(max_length=12, choices=State.choices, default=State.CONNECTED)
    # From the ID token: spots "the same Google account" on a reconnect (files keep `drive_sub`).
    google_sub = models.CharField(max_length=64, blank=True, default="")
    google_email = models.CharField(max_length=254, blank=True, default="")  # shown to the owner only
    scopes = models.CharField(max_length=300, blank=True, default="")
    # AES-GCM blobs (z_drive.crypto). Emptied on disconnect.
    refresh_token_enc = models.BinaryField(blank=True, default=b"")
    access_token_enc = models.BinaryField(null=True, blank=True)
    access_expires_at = models.DateTimeField(null=True, blank=True)
    key_id = models.CharField(max_length=16, blank=True, default="")  # the key that wrote the blobs
    root_folder_id = models.CharField(max_length=128, blank=True, default="")
    chat_folder_id = models.CharField(max_length=128, blank=True, default="")
    task_folder_id = models.CharField(max_length=128, blank=True, default="")
    connected_at = models.DateTimeField(null=True, blank=True)
    connected_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    last_ok_at = models.DateTimeField(null=True, blank=True)
    last_error_code = models.CharField(max_length=40, blank=True, default="")
    last_error_at = models.DateTimeField(null=True, blank=True)
    broken_mailed_at = models.DateTimeField(null=True, blank=True)  # one email per break
    disconnected_at = models.DateTimeField(null=True, blank=True)
    # The Google account connected before this one, when the owner switched accounts (v18 §3.3 "another google_sub"):
    # its files can't be opened until it connects again; the Storage page names its email (§3.9.1 `unreachable`).
    previous_sub = models.CharField(max_length=64, blank=True, default="")
    previous_email = models.CharField(max_length=254, blank=True, default="")
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:  # no email: this can end up in a log
        return f"Drive connection of owner {self.owner_id} ({self.state})"


class DriveGrant(models.Model):
    """One OAuth attempt (v18 §3.3). `state` and the pending id are stored hashed; rows live at most a day."""

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    state_hash = models.CharField(max_length=64, unique=True)
    verifier_enc = models.BinaryField(blank=True, default=b"")  # PKCE verifier, emptied once the code is swapped
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    state_used_at = models.DateTimeField(null=True, blank=True)
    pending_hash = models.CharField(max_length=64, unique=True, null=True, blank=True)
    pending_refresh_enc = models.BinaryField(null=True, blank=True)
    pending_access_enc = models.BinaryField(null=True, blank=True)
    pending_access_expires_at = models.DateTimeField(null=True, blank=True)
    pending_sub = models.CharField(max_length=64, blank=True, default="")
    pending_email = models.CharField(max_length=254, blank=True, default="")
    pending_scopes = models.CharField(max_length=300, blank=True, default="")
    pending_expires_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Drive grant {self.pk} of owner {self.owner_id}"


class DriveRules(models.Model):
    """Where new files go (FILE-02, v18 §3.5): `mode` plus up to 10 rows, the first match wins."""

    owner = models.OneToOneField(
        settings.AUTH_USER_MODEL, primary_key=True, on_delete=models.CASCADE, related_name="drive_rules"
    )
    mode = models.CharField(max_length=6, default="drive")
    rules = models.JSONField(default=default_rules)
    version = models.PositiveIntegerField(default=1)  # +1 on every change (clients cache by it)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    def __str__(self) -> str:
        return f"Drive rules of owner {self.owner_id} (v{self.version})"
