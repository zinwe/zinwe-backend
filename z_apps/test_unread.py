"""
v1.9 BD9 (specs/v19.md §3.4, EXT-08): `GET /api/unread/` `{chats, admin_chat, total}` for the extension badge and the
phone apps. T·M: the owner's Token or a member session; never a PC, never a cookie. Reads only.
"""
from __future__ import annotations

from datetime import timedelta

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from z_auth.models import Plan
from z_chat import services as chat
from z_chat.models import ChatMessage, ConversationMember
from z_devices import services as devices
from z_devices.models import Device, Member, Message

from ._testing import make_company, make_session

UNREAD = "/api/unread/"


class UnreadTests(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.c = make_company("unread")  # businesses: team chat on
        self.karan = self.c.member
        self.priya = Member.objects.create(owner=self.c.owner, name="Priya Shah", email="priya@unread.in")
        self.design = chat.create_group(self.c.owner, "Design", member_ids=[self.karan.pk, self.priya.pk])
        self.api = APIClient()

    def row(self, member: Member, conv=None) -> ConversationMember:  # type: ignore[no-untyped-def]
        return ConversationMember.objects.get(member=member, conversation=conv or self.design)

    def owner_counts(self) -> dict[str, int]:
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        r = self.api.get(UNREAD)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r["Cache-Control"], "private, no-store")
        return r.json()

    def member_counts(self, token: str | None = None) -> dict[str, int]:
        self.api.credentials(HTTP_AUTHORIZATION=f"Member {token or self.c.member_token}")
        r = self.api.get(UNREAD)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_owner_counts_member_lines_in_groups_and_member_replies_in_admin_chats(self) -> None:
        self.assertEqual(self.owner_counts(), {"chats": 0, "admin_chat": 0, "total": 0})
        chat.post(self.design, "Morning all", None)  # the owner's own line (posting also moves the read mark)
        chat.post(self.design, "Logo ready", self.karan, self.row(self.karan))
        chat.post(self.design, "Looks good", self.priya, self.row(self.priya))
        conv, _ = chat.start_direct(self.karan, self.priya.pk)
        chat.post(conv, "Lunch?", self.karan, self.row(self.karan, conv))  # a direct chat: never the owner's
        devices.reply_from_member(Device.objects.get(member=self.karan), "On it")
        devices.send_message(self.c.owner, self.karan, "", "Please check", "info")  # the owner's own admin line
        self.assertEqual(self.owner_counts(), {"chats": 2, "admin_chat": 1, "total": 3})
        # Same number as the dashboard's chat list badge.
        self.assertEqual(self.owner_counts()["chats"], chat.unread_count(self.design, None))
        chat.mark_read(self.design, None)
        Message.objects.filter(owner=self.c.owner).update(read_by_owner=True)
        self.assertEqual(self.owner_counts(), {"chats": 0, "admin_chat": 0, "total": 0})

    def test_owner_skips_the_groups_they_muted(self) -> None:
        """Review finding 3: a group the owner muted counts neither on the dashboard bell nor here (the member rule)."""
        sales = chat.create_group(self.c.owner, "Sales", member_ids=[self.karan.pk])
        chat.post(self.design, "Logo ready", self.karan, self.row(self.karan))
        chat.post(sales, "Lead in", self.karan, self.row(self.karan, sales))
        devices.reply_from_member(Device.objects.get(member=self.karan), "On it")
        self.assertEqual(self.owner_counts(), {"chats": 2, "admin_chat": 1, "total": 3})
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        muted = self.api.patch(f"/api/chat/groups/{sales.pk}/", {"muted": True}, format="json")
        self.assertEqual(muted.status_code, 200, muted.content)
        self.assertEqual(self.owner_counts(), {"chats": 1, "admin_chat": 1, "total": 2})
        self.api.patch(f"/api/chat/groups/{sales.pk}/", {"muted": False}, format="json")
        self.assertEqual(self.owner_counts()["chats"], 2)

    def test_member_counts_others_lines_in_their_chats_skipping_muted_ones(self) -> None:
        chat.post(self.design, "My own", self.karan, self.row(self.karan))  # first: posting moves the read mark
        chat.post(self.design, "Logo ready", self.priya, self.row(self.priya))
        chat.post(self.design, "Owner here", None)
        conv, _ = chat.start_direct(self.priya, self.karan.pk)
        chat.post(conv, "Lunch?", self.priya, self.row(self.priya, conv))
        devices.send_message(self.c.owner, self.karan, "", "Please check", "info")
        devices.send_message(self.c.owner, self.karan, "Invoice", "By email only", "info",
                             channel=Message.Channel.EMAIL)
        devices.reply_from_member(Device.objects.get(member=self.karan), "Mine")
        self.assertEqual(self.member_counts(), {"chats": 3, "admin_chat": 1, "total": 4})
        # Same as the member chat list (unread_count per conversation).
        rows = chat.conversations_for_member(self.karan)
        self.assertEqual(sum(chat.unread_count(cv, rw) for cv, rw in rows), 3)
        chat.set_member_flags(self.row(self.karan), {"muted": True})
        self.assertEqual(self.member_counts()["chats"], 1)  # muted chats are not counted
        chat.mark_read(conv, self.row(self.karan, conv))
        Message.objects.filter(member=self.karan).update(read_by_member=True)
        self.assertEqual(self.member_counts(), {"chats": 0, "admin_chat": 0, "total": 0})

    def test_lines_before_a_member_joined_or_after_they_left_dont_count(self) -> None:
        chat.post(self.design, "Before you", self.priya, self.row(self.priya))
        ConversationMember.objects.filter(pk=self.row(self.karan).pk).update(
            joined_at=timezone.now() + timedelta(seconds=5))
        self.assertEqual(self.member_counts()["chats"], 0)

    def test_without_team_chat_only_the_admin_chat_counts(self) -> None:
        chat.post(self.design, "Logo ready", self.priya, self.row(self.priya))
        chat.post(self.design, "Hi", self.karan, self.row(self.karan))
        devices.send_message(self.c.owner, self.karan, "", "Please check", "info")
        devices.reply_from_member(Device.objects.get(member=self.karan), "On it")
        plan = Plan.objects.get(code="businesses")
        plan.modules = [m for m in plan.modules if m != "team_chat"]
        plan.save(update_fields=["modules"])
        cache.clear()
        self.assertEqual(self.member_counts(), {"chats": 0, "admin_chat": 1, "total": 1})
        self.assertEqual(self.owner_counts(), {"chats": 0, "admin_chat": 1, "total": 1})

    def test_reads_change_nothing(self) -> None:
        chat.post(self.design, "Logo ready", self.priya, self.row(self.priya))
        devices.send_message(self.c.owner, self.karan, "", "Please check", "info")
        self.member_counts()
        self.owner_counts()
        self.assertIsNone(self.row(self.karan).last_read_at)
        self.assertFalse(Message.objects.filter(read_by_member=True).exists())
        self.assertEqual(self.member_counts()["total"], 2)

    def test_the_query_count_does_not_grow_with_chats(self) -> None:
        def run() -> int:
            self.api.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
            cache.clear()
            with CaptureQueriesContext(connection) as ctx:
                self.assertEqual(self.api.get(UNREAD).status_code, 200)
            return len(ctx.captured_queries)

        chat.post(self.design, "One", self.priya, self.row(self.priya))
        few = run()
        for i in range(4):
            g = chat.create_group(self.c.owner, f"Group {i}", member_ids=[self.karan.pk, self.priya.pk])
            chat.post(g, "Line", self.priya, self.row(self.priya, g))
        self.assertEqual(run(), few)
        self.assertEqual(self.member_counts()["chats"], 5)

    def test_only_the_owner_token_or_a_member_session(self) -> None:
        for header in (f"Device {self.c.device_token}", f"Device {self.c.bare_device_token}", "Member zm_nope", ""):
            client = APIClient()
            if header:
                client.credentials(HTTP_AUTHORIZATION=header)
            self.assertIn(client.get(UNREAD).status_code, (401, 403), header)
        other = make_company("unread2")
        chat.post(self.design, "Logo ready", self.priya, self.row(self.priya))
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {other.owner_token}")
        self.assertEqual(self.api.get(UNREAD).json()["total"], 0)  # another company's lines are never counted

    def test_a_member_without_the_notice_and_an_old_app(self) -> None:
        from z_apps import versions
        from z_apps.models import AppVersionRule

        _, token = make_session(self.karan, consent_version="")
        self.api.credentials(HTTP_AUTHORIZATION=f"Member {token}")
        r = self.api.get(UNREAD)
        self.assertEqual((r.status_code, r.json()["code"]), (403, "consent_required"))
        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="1.9.0", latest_version="1.9.0")
        versions.clear_cache()
        self.api.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
        r = self.api.get(UNREAD, HTTP_X_ZINWE_APP="zinwe/1.8.0 (android; 80)")
        self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"))

    def test_deleted_and_system_lines_dont_count(self) -> None:
        line = chat.post(self.design, "Oops", self.priya, self.row(self.priya))
        ChatMessage.objects.filter(pk=line.pk).update(deleted_at=timezone.now())
        chat.system_line(self.design, "Karan joined")
        self.assertEqual(self.member_counts()["chats"], 0)
        self.assertEqual(self.owner_counts()["chats"], 0)
