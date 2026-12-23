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
        self.clear()
        self.run_in_tx(events.chat_line_new, line, "c-1")
        rows = self.by_subject("chat.message.new")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        for data in rows.values():
            self.assertEqual((data["conversation_id"], data["kind"]), (self.group.pk, "group"))
            self.assertEqual(data["line"]["id"], line.pk)
            self.assertIn("edited_at", data["line"])
            self.assertIsNone(data["line"]["edited_at"])
        self.assertEqual({r.ref for r in self.rows()}, {f"chat:{line.pk}"})
        # core C49: `client_ref` is echoed to its sender only (the owner wrote this line).
        self.assertEqual({s: d["client_ref"] for s, d in rows.items()}, {self.o: "c-1", self.k: None, self.p: None})

    def test_a_member_who_left_gets_nothing(self) -> None:
        self.group.people.filter(member=self.priya).update(left_at=timezone.now())
        line = chat.post(self.group, "after", None)
        self.clear()
        self.run_in_tx(events.chat_line_new, line)
        self.assertEqual(set(self.by_subject("chat.message.new")), {self.o, self.k})

    def test_direct_chat_never_reaches_the_owner(self) -> None:
        self.group  # a shared group lets Karan start a direct chat with Priya
        conv, row = chat.start_direct(self.c.member, self.priya.pk)
        line = chat.post(conv, "just us", self.c.member, row)
        self.clear()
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
        self.clear()
        self.run_in_tx(events.admin_line_new, msg, "r-1")
        rows = self.by_subject("admin_chat.message.new")
        self.assertEqual(set(rows), {self.o, self.k})
        for data in rows.values():
            self.assertEqual((data["member_id"], data["message"]["id"]), (self.c.member.pk, msg.pk))
            self.assertIn("edited_at", data["message"])
        # core C49: `client_ref` is echoed to its sender only (the owner wrote this line).
        self.assertEqual({s: d["client_ref"] for s, d in rows.items()}, {self.o: "r-1", self.k: None})
        self.assertEqual({r.ref for r in self.rows()}, {f"admin:{msg.pk}"})

    def test_an_email_only_line_stays_with_the_owner(self) -> None:
        msg = self.send(Message.Channel.EMAIL)
        self.clear()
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
        self.clear()  # since be-tasks D7 the task chat service emits its own rows (z_devices.test_task_events)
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


# --- wave 3: K3/K4 review fixes ---------------------------------------------------------------------------------------


class MovedMemberTests(_Case):
    """Finding 12 (L53): a member moved to another company keeps `m<id>`; their old company's chats, tasks and admin
    lines must not reach them any more (REST filters `conversation__owner_id=member.owner_id`)."""

    def move_karan(self) -> None:
        from z_devices.models import Member

        Member.objects.filter(pk=self.c.member.pk).update(owner=self.other.owner)
        self.c.member.refresh_from_db()

    def test_old_company_group_lines_tasks_and_admin_lines_skip_the_member(self) -> None:
        from .rooms import members

        group = chat.create_group(self.c.owner, "Design", "", [self.c.member.pk, self.priya.pk])
        task = work_tasks.create_team_task(self.c.owner, [self.c.member, self.priya], "Ship v2")
        message = self.send_to_karan()
        self.move_karan()
        self.clear()
        group.refresh_from_db()
        line = chat.post(group, "after the move", None)
        self.run_in_tx(events.chat_line_new, line)
        self.run_in_tx(events.chat_read, group, None)
        self.run_in_tx(events.chat_conversation_upsert, group, [self.c.member])
        self.run_in_tx(events.task_upsert, task, "updated", None)
        self.run_in_tx(events.task_removed, task, [self.c.member], "unassigned")
        self.run_in_tx(events.admin_line_updated, message)
        self.assertNotIn(self.k, self.subjects())
        self.assertEqual(set(self.subjects(type="chat.message.new")), {self.o, self.p})
        self.assertEqual(set(self.subjects(type="task.upsert")), {self.o, self.p})
        self.assertEqual(self.subjects(type="admin_chat.message.updated"), [self.o])
        # Typing rooms follow the same rule.
        self.assertNotIn(self.k, members(f"g{group.pk}"))
        self.assertNotIn(self.k, members(f"t{task.pk}"))
        self.assertIn(self.p, members(f"g{group.pk}"))

    def send_to_karan(self) -> Message:
        return send_message(self.c.owner, self.c.member, "Hi", "Please check", Message.Severity.INFO)


class AdminLineDeletedTests(_Case):
    """core C45 / DECISIONS L70: `admin_chat.message.deleted {member_id, message_id}`, audience as
    `admin_chat.message.new`; a moved card = deleted for the old member + new for the new one."""

    def test_it_goes_to_the_owner_and_the_lines_member(self) -> None:
        message = send_message(self.c.owner, self.c.member, "Hi", "Please check", Message.Severity.INFO)
        self.clear()
        self.assertEqual(self.run_in_tx(events.admin_line_deleted, message), 2)
        want = {"member_id": self.c.member.pk, "message_id": message.pk}
        self.assertEqual(self.by_subject("admin_chat.message.deleted"), {self.o: want, self.k: want})
        self.assertEqual({r.ref for r in self.rows()}, {f"admin:{message.pk}"})

    def test_an_email_only_line_goes_to_the_owner_only(self) -> None:
        message = Message.objects.create(owner=self.c.owner, member=self.c.member, sender=Message.Sender.OWNER,
                                         channel=Message.Channel.EMAIL, title="Mail", body="x")
        self.clear()
        self.run_in_tx(events.admin_line_deleted, message)
        self.assertEqual(self.subjects(type="admin_chat.message.deleted"), [self.o])

    def test_a_moved_card_is_deleted_for_the_old_member_and_new_for_the_new_one(self) -> None:
        task = work_tasks.create_task(self.c.owner, self.c.member, "Card")
        Message.objects.filter(pk=task.message_id).update(member=self.priya)
        card = Message.objects.get(pk=task.message_id)
        self.clear()
        self.assertEqual(self.run_in_tx(events.admin_card_moved, card, self.c.member.pk), 4)
        self.assertEqual(self.by_subject("admin_chat.message.deleted"),
                         {s: {"member_id": self.c.member.pk, "message_id": card.pk} for s in (self.o, self.k)})
        new = self.by_subject("admin_chat.message.new")
        self.assertEqual(set(new), {self.o, self.p})
        self.assertEqual({d["member_id"] for d in new.values()}, {self.priya.pk})
        self.clear()
        self.assertEqual(self.run_in_tx(events.admin_card_moved, card, self.priya.pk), 0)  # not moved: nothing
        self.assertEqual(self.run_in_tx(events.admin_card_moved, card, None), 0)

    def test_the_private_task_line_guard_applies(self) -> None:
        from unittest import mock

        task = work_tasks.create_task(self.c.owner, self.c.member, "Mine")
        about = send_message(self.c.owner, self.c.member, "Re", "About it", Message.Severity.INFO)
        Message.objects.filter(pk=about.pk).update(about_task=task)
        about.refresh_from_db()
        with mock.patch.object(events, "_is_private_task", side_effect=lambda t: t is not None and t.pk == task.pk):
            with self.assertRaisesMessage(LiveRuleBroken, "privacy guard private_task_line"):
                self.run_in_tx(events.admin_line_deleted, about)

    def test_a_type_outside_the_event_table_is_refused(self) -> None:
        from .publish import EVENT_TYPES, emit

        self.assertIn("admin_chat.message.deleted", EVENT_TYPES)
        with self.assertRaisesMessage(LiveRuleBroken, "not in the event table"):
            self.run_in_tx(emit, self.c.owner.pk, "admin_chat.message.gone", [self.o], lambda _s: {})


class AdminReadGuardTests(_Case):
    """Finding 22: `admin_chat.read` carries guard (c) when one of its lines is about a `private` personal task."""

    def test_a_read_mark_for_a_private_task_line_trips_the_guard(self) -> None:
        from unittest import mock

        task = work_tasks.create_task(self.c.owner, self.c.member, "Mine")
        plain = send_message(self.c.owner, self.c.member, "Hi", "Plain", Message.Severity.INFO)
        about = send_message(self.c.owner, self.c.member, "Re", "About it", Message.Severity.INFO)
        Message.objects.filter(pk=about.pk).update(about_task=task)
        # The v1.7 task fields come with tasks B; the check reads them the same way as `_admin_guard`.
        with mock.patch.object(events, "_is_private_task", side_effect=lambda t: t is not None and t.pk == task.pk):
            self.assertEqual(self.run_in_tx(events.admin_read, self.c.member, "member", "read", [plain.pk]), 2)
            with self.assertRaisesMessage(LiveRuleBroken, "privacy guard private_task_line"):
                self.run_in_tx(events.admin_read, self.c.member, "member", "read", [plain.pk, about.pk])
        self.assertEqual(events._read_guard([plain.pk]), "")


JPEG_B64 = "/9j/4AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" \
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


def _root(value: Any) -> Any:
    """REST answers absolute URLs (`http://testserver/...`); event data is root-relative (core §3.6)."""
    if isinstance(value, dict):
        return {k: _root(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_root(v) for v in value]
    if isinstance(value, str) and value.startswith("http://testserver/"):
        return value[len("http://testserver"):]
    return value


def _member_routes(value: Any) -> Any:
    """The device REST routes as the member routes the events carry (X-12, member-api §2.4)."""
    if isinstance(value, dict):
        return {k: _member_routes(v) for k, v in value.items()}
    if isinstance(value, str) and value.startswith("/api/devices/chat/files/"):
        return "/api/member/chat/files/" + value[len("/api/devices/chat/files/"):]
    return value


class GoldenCompareTests(_Case):
    """Finding 7 (core §10.1 `emit`): each viewer's event payload equals the REST JSON that viewer gets, for a chat
    line with a file, a system line (member wording) and an admin chat line with a file. A member's file routes are
    the member ones (the device REST answer with `/api/member/chat/files/`), and `mine` is from their side."""

    def setUp(self) -> None:
        from rest_framework.test import APIClient

        super().setUp()
        self.api = APIClient()

    def as_owner(self) -> None:
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")

    def as_pc(self) -> None:
        self.api.credentials(HTTP_AUTHORIZATION=f"Device {self.c.device_token}")

    def owner_file(self, name: str = "Quote.pdf") -> str:
        self.as_owner()
        r = self.api.post("/api/chat/files/", {"name": name, "size": 2048, "mime": "application/pdf",
                                               "local_ref": f"C:\\Docs\\{name}", "browser_id": "br-7f3a9c21e5",
                                               "thumb_b64": JPEG_B64}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["id"]

    def line_of(self, lines: list[dict[str, Any]], line_id: int) -> dict[str, Any]:
        return _root(next(x for x in lines if x["id"] == line_id))

    def test_group_line_with_a_file_and_the_system_line(self) -> None:
        group = chat.create_group(self.c.owner, "Design", "", [self.c.member.pk, self.priya.pk])
        file_id = self.owner_file()
        self.as_owner()
        posted = self.api.post(f"/api/chat/groups/{group.pk}/messages/", {"body": "Final", "file_id": file_id},
                               format="json")
        self.assertEqual(posted.status_code, 201, posted.content)
        system = ChatMessage.objects.filter(conversation=group, system=True).first()
        file_line = ChatMessage.objects.get(pk=posted.json()["id"])
        self.clear()
        for line in (system, file_line):
            self.run_in_tx(events.chat_line_new, line)
        owner_rest = self.api.get(f"/api/chat/groups/{group.pk}/messages/").json()
        self.as_pc()
        member_rest = self.api.get(f"/api/devices/chat/{group.pk}/messages/").json()
        for line in (system, file_line):
            rows = {r.recipient: r.data["line"] for r in self.rows(type="chat.message.new", ref=f"chat:{line.pk}")}
            owner_event, member_event = dict(rows[self.o]), dict(rows[self.k])
            self.assertIsNone(owner_event["edited_at"])
            self.assertIsNone(member_event["edited_at"])
            self.assertEqual(owner_event, self.line_of(owner_rest, line.pk))
            self.assertEqual(member_event, _member_routes(self.line_of(member_rest, line.pk)))
        system_rows = {r.recipient: r.data["line"] for r in self.rows(ref=f"chat:{system.pk}")}
        self.assertTrue(system_rows[self.o]["body"].startswith("You made the group"))
        self.assertTrue(system_rows[self.k]["body"].startswith("Ananya made the group"))
        files = {r.recipient: r.data["line"]["file"] for r in self.rows(ref=f"chat:{file_line.pk}")}
        self.assertEqual((files[self.o]["mine"], files[self.k]["mine"]), (True, False))
        self.assertTrue(files[self.o]["thumb_url"].startswith("/api/chat/files/"))
        self.assertTrue(files[self.k]["thumb_url"].startswith("/api/member/chat/files/"))

    def test_admin_chat_line_with_a_file(self) -> None:
        file_id = self.owner_file("Brief.pdf")
        self.as_owner()
        posted = self.api.post(f"/api/devices/members/{self.c.member.pk}/message/",
                               {"title": "", "body": "Read this", "file_id": file_id}, format="json")
        self.assertEqual(posted.status_code, 201, posted.content)
        message_id = posted.json()["id"]
        # The REST reads stamp delivered / seen; read once so the state is settled, then render, then compare.
        self.api.get(f"/api/devices/members/{self.c.member.pk}/messages/")
        self.as_pc()
        self.api.get("/api/devices/messages/")
        self.clear()
        self.run_in_tx(events.admin_line_new, Message.objects.get(pk=message_id))
        member_rest = self.api.get("/api/devices/messages/").json()
        self.as_owner()
        owner_rest = self.api.get(f"/api/devices/members/{self.c.member.pk}/messages/").json()
        rows = {r.recipient: r.data["message"] for r in self.rows(type="admin_chat.message.new")}
        owner_event, member_event = dict(rows[self.o]), dict(rows[self.k])
        self.assertIsNone(owner_event["edited_at"])
        self.assertIsNone(member_event["edited_at"])
        self.assertEqual(owner_event, self.line_of(owner_rest, message_id))
        self.assertEqual(member_event, _member_routes(self.line_of(member_rest, message_id)))
        self.assertTrue(member_event["file"]["thumb_url"].startswith("/api/member/chat/files/"))
        self.assertEqual((owner_event["file"]["mine"], member_event["file"]["mine"]), (True, False))
