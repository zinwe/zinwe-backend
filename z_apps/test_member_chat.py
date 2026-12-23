"""
be-mchat (DECISIONS L86, 2.12 journeys M-1 and L-1): the v1.7 member routes of `member-api.md` §3 that were never
built -- C1–C10 team chat, A1–A3 admin chat, P1–P3 picture, P6 Help, F1 and F3–F6 chat files -- plus core C49
(`client_ref` de-duplication on every chat line POST) and the additive `last.by_kind` (L-1).

Per route: auth (member tokens only; the sweep in `test_auth_sweep.py` covers every caller kind), audience (the PC
route's rules), shapes (member answer = the PC answer for the same member, except the file routes), events (the live
outbox rows for `m<id>` / `o<id>`, and a member's live socket really getting them).
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any
from unittest import mock

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from z_apps._testing import make_device, make_session
from z_apps.models import ChatClientRef
from z_auth import entitlements
from z_auth.models import Issue
from z_chat import services as chat
from z_chat.models import ChatFile, ChatMessage, ChatSettings
from z_devices.models import Member, Message
from z_live._testing import LiveCase
from z_live.models import LiveEvent

CHAT = "/api/member/chat/"
PC_CHAT = "/api/devices/chat/"
ADMIN = "/api/member/admin-chat/"
PC_ADMIN = "/api/devices/messages/"
FILES = "/api/member/chat/files/"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
PC_FILES = "/api/devices/chat/files/"


class _Case(LiveCase):
    def setUp(self) -> None:
        super().setUp()
        self.owner = self.c.owner
        self.karan = self.c.member
        self.o, self.k, self.p = f"o{self.owner.pk}", f"m{self.karan.pk}", f"m{self.priya.pk}"
        _, self.priya_token = make_session(self.priya)
        _, self.priya_pc = make_device(self.owner, self.priya, "ACME-PC-PRIYA")
        self.group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])
        self.api = APIClient()

    # --- callers ---

    def as_member(self, token: str | None = None) -> APIClient:
        self.api.credentials(HTTP_AUTHORIZATION=f"Member {token or self.c.member_token}")
        return self.api

    def as_pc(self, token: str | None = None) -> APIClient:
        self.api.credentials(HTTP_AUTHORIZATION=f"Device {token or self.c.device_token}")
        return self.api

    def as_owner(self) -> APIClient:
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        return self.api

    def by_subject(self, type: str) -> dict[str, Any]:
        return {r.recipient: r.data for r in LiveEvent.objects.filter(type=type).order_by("id")}

    def pc_file(self, name: str = "Quote.pdf", token: str | None = None) -> dict[str, Any]:
        r = self.as_pc(token).post(PC_FILES, {"name": name, "size": 2048, "mime": "application/pdf",
                                              "local_ref": f"C:\\Docs\\{name}"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def file_line(self, body: str = "Final version") -> tuple[dict[str, Any], dict[str, Any]]:
        """Karan's PC shares a file in the group: (file, line)."""
        f = self.pc_file()
        r = self.as_pc().post(f"{PC_CHAT}{self.group.pk}/messages/", {"body": body, "file_id": f["id"]},
                              format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return f, r.json()


def _no_file_urls(data: Any) -> Any:
    """The JSON with every file route removed (member answer = PC answer except the file route prefix)."""
    if isinstance(data, dict):
        return {k: _no_file_urls(v) for k, v in data.items() if k != "thumb_url"}
    if isinstance(data, list):
        return [_no_file_urls(v) for v in data]
    return data


# --- auth ------------------------------------------------------------------------------------------------------------


class AuthTests(_Case):
    def test_only_a_member_session_gets_in(self) -> None:
        self.assertEqual(self.as_member().get(CHAT).status_code, 200)
        for path in (CHAT, ADMIN, FILES, "/api/member/me/picture/"):
            self.assertIn(self.as_pc().get(path).status_code, (401, 403), path)
            self.assertIn(self.as_owner().get(path).status_code, (401, 403), path)
            self.api.credentials()
            self.assertEqual(self.api.get(path).status_code, 401, path)
        self.assertIn(self.as_member().get(PC_CHAT).status_code, (401, 403))
        self.assertIn(self.as_member().get(PC_ADMIN).status_code, (401, 403))

    def test_a_session_that_has_not_accepted_the_notice_gets_consent_required(self) -> None:
        _, token = make_session(self.karan, consent_version="", consent_at=None)
        r = self.as_member(token).get(CHAT)
        self.assertEqual((r.status_code, r.json()["code"]), (403, "consent_required"))

    def test_an_old_app_gets_426_on_the_new_routes(self) -> None:
        from z_apps.models import AppVersionRule

        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="1.7.0", latest_version="1.7.0")
        r = self.as_member().get(CHAT, HTTP_X_ZINWE_APP="zinwe/1.6.0 (android; 9)")
        self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"))
        self.assertEqual(self.as_member().get(CHAT, HTTP_X_ZINWE_APP="zinwe/1.7.0 (android; 9)").status_code, 200)

    def test_a_member_and_their_pc_have_separate_throttle_buckets(self) -> None:
        from z_apps.authentication import MemberScopedThrottle
        from z_chat.member_views import MemberConversationsView

        view = MemberConversationsView()
        self.assertEqual(view.throttle_scope, "device_chat")
        self.assertEqual([type(t) for t in view.get_throttles()], [MemberScopedThrottle])


# --- C1–C10 ----------------------------------------------------------------------------------------------------------


class TeamChatTests(_Case):
    def test_c1_c2_member_answer_equals_the_pc_answer(self) -> None:
        pc = self.as_pc().get(PC_CHAT).json()
        mine = self.as_member().get(CHAT).json()
        self.assertEqual(mine, pc)
        self.assertEqual([c["id"] for c in mine], [self.group.pk])
        self.assertEqual(self.as_member().get(f"{CHAT}{self.group.pk}/").json(),
                         self.as_pc().get(f"{PC_CHAT}{self.group.pk}/").json())

    def test_c2_another_groups_and_another_companys_chats_are_404(self) -> None:
        other = chat.create_group(self.owner, "Accounts", "", [self.priya.pk])
        self.assertEqual(self.as_member().get(f"{CHAT}{other.pk}/").status_code, 404)
        self.assertEqual(self.as_member().get(f"{CHAT}{other.pk}/messages/").status_code, 404)
        self.assertEqual(self.as_member(self.other.member_token).get(f"{CHAT}{self.group.pk}/").status_code, 404)

    def test_c4_lines_equal_the_pc_lines_except_member_file_routes(self) -> None:
        f, _ = self.file_line()
        pc = self.as_pc().get(f"{PC_CHAT}{self.group.pk}/messages/").json()
        mine = self.as_member().get(f"{CHAT}{self.group.pk}/messages/").json()
        self.assertEqual(_no_file_urls(mine), _no_file_urls(pc))
        line = next(x for x in mine if x["file"])
        self.assertEqual(line["file"]["id"], f["id"])
        self.assertTrue(line["file"]["mine"])
        r = self.as_member().get(f"{CHAT}{self.group.pk}/messages/?limit=1")
        self.assertEqual(len(r.json()), 1)

    def test_c5_a_post_is_a_line_with_events_to_everyone_in_the_group(self) -> None:
        self.clear()
        r = self.as_member().post(f"{CHAT}{self.group.pk}/messages/", {"body": "On my way", "client_ref": "w-1"},
                                  format="json")
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual((body["body"], body["by"]["kind"], body["by"]["member_id"], body["client_ref"]),
                         ("On my way", "member", self.karan.pk, "w-1"))
        new = self.by_subject("chat.message.new")
        self.assertEqual(set(new), {self.o, self.k, self.p})
        self.assertEqual({d["line"]["id"] for d in new.values()}, {body["id"]})
        self.assertEqual(new[self.k]["client_ref"], "w-1")

    def test_c5_an_announce_group_or_a_left_chat_refuses_the_member(self) -> None:
        chat.update_group(self.owner, self.group, {"announce": True})
        r = self.as_member().post(f"{CHAT}{self.group.pk}/messages/", {"body": "hi"}, format="json")
        self.assertEqual(r.status_code, 403)

    def test_c5_a_file_of_another_member_is_refused(self) -> None:
        f = self.pc_file(token=self.priya_pc)
        r = self.as_member().post(f"{CHAT}{self.group.pk}/messages/", {"body": "", "file_id": f["id"]},
                                  format="json")
        self.assertEqual(r.status_code, 400, r.content)

    def test_c6_c7_edit_and_delete_own_line_with_events(self) -> None:
        line = self.as_member().post(f"{CHAT}{self.group.pk}/messages/", {"body": "typo"}, format="json").json()
        self.clear()
        url = f"{CHAT}{self.group.pk}/messages/{line['id']}/"
        r = self.as_member().patch(url, {"body": "fixed"}, format="json")
        self.assertEqual((r.status_code, r.json()["body"], r.json()["edited"]), (200, "fixed", True))
        self.assertEqual(set(self.by_subject("chat.message.edited")), {self.o, self.k, self.p})
        r = self.as_member().delete(url)
        self.assertEqual((r.status_code, r.json()["deleted"]), (200, True))
        self.assertEqual(set(self.by_subject("chat.message.deleted")), {self.o, self.k, self.p})
        # Priya's line is not Karan's to edit.
        theirs = chat.post(self.group, "mine", self.priya, chat._row(self.group, self.priya))
        r = self.as_member().patch(f"{CHAT}{self.group.pk}/messages/{theirs.pk}/", {"body": "x"}, format="json")
        self.assertIn(r.status_code, (400, 403))

    def test_c8_read_moves_the_mark_with_an_event(self) -> None:
        chat.post(self.group, "news", self.priya, chat._row(self.group, self.priya))
        self.clear()
        r = self.as_member().post(f"{CHAT}{self.group.pk}/read/", {}, format="json")
        self.assertEqual(r.json(), {"ok": True})
        self.assertIn(self.k, self.by_subject("chat.read"))
        self.assertEqual(self.as_member().get(f"{CHAT}{self.group.pk}/").json()["unread"], 0)

    def test_c3_flags(self) -> None:
        r = self.as_member().patch(f"{CHAT}{self.group.pk}/", {"pinned": True, "muted": True}, format="json")
        self.assertEqual((r.status_code, r.json()["pinned"], r.json()["muted"]), (200, True, True))

    def test_c9_c10_direct_chat_and_people(self) -> None:
        people = self.as_member().get(f"{CHAT}people/").json()
        self.assertEqual(people, self.as_pc().get(f"{PC_CHAT}people/").json())
        self.assertIn(self.priya.pk, [p["member_id"] for p in people])
        self.clear()
        r = self.as_member().post(f"{CHAT}direct/", {"member_id": self.priya.pk}, format="json")
        self.assertEqual((r.status_code, r.json()["kind"], r.json()["member_id"]), (201, "direct", self.priya.pk))
        upserts = self.by_subject("chat.conversation.upsert")
        self.assertNotIn(self.o, upserts)  # the owner never reaches a direct chat
        self.assertEqual(self.as_member().post(f"{CHAT}direct/", {"member_id": self.priya.pk},
                                               format="json").status_code, 200)
        # Someone of another company is not a teammate.
        r = self.as_member().post(f"{CHAT}direct/", {"member_id": self.other.member.pk}, format="json")
        self.assertIn(r.status_code, (400, 403, 404))

    def test_no_team_chat_on_the_plan(self) -> None:
        from z_auth.models import Plan

        Plan.objects.filter(code="businesses").update(modules=["usb_alerts"])
        self.assertFalse(entitlements.entitlements_for(self.owner).has(entitlements.TEAM_CHAT))
        self.assertEqual(self.as_member().get(CHAT).json(), [])
        self.assertEqual(self.as_member().get(ADMIN).json(), [])
        r = self.as_member().post(f"{CHAT}{self.group.pk}/messages/", {"body": "x"}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "plan_feature"))
        r = self.as_member().post(ADMIN, {"body": "x"}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "plan_feature"))


# --- A1–A3 -----------------------------------------------------------------------------------------------------------


class AdminChatTests(_Case):
    def owner_line(self, body: str = "Hello") -> Message:
        from z_devices.services import send_message

        return send_message(self.owner, self.karan, title=body, body="", severity="info")

    def test_a1_member_answer_equals_the_pc_answer_and_marks_delivered(self) -> None:
        line = self.owner_line()
        self.clear()
        mine = self.as_member().get(ADMIN)
        self.assertEqual(mine.status_code, 200)
        self.assertIsInstance(mine.json(), list)
        line.refresh_from_db()
        self.assertIsNotNone(line.delivered_at)
        read = self.by_subject("admin_chat.read")
        self.assertEqual(read[self.o]["state"], "delivered")
        self.assertEqual(mine.json(), self.as_pc().get(PC_ADMIN).json())
        self.assertEqual(mine.json()[0]["id"], line.pk)

    def test_a1_before_pages_back_50_at_a_time(self) -> None:
        lines = [self.owner_line(f"n{i}") for i in range(55)]
        first = self.as_member().get(ADMIN).json()
        self.assertEqual(len(first), 50)
        self.assertEqual(first[0]["id"], lines[-1].pk)
        older = self.as_member().get(f"{ADMIN}?before={first[-1]['id']}").json()
        self.assertEqual([x["id"] for x in older], [m.pk for m in reversed(lines[:5])])
        self.assertEqual(self.as_member().get(f"{ADMIN}?before=x").status_code, 400)
        # Another member's lines never show.
        from z_devices.services import send_message

        send_message(self.owner, self.priya, title="For Priya", body="", severity="info")
        self.assertNotIn("For Priya", [x["title"] for x in self.as_member().get(ADMIN).json()])

    def test_a2_reply_with_events_and_owner_push(self) -> None:
        self.clear()
        with mock.patch("z_devices.web_push.announce") as announce:
            r = self.as_member().post(ADMIN, {"body": "Done", "client_ref": "a-1"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual((body["sender"], body["body"], body["client_ref"]), ("member", "Done", "a-1"))
        new = self.by_subject("admin_chat.message.new")
        self.assertEqual(set(new), {self.o, self.k})
        announce.assert_called_once()
        self.assertEqual(Message.objects.filter(member=self.karan, sender="member").count(), 1)

    def test_a2_about_task_is_a_task_thread_line_and_about_todo_is_refused(self) -> None:
        from z_devices.task_service import Actor, create

        task, _ = create(Actor.for_owner(self.owner), title="Send quote", who={"member_ids": [self.karan.pk]})
        self.clear()
        r = self.as_member().post(ADMIN, {"body": "Started", "about_task": task.pk}, format="json")
        self.assertEqual((r.status_code, r.json()["about_task"]), (201, task.pk))
        self.assertIn(self.o, self.by_subject("task.chat.message.new"))
        r = self.as_member().post(ADMIN, {"body": "x", "about_todo": 5}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("about_todo", r.json())

    def test_a3_read(self) -> None:
        self.owner_line()
        self.owner_line("Two")
        self.clear()
        r = self.as_member().post(f"{ADMIN}read/", {}, format="json")
        self.assertEqual(r.json(), {"marked": 2})
        self.assertEqual(self.by_subject("admin_chat.read")[self.o]["state"], "read")
        self.assertEqual(self.as_member().post(f"{ADMIN}read/", {}, format="json").json(), {"marked": 0})

    def test_a2_a_file_line_answers_member_file_routes(self) -> None:
        f = self.pc_file()
        r = self.as_member().post(ADMIN, {"body": "", "file_id": f["id"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        line = self.as_member().get(ADMIN).json()[0]
        self.assertEqual(line["file"]["id"], f["id"])
        self.assertTrue(line["file"]["mine"])


# --- C49 client_ref --------------------------------------------------------------------------------------------------


class ClientRefTests(_Case):
    def post(self, url: str, body: dict[str, Any]) -> Any:
        return self.api.post(url, body, format="json")

    def test_a_member_repeat_answers_the_first_line_and_makes_nothing_new(self) -> None:
        url = f"{CHAT}{self.group.pk}/messages/"
        first = self.as_member().post(url, {"body": "hi", "client_ref": "r-1"}, format="json")
        self.clear()
        again = self.as_member().post(url, {"body": "hi", "client_ref": "r-1"}, format="json")
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(again.json(), first.json())
        self.assertEqual(ChatMessage.objects.filter(conversation=self.group, body="hi").count(), 1)
        self.assertFalse(LiveEvent.objects.exists())  # no second event
        other = self.as_member().post(url, {"body": "hi", "client_ref": "r-2"}, format="json")
        self.assertEqual(other.status_code, 201)
        self.assertEqual(ChatMessage.objects.filter(conversation=self.group, body="hi").count(), 2)
        plain = [self.as_member().post(url, {"body": "same"}, format="json").status_code for _ in range(2)]
        self.assertEqual(plain, [201, 201])  # no client_ref: never de-duplicated

    def test_the_pc_and_the_phone_of_one_member_are_one_sender(self) -> None:
        a = self.as_pc().post(f"{PC_CHAT}{self.group.pk}/messages/", {"body": "x", "client_ref": "s-1"},
                              format="json")
        b = self.as_member().post(f"{CHAT}{self.group.pk}/messages/", {"body": "x", "client_ref": "s-1"},
                                  format="json")
        self.assertEqual((a.status_code, b.status_code, b.json()["id"]), (201, 200, a.json()["id"]))
        # Another member with the same ref is another sender.
        c = self.as_member(self.priya_token).post(f"{CHAT}{self.group.pk}/messages/",
                                                  {"body": "x", "client_ref": "s-1"}, format="json")
        self.assertEqual(c.status_code, 201)

    def test_owner_group_and_both_admin_chat_sides(self) -> None:
        g = f"/api/chat/groups/{self.group.pk}/messages/"
        self.assertEqual([self.as_owner().post(g, {"body": "o", "client_ref": "o-1"}, format="json").status_code
                          for _ in range(2)], [201, 200])
        owner_admin = f"/api/devices/members/{self.karan.pk}/message/"
        with mock.patch("z_devices.services.track"):
            codes = [self.as_owner().post(owner_admin, {"title": "Hi", "client_ref": "o-2"}, format="json")
                     for _ in range(2)]
        self.assertEqual([r.status_code for r in codes], [201, 200], codes[0].content)
        self.assertEqual(codes[0].json()["id"], codes[1].json()["id"])
        self.assertEqual(Message.objects.filter(member=self.karan, sender="owner", title="Hi").count(), 1)
        pc = [self.as_pc().post(PC_ADMIN, {"body": "p", "client_ref": "p-1"}, format="json") for _ in range(2)]
        self.assertEqual([r.status_code for r in pc], [201, 200])
        member = self.as_member().post(ADMIN, {"body": "p", "client_ref": "p-1"}, format="json")
        self.assertEqual((member.status_code, member.json()["id"]), (200, pc[0].json()["id"]))
        self.assertEqual(Message.objects.filter(member=self.karan, sender="member", body="p").count(), 1)

    def test_the_same_ref_in_another_chat_or_after_10_minutes_is_a_new_line(self) -> None:
        direct, _ = chat.start_direct(self.karan, self.priya.pk)
        a = self.as_member().post(f"{CHAT}{self.group.pk}/messages/", {"body": "x", "client_ref": "t-1"},
                                  format="json")
        b = self.as_member().post(f"{CHAT}{direct.pk}/messages/", {"body": "x", "client_ref": "t-1"}, format="json")
        self.assertEqual((a.status_code, b.status_code), (201, 201))
        ChatClientRef.objects.update(created_at=timezone.now() - timedelta(minutes=11))
        c = self.as_member().post(f"{CHAT}{self.group.pk}/messages/", {"body": "x", "client_ref": "t-1"},
                                  format="json")
        self.assertEqual(c.status_code, 201)
        self.assertNotEqual(c.json()["id"], a.json()["id"])

    def test_a_refused_post_does_not_use_up_the_ref(self) -> None:
        url = f"{CHAT}{self.group.pk}/messages/"
        bad = self.as_member().post(url, {"body": "x", "reply_to": 999999, "client_ref": "u-1"}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(ChatClientRef.objects.exists())
        good = self.as_member().post(url, {"body": "x", "client_ref": "u-1"}, format="json")
        self.assertEqual(good.status_code, 201)

    def test_a_repeat_of_a_deleted_line_answers_it_deleted(self) -> None:
        url = f"{CHAT}{self.group.pk}/messages/"
        first = self.as_member().post(url, {"body": "x", "client_ref": "v-1"}, format="json").json()
        self.as_member().delete(f"{url}{first['id']}/")
        again = self.as_member().post(url, {"body": "x", "client_ref": "v-1"}, format="json")
        self.assertEqual((again.status_code, again.json()["id"], again.json()["deleted"]), (200, first["id"], True))

    def test_a_hard_deleted_first_line_lets_the_repeat_make_a_new_one(self) -> None:
        url = f"{CHAT}{self.group.pk}/messages/"
        first = self.as_member().post(url, {"body": "x", "client_ref": "h-1"}, format="json").json()
        ChatMessage.objects.filter(pk=first["id"]).delete()
        again = self.as_member().post(url, {"body": "x", "client_ref": "h-1"}, format="json")
        self.assertEqual(again.status_code, 201)
        self.assertEqual(ChatClientRef.objects.get().line_id, again.json()["id"])

    def test_run_jobs_prunes_old_refs(self) -> None:
        from z_apps import client_ref
        from z_main.management.commands.run_jobs import JOBS

        self.assertIn(client_ref.prune, [job for _, job in JOBS])
        self.as_member().post(f"{CHAT}{self.group.pk}/messages/", {"body": "x", "client_ref": "j-1"}, format="json")
        self.assertEqual(client_ref.prune().removed, 0)
        self.assertEqual(client_ref.prune(timezone.now() + timedelta(minutes=11)).removed, 1)

    def test_the_version_check_advertises_the_dedupe(self) -> None:
        r = APIClient().get("/api/app/version/?app=zinwe&platform=android&version=1.7.0")
        self.assertIs(r.json()["chat_client_ref_dedupe"], True)


# --- L-1 by_kind -------------------------------------------------------------------------------------------------------


class LastByKindTests(_Case):
    def last(self, path: str, conv_id: int) -> dict[str, Any]:
        rows = self.api.get(path).json()
        return next(c for c in rows if c["id"] == conv_id)["last"]

    def test_by_kind_per_reader_on_all_three_prefixes(self) -> None:
        self.as_owner()
        self.assertEqual(self.last("/api/chat/groups/", self.group.pk)["by_kind"], "system")  # "You made the group"
        chat.post(self.group, "from the owner", None)
        # Wave 18 finding 1: the owner's own line is `owner` on the owner's list too (never `you`), the value the owner
        # web's `authorOf` (web-mchat 3bce5c8, src/lib/api/chat.ts) turns into "You:" on Home > Recent chats.
        self.assertEqual(self.last("/api/chat/groups/", self.group.pk)["by_kind"], "owner")
        self.as_pc()
        self.assertEqual(self.last(PC_CHAT, self.group.pk)["by_kind"], "owner")
        self.as_member()
        self.assertEqual(self.last(CHAT, self.group.pk)["by_kind"], "owner")
        chat.post(self.group, "from Karan", self.karan, chat._row(self.group, self.karan))
        self.assertEqual(self.last(CHAT, self.group.pk)["by_kind"], "you")
        self.as_member(self.priya_token)
        self.assertEqual(self.last(CHAT, self.group.pk), {**self.last(CHAT, self.group.pk), "by": "Karan",
                                                          "by_kind": "member"})
        self.as_owner()
        self.assertEqual(self.last("/api/chat/groups/", self.group.pk)["by_kind"], "member")

    def test_the_live_conversation_upsert_carries_it_per_reader(self) -> None:
        from django.db import transaction

        from z_live import events

        chat.post(self.group, "from Karan", self.karan, chat._row(self.group, self.karan))
        self.clear()
        with transaction.atomic():
            events.chat_conversation_upsert(self.group)
        rows = self.by_subject("chat.conversation.upsert")
        self.assertEqual({s: d["conversation"]["last"]["by_kind"] for s, d in rows.items()},
                         {self.o: "member", self.k: "you", self.p: "member"})
        chat.post(self.group, "from the owner", None)
        self.clear()
        with transaction.atomic():
            events.chat_conversation_upsert(self.group)
        rows = self.by_subject("chat.conversation.upsert")
        self.assertEqual({s: d["conversation"]["last"]["by_kind"] for s, d in rows.items()},
                         {self.o: "owner", self.k: "owner", self.p: "owner"})

    def test_the_owner_home_prefix_contract(self) -> None:
        """Cross-lane pin for L-1 (wave 18 findings 1 and 8): the value set is exactly `BY_KINDS`, the owner reader
        never gets `you` (its own line is `owner`, which the owner web maps to "You:"), and a member gets `you` only
        for its own line. The owner web (web-mchat `authorOf`) and member web / apps read these exact strings."""
        self.assertEqual(chat.BY_KINDS, ("you", "owner", "member", "system"))
        seen: dict[str, set[str]] = {"owner": set(), "karan": set(), "priya": set()}
        lines = [("system", None), ("owner", None), ("karan", self.karan), ("priya", self.priya)]
        for who, member in lines:
            if who == "owner":
                chat.post(self.group, "o", None)
            elif member is not None:
                chat.post(self.group, who, member, chat._row(self.group, member))
            self.as_owner()
            seen["owner"].add(self.last("/api/chat/groups/", self.group.pk)["by_kind"])
            self.as_member()
            seen["karan"].add(self.last(CHAT, self.group.pk)["by_kind"])
            self.as_member(self.priya_token)
            seen["priya"].add(self.last(CHAT, self.group.pk)["by_kind"])
        self.assertEqual(seen, {"owner": {"system", "owner", "member"}, "karan": {"system", "owner", "you", "member"},
                                "priya": {"system", "owner", "you", "member"}})
        for kinds in seen.values():
            self.assertLessEqual(kinds, set(chat.BY_KINDS))


# --- P1–P3, P6 -------------------------------------------------------------------------------------------------------


class ProfileAndHelpTests(_Case):
    def test_p1_p3_picture(self) -> None:
        url = "/api/member/me/picture/"
        self.assertEqual(self.as_member().get(url).json(), self.as_pc().get("/api/devices/me/picture/").json())
        r = self.as_member().put(url, {"kind": "avatar", "key": "a03"}, format="json")
        self.assertEqual((r.status_code, r.json()["picture"]["kind"]), (200, "avatar"))
        self.assertEqual(Member.objects.get(pk=self.karan.pk).picture_kind, "avatar")
        self.assertEqual(self.as_member().get(url).json(), r.json())
        self.assertEqual(self.as_member().put(url, {}, format="json").status_code, 400)
        self.assertEqual(self.as_member().delete(url).status_code, 204)
        self.assertIsNone(self.as_member().get(url).json()["picture"])

    def test_p6_an_issue_goes_to_the_zinwe_team_with_the_session_facts(self) -> None:
        r = self.as_member().post("/api/member/issues/", {"kind": "question", "description": "How do I add a task?",
                                                           "context": {"path": "/member"}}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        issue = Issue.objects.get(pk=r.json()["id"])
        self.assertEqual((issue.owner_id, issue.member_id, issue.device_id, issue.kind, issue.source, issue.page),
                         (self.owner.pk, self.karan.pk, None, "question", "member", "Zinwe app"))
        self.assertEqual((issue.context["app"], issue.context["platform"], issue.context["app_version"]),
                         ("Zinwe app", "android", "1.7.0"))
        _, web = make_session(self.karan, platform="web", app="zinwe_web")
        r = self.as_member(web).post("/api/member/issues/", {"description": "Broken"}, format="json")
        self.assertEqual(Issue.objects.get(pk=r.json()["id"]).page, "Zinwe web")
        r = self.as_member().post("/api/member/issues/", {"kind": "idea", "description": ""}, format="json")
        self.assertEqual((r.status_code, r.json()["description"]), (400, ["Tell us what you need."]))

    def test_p6_a_screenshot_is_kept_on_the_issue(self) -> None:
        """Wave 18 finding 6: the member route stores a valid PNG on `Issue.screenshot` and never echoes it."""
        import base64
        import shutil
        import tempfile

        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, True)
        with override_settings(MEDIA_ROOT=media):
            r = self.as_member().post("/api/member/issues/", {"description": "The list is empty", "page": "Chat",
                                                               "screenshot_b64": base64.b64encode(PNG).decode()},
                                      format="json")
            self.assertEqual(r.status_code, 201, r.content)
            self.assertEqual(list(r.json()), ["id"])
            issue = Issue.objects.get(pk=r.json()["id"])
            self.assertTrue(issue.screenshot.name.endswith(".png"))
            self.assertEqual(issue.screenshot.read(), PNG)
            issue.screenshot.close()
            self.assertEqual((issue.page, issue.device_id, issue.context["app"]), ("Chat", None, "Zinwe app"))
            # A data: URL (what a browser canvas gives) is the same image.
            r = self.as_member().post("/api/member/issues/", {
                "description": "x", "screenshot_b64": "data:image/png;base64," + base64.b64encode(PNG).decode()},
                format="json")
            self.assertEqual(r.status_code, 201, r.content)

    def test_p6_a_bad_or_oversize_screenshot_is_400_and_files_nothing(self) -> None:
        import base64

        before = Issue.objects.count()
        for shot in ("not base64!", base64.b64encode(b"GIF89a....").decode(),
                     base64.b64encode(b"%PDF-1.7 not an image").decode()):
            r = self.as_member().post("/api/member/issues/", {"description": "x", "screenshot_b64": shot},
                                      format="json")
            self.assertEqual(r.status_code, 400, (shot[:12], r.content))
            self.assertIn("screenshot_b64", r.json())
        with override_settings(ZINWE_ISSUE_SCREENSHOT_MAX_BYTES=32):
            r = self.as_member().post("/api/member/issues/", {"description": "x",
                                                               "screenshot_b64": base64.b64encode(PNG).decode()},
                                      format="json")
            self.assertEqual((r.status_code, list(r.json())), (400, ["screenshot_b64"]))
        self.assertEqual(Issue.objects.count(), before)

    def test_p6_member_and_pc_routes_file_the_same_issue(self) -> None:
        """Wave 18 findings 4 and 7: one intake helper; only the app facts differ by route."""
        body = {"kind": "idea", "description": "Dark mode", "page": "Home", "context": {"viewport": "390x844"}}
        mine = Issue.objects.get(pk=self.as_member().post("/api/member/issues/", body, format="json").json()["id"])
        pc = Issue.objects.get(pk=self.as_pc().post("/api/devices/issues/", body, format="json").json()["id"])
        fields = ("owner_id", "member_id", "kind", "source", "description", "page", "contact_ok")
        self.assertEqual([getattr(mine, f) for f in fields], [getattr(pc, f) for f in fields])
        self.assertEqual((mine.context["viewport"], pc.context["viewport"]), ("390x844", "390x844"))
        self.assertEqual((mine.context["app"], pc.context["app"]), ("Zinwe app", "Zinwe window"))
        self.assertEqual((mine.device_id, pc.device_id is not None), (None, True))
        # The server's facts win over a client that sends its own.
        spoof = {"description": "x", "context": {"app": "Fake", "platform": "ios", "app_version": "9.9"}}
        mine = Issue.objects.get(pk=self.as_member().post("/api/member/issues/", spoof, format="json").json()["id"])
        self.assertEqual((mine.context["app"], mine.context["platform"], mine.context["app_version"]),
                         ("Zinwe app", "android", "1.7.0"))

    def test_p6_ten_an_hour_per_member(self) -> None:
        codes = [self.as_member().post("/api/member/issues/", {"description": f"n{i}"}, format="json").status_code
                 for i in range(11)]
        self.assertEqual(codes, [201] * 10 + [429])
        # Priya behind the same IP has her own bucket.
        self.assertEqual(self.as_member(self.priya_token).post("/api/member/issues/", {"description": "x"},
                                                               format="json").status_code, 201)


# --- F1, F3–F6 -------------------------------------------------------------------------------------------------------


class FileTests(_Case):
    def test_f1_and_f2(self) -> None:
        r = self.as_member().get(FILES)
        self.assertEqual(r.json()["send"], "none")
        self.assertEqual(set(r.json()), {"allowed", "max_bytes", "keep_days", "send"})
        r = self.as_member().post(FILES, {"name": "a.pdf", "size": 1, "local_ref": "x"}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "files_need_pc"))

    @override_settings(ZINWE_RELAY_BASE="http://127.0.0.1:8100")
    def test_f3_f6_a_file_in_my_group(self) -> None:
        f, _ = self.file_line()
        r = self.as_member().get(f"{FILES}{f['id']}/")
        self.assertEqual((r.status_code, r.json()["id"], r.json()["mine"]), (200, f["id"], True))
        self.assertEqual(_no_file_urls(r.json()), _no_file_urls(self.as_pc().get(f"{PC_FILES}{f['id']}/").json()))
        ticket = self.as_member().post(f"{FILES}{f['id']}/ticket/", {}, format="json")
        self.assertEqual(ticket.status_code, 200, ticket.content)
        self.assertEqual(set(ticket.json()), {"url", "inline_url", "status_url", "expires_at"})
        self.assertEqual(self.as_member().get(f"{FILES}{f['id']}/thumb/").status_code, 404)  # no preview picture
        # Priya sees it but may not stop it; Karan (his PC shared it) may, from the phone.
        self.assertEqual(self.as_member(self.priya_token).get(f"{FILES}{f['id']}/").json()["mine"], False)
        self.assertEqual(self.as_member(self.priya_token).post(f"{FILES}{f['id']}/stop/", {}, format="json")
                         .status_code, 404)
        r = self.as_member().post(f"{FILES}{f['id']}/stop/", {}, format="json")
        self.assertEqual((r.status_code, r.json()["available"]), (200, False))
        self.assertEqual(self.as_member().post(f"{FILES}{f['id']}/ticket/", {}, format="json").status_code, 410)

    def test_f3_a_file_outside_my_chats_is_404(self) -> None:
        other = chat.create_group(self.owner, "Accounts", "", [self.priya.pk])
        f = self.pc_file(token=self.priya_pc)
        self.as_pc(self.priya_pc).post(f"{PC_CHAT}{other.pk}/messages/", {"body": "", "file_id": f["id"]},
                                       format="json")
        for suffix in ("", "ticket/", "thumb/", "stop/"):
            method = self.as_member().get if suffix in ("", "thumb/") else self.as_member().post
            self.assertEqual(method(f"{FILES}{f['id']}/{suffix}").status_code, 404, suffix)

    def test_line_json_on_the_member_route_points_at_member_file_routes(self) -> None:
        f, _ = self.file_line()
        ChatFile.objects.filter(pk=f["id"]).update(thumb=b"\xff\xd8\xff\xe0" + b"\x00" * 120)
        line = next(x for x in self.as_member().get(f"{CHAT}{self.group.pk}/messages/").json() if x["file"])
        self.assertIn(f"/api/member/chat/files/{f['id']}/thumb/", line["file"]["thumb_url"])
        pc_line = next(x for x in self.as_pc().get(f"{PC_CHAT}{self.group.pk}/messages/").json() if x["file"])
        self.assertIn(f"/api/devices/chat/files/{f['id']}/thumb/", pc_line["file"]["thumb_url"])
        r = self.as_member().get(f"{FILES}{f['id']}/thumb/")
        self.assertEqual((r.status_code, r["Content-Type"]), (200, "image/jpeg"))

    def test_events_for_a_member_carry_member_file_routes(self) -> None:
        import base64

        jpeg = base64.b64encode(b"\xff\xd8\xff\xe0" + b"\x00" * 120).decode()
        r = self.as_pc().post(PC_FILES, {"name": "p.jpg", "size": 2048, "mime": "image/jpeg", "local_ref": "C:\\p.jpg",
                                         "thumb_b64": jpeg}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.clear()
        self.as_member().post(f"{CHAT}{self.group.pk}/messages/", {"body": "", "file_id": r.json()["id"]},
                              format="json")
        new = self.by_subject("chat.message.new")
        self.assertIn("/api/member/chat/files/", new[self.p]["line"]["file"]["thumb_url"])
        self.assertIn("/api/chat/files/", new[self.o]["line"]["file"]["thumb_url"])


# --- the live channel delivers to a member session ---------------------------------------------------------------------


class LiveDeliveryTests(_Case):
    """A member signed in on member web (live socket on a member ticket) gets the lines the member routes make."""

    def test_a_member_socket_gets_team_chat_and_admin_chat_lines(self) -> None:
        from z_live.app import LiveApp, Limits
        from z_live.test_live_app import WS, FakeClock, inline_db, outside_loop, settle

        def ticket(header: str) -> str:
            api = APIClient()
            api.credentials(HTTP_AUTHORIZATION=header)
            return api.post("/api/live/ticket/", {}, format="json").json()["ticket"]

        if not LiveEvent.objects.exists():  # start z_live at a real outbox head (see z_live.test_live_app)
            LiveEvent.objects.create(owner=self.other.owner, recipient=f"o{self.other.owner.pk}",
                                     type="feed.changed", data={"n": 0})
        karan, owner = ticket(f"Member {self.c.member_token}"), ticket(f"Token {self.c.owner_token}")

        async def go() -> None:
            app = LiveApp(limits=Limits(), clock=FakeClock(), run_db=inline_db, background=False)
            await app.start()
            k = WS(app)
            k.auth(karan)
            o = WS(app)
            o.auth(owner)
            await settle()

            def write() -> None:
                api = APIClient()
                api.credentials(HTTP_AUTHORIZATION=f"Member {self.priya_token}")
                api.post(f"{CHAT}{self.group.pk}/messages/", {"body": "Live from Priya"}, format="json")
                api.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
                api.post(ADMIN, {"body": "Live to the owner"}, format="json")

            outside_loop(write)
            await app.pump()
            await settle()
            k_types = [e["type"] for e in k.of("ev")]
            o_types = [e["type"] for e in o.of("ev")]
            self.assertIn("chat.message.new", k_types)
            line = next(e for e in k.of("ev") if e["type"] == "chat.message.new")["data"]["line"]
            self.assertEqual((line["body"], line["by"]["member_id"]), ("Live from Priya", self.priya.pk))
            self.assertIn("admin_chat.message.new", k_types)
            self.assertIn("admin_chat.message.new", o_types)
            self.assertIn("chat.message.new", o_types)
            await k.gone()
            await o.gone()

        asyncio.run(go())


class SettingsTests(_Case):
    def test_dm_switch_off_refuses_a_new_direct_chat(self) -> None:
        ChatSettings.objects.update_or_create(owner=self.owner, defaults={"allow_member_dm": False})
        r = self.as_member().post(f"{CHAT}direct/", {"member_id": self.priya.pk}, format="json")
        self.assertIn(r.status_code, (400, 403))
