"""
`GET /api/unread/` (v1.9 BD9, specs/v19.md §3.4; EXT-08, later the phone apps): the unread numbers for a badge.

`{"chats": n, "admin_chat": n, "total": n}`, counted in LINES (the dashboard tile's `unread` and the chat list's
`unread_count` count lines too), each part one query:

- **Owner** (`Token`): `chats` = member lines in the owner's groups after the owner's read mark (never a direct chat:
  the owner never reaches one; only with team chat on the plan, inside the plan's history), as
  `z_chat.services.unread_count(conv, None)`, **groups the owner muted not counted** (`Conversation.owner_muted`, the
  dashboard bell's rule for group chats and the member side's rule; review finding 3); `admin_chat` = members' lines in admin chats the owner hasn't read
  (`z_devices.services.chat_tiles` `unread`), never a line about a member's private personal task (the H2 rule).
- **Member** (`Member` session): `chats` = lines by others in the member's groups and direct chats after their read
  mark, while they were in the chat (`visible_lines` + `unread_count`), **muted chats not counted** (Lead default),
  a direct chat whose other person left over 30 days ago gone as in the chat list; only with team chat on the plan.
  `admin_chat` = the owner's lines the member hasn't read, never email-only ones (member-api A1, H1's admin count).

Reads only. Nothing is marked read.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.db.models import F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone

from z_auth import entitlements as plan
from z_auth.entitlements import entitlements_for
from z_auth.models import User
from z_devices.models import Member, Message

from .today import _EPOCH, _NEVER, _count_of


def _answer(chats: int, admin_chat: int) -> dict[str, int]:
    return {"chats": int(chats), "admin_chat": int(admin_chat), "total": int(chats) + int(admin_chat)}


def owner_unread(owner: User) -> dict[str, int]:
    from z_chat.models import ChatMessage, Conversation
    from z_devices.owner_feed import _private_task_lines

    now = timezone.now()
    admin = (Message.objects.filter(owner=owner, sender=Message.Sender.MEMBER, read_by_owner=False)
             .exclude(_private_task_lines()).count())
    chats = 0
    ent = entitlements_for(owner)
    if ent.has(plan.TEAM_CHAT):
        lines = ChatMessage.objects.filter(
            conversation__owner=owner, conversation__kind=Conversation.Kind.GROUP, conversation__owner_muted=False,
            deleted_at__isnull=True,
            system=False, sender_member__isnull=False,
            created_at__gt=Coalesce(F("conversation__owner_last_read_at"), _EPOCH))
        floor = ent.chat_since(now)
        if floor is not None:
            lines = lines.filter(created_at__gte=floor)
        chats = lines.count()
    return _answer(chats, admin)


def member_unread(member: Member) -> dict[str, int]:
    from z_chat.models import ChatMessage, Conversation, ConversationMember
    from z_chat.services import KEEP_READ_ONLY

    now = timezone.now()
    admin = (Message.objects.filter(member=member, sender=Message.Sender.OWNER, read_by_member=False)
             .exclude(channel=Message.Channel.EMAIL).count())
    chats = 0
    ent = entitlements_for(member.owner)
    if ent.has(plan.TEAM_CHAT):
        keep = now - KEEP_READ_ONLY
        lines = ChatMessage.objects.filter(deleted_at__isnull=True, system=False).exclude(sender_member_id=member.pk)
        floor = ent.chat_since(now)
        if floor is not None:
            lines = lines.filter(created_at__gte=floor)
        unread = lines.filter(
            conversation_id=OuterRef("conversation_id"),
            created_at__gte=OuterRef("joined_at") - timedelta(seconds=1),
            created_at__lte=Coalesce(OuterRef("left_at"), _NEVER),
            created_at__gt=Coalesce(OuterRef("last_read_at"), _EPOCH),
        )
        other = ConversationMember.objects.filter(conversation=OuterRef("conversation")).exclude(member=member)
        rows = (ConversationMember.objects.filter(member=member, conversation__owner_id=member.owner_id, muted=False)
                .filter(Q(left_at__isnull=True) | Q(left_at__gt=keep))
                .annotate(other_left=Subquery(other.values("left_at")[:1]),
                          unread_n=_count_of(unread, group="conversation_id"))
                .values_list("conversation__kind", "other_left", "unread_n"))
        for kind, other_left, n in rows:
            if kind == Conversation.Kind.DIRECT and other_left is not None and other_left <= keep:
                continue
            chats += n or 0
    return _answer(chats, admin)


def unread_for(who: Any) -> dict[str, int]:
    """One arm per caller kind (member-api §2.2); a PC is never let in here (T·M)."""
    if who.kind == "owner":
        return owner_unread(who.owner)
    if who.kind == "member" and who.member is not None:
        return member_unread(who.member)
    from rest_framework.exceptions import PermissionDenied

    raise PermissionDenied("Unknown caller.")
