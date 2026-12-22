"""
v1.9 Notes and Secret cards (specs/v19.md §3.1, §4.2, §4.5, §5, §6; NOTE-01…05, BE-08).

One `Note` row per note, kind-specific parts in side tables. Note text is plain text (no client renders HTML or
Markdown). A Secret card is a note with `kind = secret`: its values live only encrypted in `SecretCard.blob`
(z_notes/crypto.py, envelope encryption: a per-company data key wrapped by a key kept outside the database).

Nothing here is registered in Django admin: staff never read notes, Secret cards, keys or reveal logs (§2, §4.8).
`__str__` never shows a title, body or value.
"""
from __future__ import annotations

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


class Note(models.Model):
    class Kind(models.TextChoices):
        TEXT = "text", "Text"
        CHECKLIST = "checklist", "Checklist"
        LINK = "link", "Link"
        SECRET = "secret", "Secret card"
        INK = "ink", "Drawing"

    class Share(models.TextChoices):
        PRIVATE = "private", "Only me"
        PEOPLE = "people", "Named people"
        TEAM = "team", "Whole team"

    class By(models.TextChoices):
        OWNER = "owner", "Owner"
        MEMBER = "member", "Member"

    class Via(models.TextChoices):
        DASHBOARD = "dashboard", "Dashboard"
        MEMBER_WEB = "member_web", "Member web"
        WINDOWS = "windows", "Windows app"
        ANDROID = "android", "Android app"
        BUSINESS = "business", "Business app"
        EXTENSION = "extension", "Chrome extension"
        VOICE = "voice", "Voice"

    id = models.BigAutoField(primary_key=True)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    kind = models.CharField(max_length=10, choices=Kind.choices)
    title = models.CharField(max_length=200, blank=True, default="")
    body = models.TextField(blank=True, default="")
    share_mode = models.CharField(max_length=8, choices=Share.choices, default=Share.PRIVATE)
    share_owner = models.BooleanField(default=False)
    can_edit = models.BooleanField(default=False)
    created_by_kind = models.CharField(max_length=8, choices=By.choices)
    created_by_member = models.ForeignKey(
        "z_devices.Member", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_via = models.CharField(max_length=16, choices=Via.choices)
    source = models.JSONField(null=True, blank=True)
    link_url = models.CharField(max_length=2000, blank=True, default="")
    link_title = models.CharField(max_length=300, blank=True, default="")
    link_site = models.CharField(max_length=200, blank=True, default="")
    link_icon = models.BinaryField(null=True, blank=True)  # <= 8 KB PNG, re-encoded by the server
    # Lower-cased title + body + items + link title/url/site; for a Secret card the title only (never a value).
    search_text = models.TextField(blank=True, default="")
    client_id = models.CharField(max_length=64, blank=True, default="")
    rev = models.PositiveIntegerField(default=1)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=["owner", "updated_at"], name="z_notes_owner_updated")]
        constraints = [
            # Two partial constraints (§3.1): one over a nullable member would let PostgreSQL keep duplicate owner rows.
            models.UniqueConstraint(
                fields=["owner", "client_id"], name="z_notes_owner_client_id",
                condition=Q(created_by_member__isnull=True) & ~Q(client_id=""),
            ),
            models.UniqueConstraint(
                fields=["created_by_member", "client_id"], name="z_notes_member_client_id",
                condition=Q(created_by_member__isnull=False) & ~Q(client_id=""),
            ),
        ]

    def __str__(self) -> str:
        return f"note #{self.pk} ({self.kind})"


class NoteItem(models.Model):
    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name="items")
    text = models.CharField(max_length=500)
    done = models.BooleanField(default=False)
    done_by_kind = models.CharField(max_length=8, blank=True, default="")
    done_by_member = models.ForeignKey(
        "z_devices.Member", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    done_at = models.DateTimeField(null=True, blank=True)
    position = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["position", "id"]

    def __str__(self) -> str:
        return f"item #{self.pk} of note #{self.note_id}"


class NoteShare(models.Model):
    """A named member a `people` note is shared with (unused for `private` / `team`)."""

    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name="shares")
    member = models.ForeignKey("z_devices.Member", on_delete=models.CASCADE, related_name="+")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["note", "member"], name="z_notes_share_once")]


class NoteUserState(models.Model):
    """Per-person state (§3.1 V4): pinned is per viewer, never per note."""

    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name="states")
    subject = models.CharField(max_length=24)  # o<owner id> / m<member id> (core §3.2)
    pinned = models.BooleanField(default=False)
    updated_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["note", "subject"], name="z_notes_state_once")]


class NoteRemoval(models.Model):
    """
    A note left a viewer's set without being deleted (unshared, or the viewer's share was taken away): the
    `changed_since` tombstone for that viewer (same idea as tasks' `TaskRemoval`, DECISIONS L22 b). Deleted notes are
    their own tombstones (`Note.deleted_at`). Kept as long as note tombstones (services.TOMBSTONE_KEEP).
    """

    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name="removals")
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    subject = models.CharField(max_length=24)
    rev = models.PositiveIntegerField()
    reason = models.CharField(max_length=12)
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [models.Index(fields=["subject", "at"], name="z_notes_removal_subject_at")]


class NoteMemberOff(models.Model):
    """
    When notes saw a member of this company switched off, or moved to another company (§3.3, Lead default Q3): the
    start of the 30-day keep for their private notes and private Secret cards. Written by the hourly job for anyone
    with private notes it finds gone (so the keep is 30 days plus at most one job interval); removed by the job when
    they are back (re-activated, or moved back), which keeps every note. After 30 days the job deletes and wipes
    those notes. No signal on Member: nothing outside z_notes changes, and old-state migration tests stay untouched.
    """

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    member = models.ForeignKey("z_devices.Member", on_delete=models.CASCADE, related_name="+")
    since = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "member"], name="z_notes_member_off_once")]

    def __str__(self) -> str:
        return f"member {self.member_id} off in company {self.owner_id}"


class NoteInk(models.Model):
    """A drawing (§5): stroke JSON v1 + a <= 40 KB preview, always kept; the PNG file is optional."""

    note = models.OneToOneField(Note, primary_key=True, on_delete=models.CASCADE, related_name="ink")
    w = models.PositiveIntegerField()
    h = models.PositiveIntegerField()
    strokes = models.JSONField()
    thumb = models.BinaryField()
    png_file = models.ForeignKey("z_chat.ChatFile", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="+")
    updated_at = models.DateTimeField(default=timezone.now)


class NoteFile(models.Model):
    """A file in a note (§6): the link lives here, so z_chat needs no migration."""

    note = models.ForeignKey(Note, on_delete=models.CASCADE, related_name="files")
    file = models.ForeignKey("z_chat.ChatFile", on_delete=models.CASCADE, related_name="+")
    added_by_kind = models.CharField(max_length=8)
    added_by_member = models.ForeignKey(
        "z_devices.Member", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    added_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["note", "file"], name="z_notes_file_once")]


class CompanyKey(models.Model):
    """
    A company's data key (DEK), stored only wrapped by a key-encryption key from the keys file (§4.2):
    `wrapped = 0x01 ‖ nonce(12) ‖ AESGCM(KEK).encrypt(nonce, DEK, "zinwe.dek.v1|<owner>|<version>|<kek_id>")`.
    A retired version keeps its row (cards wiped on it still point at it) with `wrapped` emptied.
    """

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    version = models.PositiveIntegerField()
    kek_id = models.CharField(max_length=8)
    wrapped = models.BinaryField()
    created_at = models.DateTimeField(default=timezone.now)
    retired_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["owner", "version"], name="z_notes_company_key_version")]

    def __str__(self) -> str:
        return f"company key {self.owner_id} v{self.version} ({self.kek_id})"


class SecretCard(models.Model):
    """
    The encrypted part of a Secret card note (§4.1, §4.2): `blob = 0x01 ‖ nonce(12) ‖ AESGCM(DEK).encrypt(nonce,
    json, "zinwe.sc.v1|<owner>|<note>|<dek version>")`. Plain columns: `hint` (a card's last 4 digits) and `site`
    (a login URL's host). `blob` is null once wiped (deleted, expired, viewed once).
    """

    class Type(models.TextChoices):
        LOGIN = "login", "Login"
        PASSWORD = "password", "Password"
        KEY = "key", "Key"
        CARD = "card", "Card"

    note = models.OneToOneField(Note, primary_key=True, on_delete=models.CASCADE, related_name="secret")
    type = models.CharField(max_length=8, choices=Type.choices)
    blob = models.BinaryField(null=True, blank=True)
    # RESTRICT (the spec's PROTECT, but one an account delete can cascade through): a key a card still points at can't
    # be deleted on its own; deleting the account removes both (crypto-shredding, §4.4).
    dek = models.ForeignKey(CompanyKey, on_delete=models.RESTRICT, related_name="+")
    hint = models.CharField(max_length=4, blank=True, default="")
    site = models.CharField(max_length=200, blank=True, default="")
    expires_at = models.DateTimeField(null=True, blank=True)
    after_view = models.BooleanField(default=False)
    first_view_at = models.DateTimeField(null=True, blank=True)
    wiped_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(default=timezone.now)

    def __str__(self) -> str:
        return f"secret card of note #{self.note_id}"


class SecretReveal(models.Model):
    """One reveal (show or copy) of a Secret card, written in the same transaction as the decrypt (§4.5). No IP."""

    class Purpose(models.TextChoices):
        SHOW = "show", "Show"
        COPY = "copy", "Copy"

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    note = models.ForeignKey(Note, null=True, blank=True, on_delete=models.SET_NULL, related_name="reveals")
    label = models.CharField(max_length=200, blank=True, default="")  # the card's title when it was revealed
    actor_kind = models.CharField(max_length=8)
    member = models.ForeignKey("z_devices.Member", null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    app = models.CharField(max_length=16, blank=True, default="")
    device_name = models.CharField(max_length=80, blank=True, default="")
    purpose = models.CharField(max_length=8, choices=Purpose.choices)
    field = models.CharField(max_length=16, blank=True, default="")
    unlock = models.CharField(max_length=16, blank=True, default="")
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        indexes = [
            models.Index(fields=["note", "at"], name="z_notes_reveal_note_at"),
            models.Index(fields=["at"], name="z_notes_reveal_at"),
        ]

    def __str__(self) -> str:
        return f"reveal #{self.pk} of note #{self.note_id}"
