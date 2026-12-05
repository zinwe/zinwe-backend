"""
BE-01 K3: the `events.py` helpers (contract `core.md` §3.7, §3.14; `tasks.md` §8): who gets each event and what each
viewer's row holds (the same JSON REST gives that viewer, member file routes, `edited_at`).
"""
from __future__ import annotations

from typing import Any

from django.db import transaction
from django.utils import timezone

from z_chat import services as chat
from z_chat.models import ChatMessage
from z_devices import work_tasks
from z_devices.models import Message
from z_devices.services import send_message

from . import events
from ._testing import LiveCase
from .publish import LiveRuleBroken


class _Case(LiveCase):
    def setUp(self) -> None:
        super().setUp()
        self.o = f"o{self.c.owner.pk}"
        self.k = f"m{self.c.member.pk}"
        self.p = f"m{self.priya.pk}"

    def run_in_tx(self, fn: Any, *args: Any, **kw: Any) -> int:
        with transaction.atomic():
            return fn(*args, **kw)

    def by_subject(self, type: str) -> dict[str, Any]:
        return {r.recipient: r.data for r in self.rows(type=type)}


class ChatEventTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.group = chat.create_group(self.c.owner, "Design", "", [self.c.member.pk, self.priya.pk])

    def test_group_line_goes_to_the_owner_and_everyone_in_it(self) -> None:
        line = chat.post(self.group, "hello team", None)
        self.run_in_tx(events.chat_line_new, line, "c-1")
        rows = self.by_subject("chat.message.new")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        for data in rows.values():
            self.assertEqual((data["conversation_id"], data["kind"], data["client_ref"]), (self.group.pk, "group", "c-1"))
            self.assertEqual(data["line"]["id"], line.pk)
            self.assertIn("edited_at", data["line"])
            self.assertIsNone(data["line"]["edited_at"])
        self.assertEqual({r.ref for r in self.rows()}, {f"chat:{line.pk}"})

    def test_a_member_who_left_gets_nothing(self) -> None:
        self.group.people.filter(member=self.priya).update(left_at=timezone.now())
        line = chat.post(self.group, "after", None)
        self.run_in_tx(events.chat_line_new, line)
        self.assertEqual(set(self.by_subject("chat.message.new")), {self.o, self.k})

    def test_direct_chat_never_reaches_the_owner(self) -> None:
        self.group  # a shared group lets Karan start a direct chat with Priya
        conv, row = chat.start_direct(self.c.member, self.priya.pk)
        line = chat.post(conv, "just us", self.c.member, row)
        self.run_in_tx(events.chat_line_new, line)
        self.run_in_tx(events.chat_read, conv, self.c.member)
        self.run_in_tx(events.chat_conversation_upsert, conv)
        self.assertEqual(set(self.subjects()), {self.k, self.p})
        self.assertFalse(any(s.startswith("o") for s in self.subjects()))

    def test_deleting_a_line_sends_the_event_and_scrubs_earlier_rows(self) -> None:
        line = chat.post(self.group, "secret", None)
        reply = chat.post(self.group, "re", None, reply_to_id=line.pk)
        self.run_in_tx(events.chat_line_new, line)
        self.run_in_tx(events.chat_line_new, reply)
        self.run_in_tx(events.chat_conversation_upsert, self.group)
        ChatMessage.objects.filter(pk=line.pk).update(deleted_at=timezone.now())
        line.refresh_from_db()
        self.run_in_tx(events.chat_line_deleted, line)
        for row in self.rows(type="chat.message.new", ref=f"chat:{line.pk}"):
            self.assertEqual(row.data["line"]["body"], "")
        deleted = self.by_subject("chat.message.deleted")
        self.assertEqual(set(deleted), {self.o, self.k, self.p})
        self.assertEqual(deleted[self.k]["line_id"], line.pk)
        for row in self.rows(type="chat.message.new", ref=f"chat:{reply.pk}"):
            quoted = row.data["line"].get("reply_to")
            if isinstance(quoted, dict):
                self.assertNotEqual(quoted.get("body"), "secret")

    def test_read_marks_and_conversation_rows(self) -> None:
        self.run_in_tx(events.chat_read, self.group, None)
        rows = self.by_subject("chat.read")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        self.assertEqual(rows[self.k]["reader"]["kind"], "owner")
        self.run_in_tx(events.chat_conversation_upsert, self.group)
        conv = self.by_subject("chat.conversation.upsert")
        self.assertEqual(set(conv), {self.o, self.k, self.p})
        self.assertEqual(conv[self.o]["conversation"]["id"], self.group.pk)
        self.assertEqual(conv[self.k]["conversation"]["id"], self.group.pk)

    def test_removed_reaches_the_owner_only_on_delete(self) -> None:
        self.run_in_tx(events.chat_conversation_removed, self.group, [self.priya], "removed")
        self.assertEqual(self.subjects(type="chat.conversation.removed"), [self.p])
        self.run_in_tx(events.chat_conversation_removed, self.group, [self.c.member, self.priya], "deleted")
        self.assertEqual(self.subjects(type="chat.conversation.removed")[1:], [self.o, self.k, self.p])

    def test_settings_go_to_the_owner_and_active_members(self) -> None:
        self.priya.is_active = False
        self.priya.save(update_fields=["is_active"])
        self.run_in_tx(events.chat_settings, self.c.owner)
        rows = self.by_subject("chat.settings")
        self.assertEqual(set(rows), {self.o, self.k})
        self.assertEqual(set(rows[self.o]), {"allow_member_dm", "allow_files"})


class AdminChatEventTests(_Case):
    def send(self, channel: str = Message.Channel.CHAT, **kw: Any) -> Message:
        return send_message(self.c.owner, self.c.member, "Hi", "Please check", Message.Severity.INFO, channel, **kw)

    def test_a_line_goes_to_the_owner_and_that_member(self) -> None:
        msg = self.send()
        self.run_in_tx(events.admin_line_new, msg, "r-1")
        rows = self.by_subject("admin_chat.message.new")
        self.assertEqual(set(rows), {self.o, self.k})
        for data in rows.values():
            self.assertEqual((data["member_id"], data["client_ref"], data["message"]["id"]),
                             (self.c.member.pk, "r-1", msg.pk))
            self.assertIn("edited_at", data["message"])
        self.assertEqual({r.ref for r in self.rows()}, {f"admin:{msg.pk}"})

    def test_an_email_only_line_stays_with_the_owner(self) -> None:
        msg = self.send(Message.Channel.EMAIL)
        self.run_in_tx(events.admin_line_updated, msg)
        self.assertEqual(self.subjects(), [self.o])

    def test_read_marks(self) -> None:
        self.assertEqual(self.run_in_tx(events.admin_read, self.c.member, "member", "read", []), 0)
        self.run_in_tx(events.admin_read, self.c.member, "member", "read", [3, 2, 3])
        rows = self.by_subject("admin_chat.read")
        self.assertEqual(set(rows), {self.o, self.k})
        self.assertEqual(rows[self.o]["ids"], [2, 3])

    def test_a_private_task_line_never_reaches_the_owner(self) -> None:
        task = work_tasks.create_task(self.c.owner, self.c.member, "Mine")
        task.kind, task.visibility = "personal", "private"  # the v1.7 fields (tasks B); set here on the instance
        msg = self.send()
        msg.about_task = task
        msg.about_task_id = task.pk
        with self.assertRaisesMessage(LiveRuleBroken, "privacy guard private_task_line"):
            self.run_in_tx(events.admin_line_new, msg)


class TaskEventTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.task = work_tasks.create_team_task(self.c.owner, [self.c.member, self.priya], "Ship v2")

    def test_upsert_goes_to_the_owner_and_every_person(self) -> None:
        self.run_in_tx(events.task_upsert, self.task, "created", None)
        rows = self.by_subject("task.upsert")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        for data in rows.values():
            self.assertEqual((data["task_id"], data["reason"], data["task"]["id"]), (self.task.pk, "created", self.task.pk))
        self.assertEqual({r.ref for r in self.rows()}, {f"task:{self.task.pk}"})

    def test_a_private_personal_task_is_member_only_and_guarded(self) -> None:
        self.task.kind, self.task.visibility = "personal", "private"
        self.assertEqual(events.task_audience(self.task), [self.k, self.p])
        self.run_in_tx(events.task_upsert, self.task, "updated", None)
        self.assertEqual(set(self.subjects()), {self.k, self.p})
        self.task.visibility = "owner_can_read"
        self.assertEqual(events.task_audience(self.task)[0], self.o)

    def test_removed_reaches_the_owner_only_on_delete(self) -> None:
        self.run_in_tx(events.task_removed, self.task, [self.priya], "unassigned")
        self.assertEqual(self.subjects(), [self.p])
        self.run_in_tx(events.task_removed, self.task, [self.c.member], "deleted")
        self.assertEqual(self.subjects()[1:], [self.o, self.k])

    def test_placed_goes_to_that_viewer_only(self) -> None:
        self.run_in_tx(events.task_placed, self.task, self.priya, "today")
        self.run_in_tx(events.task_placed, self.task, None, "later")
        self.assertEqual([(r.recipient, r.data["board"]) for r in self.rows()], [(self.p, "today"), (self.o, "later")])

    def test_thread_line_and_read(self) -> None:
        line = work_tasks.post_task_chat(self.task, "on it", self.priya)
        self.run_in_tx(events.task_chat_line, line)
        rows = self.by_subject("task.chat.message.new")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        self.assertEqual(rows[self.o]["line"]["body"], "on it")
        self.assertEqual({r.ref for r in self.rows()}, {f"admin:{line.pk}"})
        self.run_in_tx(events.task_chat_read, self.task, self.priya)
        self.assertEqual(self.by_subject("task.chat.read")[self.o]["reader"]["member_id"], self.priya.pk)

    def test_the_task_json_seam(self) -> None:
        seen: list[Any] = []

        def fake(task: Any, request: Any, viewer: int | None) -> dict[str, Any]:
            seen.append(viewer)
            return {"id": task.pk, "viewer": viewer}

        original = events.task_json
        events.task_json = fake
        try:
            self.run_in_tx(events.task_upsert, self.task, "updated", None)
        finally:
            events.task_json = original
        self.assertEqual(sorted(seen, key=lambda v: v or 0), [None, self.c.member.pk, self.priya.pk])
        self.assertEqual(self.by_subject("task.upsert")[self.p]["task"], {"id": self.task.pk, "viewer": self.priya.pk})


class ControlEventTests(_Case):
    def test_controls_write_without_an_outer_transaction(self) -> None:
        events.session_revoked(self.c.owner.pk, self.k, ["s1"], "signed_out")
        events.member_closed(self.c.member, "removed")
        events.company_closed(self.c.owner.pk, "blocked")
        events.live_off(self.c.owner.pk)
        events.company_closed(self.c.owner.pk, "deleted")  # NOTIFY only
        self.assertEqual([(r.recipient, r.type, r.data) for r in self.rows()], [
            (self.k, "session.revoked", {"sids": ["s1"], "reason": "signed_out"}),
            (self.k, "member.closed", {"reason": "removed"}),
            (self.o, "company.closed", {"reason": "blocked"}),
            (self.o, "live.off", {"reason": "live_off"}),
        ])

    def test_feed_changed(self) -> None:
        self.run_in_tx(events.feed_changed, self.c.owner.pk, ["alert", "alert", "leave"])
        self.assertEqual([(r.recipient, r.data) for r in self.rows()], [(self.o, {"kinds": ["alert", "leave"]})])
