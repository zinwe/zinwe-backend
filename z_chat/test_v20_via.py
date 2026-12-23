"""
v2.0 WA-01 (specs/v20.md V8, core §3.7 G4, core C49): the `via` label and the stored, 10-minute `client_ref` dedupe.

C49 (2026-12-22, later than the v20 spec) wins over V8's body: `client_ref` keeps its v1.7 rule (`^[A-Za-z0-9_.:-]{1,64}$`,
not a UUID), the same sender repeating it within 10 minutes gets 200 with the line already made (no new row, event or
push), another sender's same ref is just a new line, and `GET /api/app/version/` says `chat_client_ref_dedupe: true`.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from z_apps._testing import make_company
from z_devices import work_tasks
from z_devices.models import Message, Task
from z_live import switch
from z_live.models import LiveEvent

from . import services as chat
from .models import ChatMessage

VIA_ERROR = 'Use "whatsapp" or leave it out.'


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class _Case(TestCase):
    def setUp(self) -> None:
        from django.core.cache import cache

        cache.clear()
        switch.clear_cache()
        self.c = make_company("acme")
        self.owner, self.karan = self.c.owner, self.c.member
        self.group = chat.create_group(self.owner, "Design", "", [self.karan.pk])
        LiveEvent.objects.all().delete()
        self.api = APIClient()

    def as_owner(self, method: str, path: str, body: Any = None) -> Any:
        return getattr(self.api, method)(path, body, format="json", HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")

    def pc(self, method: str, path: str, body: Any = None) -> Any:
        return getattr(self.api, method)(path, body, format="json", HTTP_AUTHORIZATION=f"Device {self.c.device_token}")

    def events(self, type: str) -> list[LiveEvent]:
        return list(LiveEvent.objects.filter(type=type).order_by("id"))


class GroupLineTests(_Case):
    def path(self) -> str:
        return f"/api/chat/groups/{self.group.pk}/messages/"

    def test_via_round_trips_in_the_answer_the_event_and_reads(self) -> None:
        r = self.as_owner("post", self.path(), {"body": "Sent from my phone", "via": "whatsapp"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["via"], "whatsapp")
        lines = [e.data["line"] for e in self.events("chat.message.new")]
        self.assertTrue(lines)
        self.assertEqual({line["via"] for line in lines}, {"whatsapp"})
        page = self.as_owner("get", self.path()).json()
        self.assertEqual(page[-1]["via"], "whatsapp")
        # An old client sends nothing: "".
        r = self.as_owner("post", self.path(), {"body": "plain"})
        self.assertEqual((r.status_code, r.json()["via"]), (201, ""))

    def test_a_bad_via_is_400(self) -> None:
        r = self.as_owner("post", self.path(), {"body": "x", "via": "telegram"})
        self.assertEqual((r.status_code, r.json()), (400, {"via": [VIA_ERROR]}))
        r = self.as_owner("post", self.path(), {"body": "x", "client_ref": "not ok!"})
        self.assertEqual(r.status_code, 400)
        self.assertFalse(ChatMessage.objects.filter(body="x").exists())

    def test_the_same_client_ref_twice_makes_one_line(self) -> None:
        first = self.as_owner("post", self.path(), {"body": "hello", "client_ref": "c-1"})
        self.assertEqual(first.status_code, 201)
        n_events = len(self.events("chat.message.new"))
        again = self.as_owner("post", self.path(), {"body": "hello", "client_ref": "c-1"})
        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual((again.json()["id"], again.json()["client_ref"]), (first.json()["id"], "c-1"))
        self.assertEqual(ChatMessage.objects.filter(client_ref="c-1").count(), 1)
        self.assertEqual(len(self.events("chat.message.new")), n_events)  # no new event

    def test_after_10_minutes_or_from_another_sender_it_is_a_new_line(self) -> None:
        first = self.as_owner("post", self.path(), {"body": "hello", "client_ref": "c-2"})
        ChatMessage.objects.filter(pk=first.json()["id"]).update(created_at=timezone.now() - timedelta(minutes=11))
        later = self.as_owner("post", self.path(), {"body": "hello", "client_ref": "c-2"})
        self.assertEqual(later.status_code, 201)
        self.assertNotEqual(later.json()["id"], first.json()["id"])
        # Karan's PC sends the same ref: his own line (a ref is matched per sender).
        mine = self.pc("post", f"/api/devices/chat/{self.group.pk}/messages/", {"body": "me", "client_ref": "c-2"})
        self.assertEqual(mine.status_code, 201, mine.content)
        self.assertEqual(ChatMessage.objects.filter(client_ref="c-2").count(), 3)

    def test_a_pc_repeat_is_deduped_and_the_pc_route_has_no_via(self) -> None:
        path = f"/api/devices/chat/{self.group.pk}/messages/"
        first = self.pc("post", path, {"body": "on it", "client_ref": "pc-1", "via": "whatsapp"})
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.json()["via"], "")  # the Windows routes ignore `via`
        again = self.pc("post", path, {"body": "on it", "client_ref": "pc-1"})
        self.assertEqual((again.status_code, again.json()["id"]), (200, first.json()["id"]))


class AdminChatTests(_Case):
    def path(self) -> str:
        return f"/api/devices/members/{self.karan.pk}/message/"

    def test_owner_line_via_and_dedupe(self) -> None:
        r = self.as_owner("post", self.path(), {"title": "Note", "body": "From WhatsApp", "via": "whatsapp",
                                             "client_ref": "a-1"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["via"], "whatsapp")
        rows = self.events("admin_chat.message.new")
        self.assertEqual({e.data["message"]["via"] for e in rows}, {"whatsapp"})
        again = self.as_owner("post", self.path(), {"title": "Note", "body": "From WhatsApp", "client_ref": "a-1"})
        self.assertEqual((again.status_code, again.json()["id"]), (200, r.json()["id"]))
        self.assertEqual(Message.objects.filter(client_ref="a-1").count(), 1)
        self.assertEqual(len(self.events("admin_chat.message.new")), len(rows))
        bad = self.as_owner("post", self.path(), {"title": "Note", "body": "x", "via": "sms"})
        self.assertEqual((bad.status_code, bad.json()), (400, {"via": [VIA_ERROR]}))

    def test_a_pc_reply_repeat_is_deduped(self) -> None:
        first = self.pc("post", "/api/devices/messages/", {"body": "ok", "client_ref": "r-1"})
        self.assertEqual(first.status_code, 201, first.content)
        again = self.pc("post", "/api/devices/messages/", {"body": "ok", "client_ref": "r-1"})
        self.assertEqual((again.status_code, again.json()["id"]), (200, first.json()["id"]))
        self.assertEqual(Message.objects.filter(client_ref="r-1").count(), 1)
        # The owner's same ref is a different sender: a new line.
        mine = self.as_owner("post", self.path(), {"title": "Note", "body": "ok", "client_ref": "r-1"})
        self.assertEqual(mine.status_code, 201)

    def test_an_old_post_without_the_keys(self) -> None:
        r = self.as_owner("post", self.path(), {"title": "Note", "body": "plain"})
        self.assertEqual((r.status_code, r.json()["via"]), (201, ""))
        self.assertIsNone(Message.objects.get(pk=r.json()["id"]).client_ref)


class TaskChatAndShareTests(_Case):
    def test_task_chat_via(self) -> None:
        task = work_tasks.create_task(self.owner, self.karan, "Banner")
        LiveEvent.objects.all().delete()
        r = self.as_owner("post", f"/api/tasks/{task.pk}/chat/", {"body": "see this", "via": "whatsapp"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["via"], "whatsapp")
        lines = [e.data["line"] for e in self.events("task.chat.message.new")]
        self.assertEqual({line["via"] for line in lines}, {"whatsapp"})
        bad = self.as_owner("post", f"/api/tasks/{task.pk}/chat/", {"body": "x", "via": "x"})
        self.assertEqual(bad.status_code, 400)

    def test_a_task_from_a_share_keeps_the_app(self) -> None:
        body = {"title": "From a share", "who": {"member_ids": [self.karan.pk]},
                "source": {"kind": "share", "app": "whatsapp"}}
        r = self.as_owner("post", "/api/tasks/", body)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["source"], {"kind": "share", "id": None, "url": "", "app": "whatsapp"})
        self.assertEqual(Task.objects.get(pk=r.json()["id"]).source_app, "whatsapp")
        body["source"] = {"kind": "share", "app": "telegram"}
        self.assertEqual(self.as_owner("post", "/api/tasks/", body).status_code, 400)
        body["source"] = {"kind": "page", "url": "https://zinwe.io"}  # other kinds have no `app`
        r = self.as_owner("post", "/api/tasks/", body)
        self.assertNotIn("app", r.json()["source"])

    def test_the_version_check_says_dedupe_is_on(self) -> None:
        r = self.api.get("/api/app/version/?app=zinwe&platform=android&version=2.0.0")
        self.assertIs(r.json()["chat_client_ref_dedupe"], True)
