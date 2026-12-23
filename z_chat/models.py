"""
v1.4 team chat (brief §1b): groups and direct chats between members.

Privacy (owner decision, FINAL): the owner / admin can NEVER read a `direct` conversation: no owner endpoint returns
one, and the Django admin shows no direct message at all. The owner is in every group (not a ConversationMember row:
the owner's own read / pin / mute state lives on the Conversation). A member may start a direct chat only with someone
they share a group with, and only while the owner's `allow_member_dm` is on. Rules: z_chat.services.
"""
from __future__ import annotations

import uuid

from django.db import models
from django.db.models import Q
from django.utils import timezone


class Conversation(models.Model):
    class Kind(models.TextChoices):
        GROUP = "group", "Group"
        DIRECT = "direct", "Direct"

    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="chat_conversations")
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.GROUP)
    name = models.CharField(max_length=60, blank=True)
    # A picture key or an SVG path from the dashboard's group picture set ("" = initials).
    icon = models.CharField(max_length=400, blank=True)
    # Only the owner posts (news and notices).
    announce = models.BooleanField(default=False)
    # Directs only: "<lower member id>:<higher member id>", so a pair has one direct chat.
    direct_key = models.CharField(max_length=40, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    last_message_at = models.DateTimeField(null=True, blank=True)
    # The owner's own view of a group (the owner is in every group).
    owner_last_read_at = models.DateTimeField(null=True, blank=True)
    owner_pinned = models.BooleanField(default=False)
    owner_muted = models.BooleanField(default=False)

    class Meta:
        ordering = ["-last_message_at", "-id"]
        indexes = [models.Index(fields=["owner", "kind"])]
        constraints = [
            models.UniqueConstraint(
                fields=["owner", "direct_key"], condition=Q(kind="direct"), name="uniq_direct_pair_per_owner"
            ),
        ]

    def __str__(self) -> str:
        # Never the body of anything; for a direct chat not even who talks (only that it is one).
        return f"{self.name} (group {self.pk})" if self.kind == self.Kind.GROUP else f"Direct chat {self.pk}"


class ConversationMember(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="people")
    member = models.ForeignKey("z_devices.Member", on_delete=models.CASCADE, related_name="chat_memberships")
    joined_at = models.DateTimeField(default=timezone.now)
    # Removed from the group (or switched off): they keep what was said before, read-only.
    left_at = models.DateTimeField(null=True, blank=True)
    last_read_at = models.DateTimeField(null=True, blank=True)
    muted = models.BooleanField(default=False)
    pinned = models.BooleanField(default=False)

    class Meta:
        ordering = ["joined_at", "id"]
        constraints = [models.UniqueConstraint(fields=["conversation", "member"], name="uniq_conversation_member")]
        indexes = [models.Index(fields=["member", "left_at"])]

    def __str__(self) -> str:
        return f"Member {self.member_id} in conversation {self.conversation_id}"


class ChatMessage(models.Model):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="messages")
    # Null = the owner / admin.
    sender_member = models.ForeignKey(
        "z_devices.Member", null=True, blank=True, on_delete=models.SET_NULL, related_name="chat_messages"
    )
    body = models.TextField(blank=True, max_length=4000)
    reply_to = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="replies")
    # A task card line (z_devices.Task).
    task = models.ForeignKey("z_devices.Task", null=True, blank=True, on_delete=models.SET_NULL, related_name="chat_cards")
    # A line Zinwe writes ("You added Karan."), not a person.
    system = models.BooleanField(default=False)
    edited_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    # v2.0 WA-01 (specs/v20.md V8, core §3.7 G4): "from WhatsApp" label; only a label, nothing about WhatsApp is kept.
    via = models.CharField(max_length=12, blank=True, default="", db_default="")
    # v2.0 (core C49, specs/v20.md V8): the sender's own id for its optimistic bubble, so a retry within 10 minutes
    # answers the line already made. Never shown to anyone but the sender (echoed on its POST answer only).
    client_ref = models.CharField(max_length=64, null=True, blank=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(fields=["conversation", "created_at"]),
            models.Index(fields=["conversation", "client_ref"], name="chatmsg_conv_client_ref",
                         condition=models.Q(client_ref__isnull=False)),
        ]

    def __str__(self) -> str:
        return f"Line {self.pk} in conversation {self.conversation_id}"


class ChatReport(models.Model):
    """A member reported a line (or a whole chat) to the owner. Only the reported part reaches the owner."""

    # Null once the owner deleted the group: the report stays, with the chat's kind and name kept below.
    conversation = models.ForeignKey(Conversation, null=True, blank=True, on_delete=models.SET_NULL, related_name="reports")
    conversation_kind = models.CharField(max_length=8, blank=True, default="")
    conversation_name = models.CharField(max_length=60, blank=True, default="")
    message = models.ForeignKey(ChatMessage, null=True, blank=True, on_delete=models.SET_NULL, related_name="reports")
    reporter = models.ForeignKey("z_devices.Member", on_delete=models.CASCADE, related_name="chat_reports")
    note = models.TextField(blank=True, max_length=1000)
    # What the reported line said when it was reported (the member chose to share it), and who wrote it.
    message_body = models.TextField(blank=True, max_length=4000)
    message_by = models.CharField(max_length=150, blank=True)
    message_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    handled_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self) -> str:
        return f"Report {self.pk} ({'handled' if self.handled_at else 'new'})"


class ChatSettings(models.Model):
    owner = models.OneToOneField("z_auth.User", on_delete=models.CASCADE, related_name="chat_settings")
    # Members may start direct chats with teammates they share a group with.
    allow_member_dm = models.BooleanField(default=True)
    # v1.5: anyone in the company may share files in chat (the owner included). db_default too, so the previous
    # release (which doesn't know the column) can still create settings rows.
    allow_files = models.BooleanField(default=True, db_default=True)
    # The owner's own Chat list settings, the same on every browser: {"pins": ["p7", "g3"], "muted": [...],
    # "marked": [...]} ("p<member id>" = the owner's chat with that person, "g<group id>" = a group).
    owner_prefs = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"Chat settings for {self.owner_id}"


class ChatFile(models.Model):
    """
    v1.5 file sharing in chat. Round 2 (owner, 9 Nov 2026): OUR SERVER NEVER STORES A FILE. This row is only the
    record: who shared it, its name, size and type, which device or browser holds it (`holder`) and a tiny preview
    picture (`thumb`). The bytes stay on the sender's device and stream through the relay (z_relay, memory only) when
    someone downloads them. Attached to one line of a group or direct chat (`chat_line`) or of the owner <-> member
    admin chat (`member_message`). Downloadable while not stopped, not gone, its line not deleted and less than
    FILE_KEEP_DAYS old. Rules: z_chat.files.

    Privacy: never registered in the Django admin, so a file of a direct chat is never visible there.
    """

    class Kind(models.TextChoices):
        IMAGE = "image", "Image"
        VIDEO = "video", "Video"
        AUDIO = "audio", "Audio"
        DOCUMENT = "document", "Document"
        FILE = "file", "File"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey("z_auth.User", on_delete=models.CASCADE, related_name="chat_files")
    # Null = the owner shared it.
    by_member = models.ForeignKey(
        "z_devices.Member", null=True, blank=True, on_delete=models.CASCADE, related_name="chat_files"
    )
    name = models.CharField(max_length=200)
    mime = models.CharField(max_length=100, blank=True)  # as the sender claimed it; informational only
    size = models.BigIntegerField()
    # Sent by the sender; blank while it is still hashing (PATCHed later).
    sha256 = models.CharField(max_length=64, blank=True)
    kind = models.CharField(max_length=8, choices=Kind.choices, default=Kind.FILE)
    caption = models.TextField(blank=True, max_length=4000)
    # Round 2: who holds the bytes. "d<device id>" (a Windows PC) or "b<owner id>.<browser id>" (the owner's browser).
    holder = models.CharField(max_length=90, blank=True, default="", db_default="")
    # The sender's own pointer to the file (a path on Windows, an OPFS key in the browser). Opaque to the server.
    local_ref = models.CharField(max_length=500, blank=True, default="", db_default="")
    # A tiny preview picture (JPEG / WebP, at most 40 KB) and what the sender measured.
    thumb = models.BinaryField(null=True, blank=True)
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    duration_s = models.PositiveIntegerField(null=True, blank=True)
    # Files sent together (one line each) share a batch id.
    batch_id = models.UUIDField(null=True, blank=True, db_index=True)
    chat_line = models.OneToOneField(
        ChatMessage, null=True, blank=True, on_delete=models.CASCADE, related_name="chat_file"
    )
    member_message = models.OneToOneField(
        "z_devices.Message", null=True, blank=True, on_delete=models.CASCADE, related_name="chat_file"
    )
    # v1.7 (TASK-07, contract tasks 4.5; migration 0005): a file attached to a task (the third attach target; a file
    # sits on exactly one of chat_line, member_message, task), and who added it there ("owner" / "member").
    task = models.ForeignKey(
        "z_devices.Task", null=True, blank=True, on_delete=models.SET_NULL, related_name="files"
    )
    task_added_by = models.CharField(max_length=8, blank=True, default="", db_default="")
    created_at = models.DateTimeField(default=timezone.now)
    attached_at = models.DateTimeField(null=True, blank=True)
    # created_at + FILE_KEEP_DAYS: not downloadable after this.
    expires_at = models.DateTimeField(null=True, blank=True)
    # The clean-up marked it too old (round 1: its disk file was removed). The row stays: the line says "Not shared".
    deleted_at = models.DateTimeField(null=True, blank=True)
    # Round 2: the sender stopped sharing it.
    stopped_at = models.DateTimeField(null=True, blank=True)
    # Round 2: the sender's device found the local file changed, moved or deleted.
    gone_at = models.DateTimeField(null=True, blank=True)
    # v1.8 Google Drive (spec v18 §3.1, z_chat 0006; every field db_default / null so the v1.7 code can still insert
    # while a deploy rolls). `store`: "pc" (bytes on the holder) or "drive" (sent or being sent to the company Drive).
    store = models.CharField(max_length=6, default="pc", db_default="pc")
    # "" | requested (owner asked to move it) | uploading | ready | failed | missing (gone from Drive)
    drive_state = models.CharField(max_length=10, blank=True, default="", db_default="")
    drive_file_id = models.CharField(max_length=128, blank=True, default="", db_default="")
    drive_sub = models.CharField(max_length=64, blank=True, default="", db_default="")  # the Google account holding it
    drive_md5 = models.CharField(max_length=32, blank=True, default="", db_default="")
    drive_uploaded_at = models.DateTimeField(null=True, blank=True)
    drive_sessions = models.PositiveSmallIntegerField(default=0, db_default=0)  # upload sessions opened (cap 5)
    # When the newest upload session was opened (register or drive/session): the hourly reconcile judges a stuck
    # upload by it, never by `created_at` (a retry or a move job of an old file is not stuck).
    drive_started_at = models.DateTimeField(null=True, blank=True)
    # Last change of the file's state (stop, gone, Drive ready / failed / missing): orders G3 (v18 §3.10).
    state_at = models.DateTimeField(null=True, blank=True)
    stopped_by = models.CharField(max_length=8, blank=True, default="", db_default="")  # "" | sender | owner
    # Where it was registered to go (bound at register, checked at attach): group | direct | admin | task | new_task.
    target_kind = models.CharField(max_length=8, blank=True, default="", db_default="")
    target_id = models.BigIntegerField(null=True, blank=True)
    target_personal = models.BooleanField(null=True, blank=True)  # new_task only: the sheet makes a personal task
    # A copy row made from an existing Drive file (v18 §3.8): always the original (root).
    reuse_of = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="copies"
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["owner", "by_member", "attached_at"]),
            models.Index(fields=["expires_at", "deleted_at"]),
            models.Index(fields=["attached_at", "created_at"]),
            # v1.8 (v18 §3.1): the Storage page and the Drive jobs. `reuse_of` has its foreign key index.
            models.Index(fields=["owner", "store", "drive_state"], name="z_chat_file_owner_store_idx"),
            models.Index(fields=["owner", "attached_at", "id"], name="z_chat_file_owner_attach_idx"),
        ]

    def __str__(self) -> str:
        return f"Chat file {self.pk}"
