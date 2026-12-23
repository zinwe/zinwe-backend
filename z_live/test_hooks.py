"""
CHAT-02 K5: the chat and admin chat write paths call `z_live.events.*` inside their saving transaction (contract
`core.md` §3.14 "Where to call them", §3.7; DECISIONS L7, L10). Each test goes through the real service or REST path
and reads the outbox rows it left.
"""
from __future__ import annotations

from typing import Any
from unittest import mock

from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from z_chat import files as chat_files
from z_chat import services as chat
from z_chat.models import ChatMessage, ChatSettings, ConversationMember
from z_devices import services as device_services
from z_devices import work_tasks
from z_devices.models import Member, Message, Task

from . import switch
from ._testing import LiveCase
from .models import LiveEvent

JPEG_B64 = "/9j/4AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA" \
    "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="


class _Case(LiveCase):
    def setUp(self) -> None:
        super().setUp()
        self.o = f"o{self.c.owner.pk}"
        self.k = f"m{self.c.member.pk}"
        self.p = f"m{self.priya.pk}"
        self.api = APIClient()

    def as_owner(self) -> None:
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")

    def as_pc(self) -> None:
        self.api.credentials(HTTP_AUTHORIZATION=f"Device {self.c.device_token}")

    def by_subject(self, type: str, **filters: Any) -> dict[str, Any]:
        return {r.recipient: r.data for r in self.rows(type=type, **filters)}

    def types(self) -> list[str]:
        return [r.type for r in self.rows()]


# --- team chat (z_chat.services) -------------------------------------------------------------------------------------


class TeamChatHookTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.group = chat.create_group(self.c.owner, "Design", "", [self.c.member.pk, self.priya.pk])

    def test_making_a_group_sends_the_group_then_its_first_line(self) -> None:
        self.assertEqual(self.types()[:3], ["chat.conversation.upsert"] * 3)
        self.assertEqual(set(self.by_subject("chat.conversation.upsert")), {self.o, self.k, self.p})
        new = self.by_subject("chat.message.new")
        self.assertEqual(set(new), {self.o, self.k, self.p})
        self.assertTrue(new[self.o]["line"]["system"])
        self.assertTrue(new[self.k]["line"]["body"].startswith("Ananya made the group"))  # the member wording

    def test_an_owner_post_echoes_client_ref_in_the_answer_and_the_event(self) -> None:
        self.clear()
        self.as_owner()
        r = self.api.post(f"/api/chat/groups/{self.group.pk}/messages/", {"body": "hello", "client_ref": "c-17"},
                          format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["client_ref"], "c-17")
        rows = self.by_subject("chat.message.new")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        for data in rows.values():
            self.assertEqual((data["kind"], data["line"]["id"]), ("group", r.json()["id"]))
        # core C49 (wave 17 finding 20): echoed to its sender only; the other subjects' rows say null.
        self.assertEqual({s: d["client_ref"] for s, d in rows.items()}, {self.o: "c-17", self.k: None, self.p: None})
        # v2.0 (core C49): now stored, so a repeat within 10 minutes answers the same line (z_chat test_v20_via).
        self.assertEqual(ChatMessage.objects.get(pk=r.json()["id"]).client_ref, "c-17")
        # Without one, the answer has no key (older clients) and the event says null.
        self.clear()
        r = self.api.post(f"/api/chat/groups/{self.group.pk}/messages/", {"body": "again"}, format="json")
        self.assertNotIn("client_ref", r.json())
        self.assertIsNone(self.by_subject("chat.message.new")[self.k]["client_ref"])

    def test_a_member_post_from_the_pc_goes_out_and_a_bad_client_ref_is_refused(self) -> None:
        self.clear()
        self.as_pc()
        r = self.api.post(f"/api/devices/chat/{self.group.pk}/messages/", {"body": "from Karan", "client_ref": "u-1"},
                          format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["client_ref"], "u-1")
        rows = self.by_subject("chat.message.new")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        # core C49: only the sender (Karan's subject) sees his `client_ref`.
        self.assertEqual({s: d["client_ref"] for s, d in rows.items()}, {self.o: None, self.k: "u-1", self.p: None})
        for bad in ("x" * 65, "no spaces", "<b>"):
            r = self.api.post(f"/api/devices/chat/{self.group.pk}/messages/", {"body": "x", "client_ref": bad},
                              format="json")
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn("client_ref", r.json())

    def test_edit_sends_the_line_with_edited_at_as_rest_shows_it(self) -> None:
        line = chat.post(self.group, "typo", None)
        self.clear()
        self.as_owner()
        r = self.api.patch(f"/api/chat/groups/{self.group.pk}/messages/{line.pk}/", {"body": "fixed"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        rows = self.by_subject("chat.message.edited")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        line.refresh_from_db()
        self.assertIsNotNone(line.edited_at)
        self.assertEqual(rows[self.o]["line"]["edited_at"], r.json()["edited_at"])
        self.assertTrue(rows[self.k]["line"]["edited"])
        self.assertEqual(rows[self.k]["line"]["body"], "fixed")
        rest = self.api.get(f"/api/chat/groups/{self.group.pk}/messages/").json()
        self.assertEqual(next(x for x in rest if x["id"] == line.pk)["edited_at"], r.json()["edited_at"])

    def test_rest_lines_carry_edited_at_null_until_edited(self) -> None:
        chat.post(self.group, "plain", None)
        self.as_owner()
        rest = self.api.get(f"/api/chat/groups/{self.group.pk}/messages/").json()
        self.assertTrue(all("edited_at" in x and x["edited_at"] is None for x in rest))

    def test_delete_sends_the_event_and_blanks_the_text_in_earlier_rows(self) -> None:
        line = chat.post(self.group, "secret plan", None)
        reply = chat.post(self.group, "noted", None, reply_to_id=line.pk)
        chat.delete(line, None)
        self.assertEqual(set(self.by_subject("chat.message.deleted")), {self.o, self.k, self.p})
        for row in self.rows(ref=f"chat:{line.pk}", type="chat.message.new"):
            self.assertEqual(row.data["line"]["body"], "")
        for row in self.rows(ref=f"chat:{reply.pk}", type="chat.message.new"):
            self.assertEqual(row.data["line"]["reply_to"]["body"], "")
        self.assertNotIn("secret plan", str([r.data for r in LiveEvent.objects.all()]))

    def test_read_marks_owner_member_and_read_all(self) -> None:
        chat.post(self.group, "Morning", self.c.member, self.group.people.get(member=self.c.member))
        self.clear()
        chat.mark_read(self.group, None)
        rows = self.by_subject("chat.read")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        self.assertEqual(rows[self.p]["reader"]["kind"], "owner")
        self.assertIsNotNone(rows[self.p]["read_at"])
        self.clear()
        row = self.group.people.get(member=self.priya)
        chat.mark_read(self.group, row)
        rows = self.by_subject("chat.read")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        row.refresh_from_db()
        self.assertEqual(rows[self.o]["reader"], {"kind": "member", "member_id": self.priya.pk, "name": "Priya Shah"})
        self.assertEqual(rows[self.o]["read_at"], row.last_read_at.isoformat().replace("+00:00", "Z"))
        self.clear()
        other = chat.create_group(self.c.owner, "Sales", "", [self.priya.pk])
        chat.post(self.group, "Ready", self.priya, self.group.people.get(member=self.priya))
        chat.post(other, "Done", self.priya, other.people.get(member=self.priya))
        self.clear()
        self.as_owner()
        self.assertEqual(self.api.post("/api/chat/read-all/").status_code, 200)
        self.assertEqual(sorted(r.data["conversation_id"] for r in self.rows(type="chat.read", recipient=self.o)),
                         sorted([self.group.pk, other.pk]))

    def test_a_read_mark_with_nothing_new_sends_nothing(self) -> None:
        row = self.group.people.get(member=self.priya)
        chat.mark_read(self.group, None)
        chat.mark_read(self.group, row)
        self.clear()
        # A thread reload or a poll marks again: the ticks did not move, so no N+1 rows.
        chat.mark_read(self.group, None)
        chat.mark_read(self.group, row)
        self.as_owner()
        self.assertEqual(self.api.post("/api/chat/read-all/").status_code, 200)
        self.assertEqual(self.rows(), [])
        # The marks still move in the database.
        before = row.last_read_at
        row.refresh_from_db()
        self.assertGreaterEqual(row.last_read_at, before)
        # A new line: the next mark of each side goes out again, read-all only for the group that had it.
        other = chat.create_group(self.c.owner, "Sales", "", [self.priya.pk])
        chat.mark_read(other, None)
        chat.post(self.group, "One more thing", self.c.member, self.group.people.get(member=self.c.member))
        self.clear()
        chat.mark_read(self.group, row)
        self.assertEqual(set(self.by_subject("chat.read")), {self.o, self.k, self.p})
        self.clear()
        self.assertEqual(self.api.post("/api/chat/read-all/").status_code, 200)
        self.assertEqual([r.data["conversation_id"] for r in self.rows(type="chat.read", recipient=self.o)],
                         [self.group.pk])

    def test_rename_remove_and_pin(self) -> None:
        self.clear()
        chat.update_group(self.c.owner, self.group, {"name": "Design team", "member_ids": [self.c.member.pk]})
        self.assertEqual(self.subjects(type="chat.conversation.removed"), [self.p])
        self.assertEqual(self.by_subject("chat.conversation.removed")[self.p]["reason"], "removed")
        upsert = self.by_subject("chat.conversation.upsert")
        self.assertEqual(set(upsert), {self.o, self.k})
        self.assertEqual(upsert[self.o]["conversation"]["name"], "Design team")
        self.assertEqual(len(self.rows(type="chat.message.new", recipient=self.o)), 2)  # renamed + removed lines
        self.clear()
        chat.update_group(self.c.owner, self.group, {"pinned": True, "muted": True})  # the owner's own flags (G2)
        # v1.8 G2 (core C47 A1): only `chat.prefs`, only to the owner; the group's JSON did not change for anyone.
        self.assertEqual([(r.type, r.recipient) for r in self.rows()], [("chat.prefs", self.o)])
        self.assertEqual(self.rows()[0].data, {"pins": [f"g{self.group.pk}"], "muted": [f"g{self.group.pk}"],
                                               "marked": []})

    def test_deleting_a_group_tells_everyone_and_scrubs_its_lines(self) -> None:
        line = chat.post(self.group, "for the group only", None)
        self.clear()
        chat.delete_group(self.c.owner, self.group)
        rows = self.by_subject("chat.conversation.removed")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        self.assertEqual(rows[self.o]["reason"], "deleted")
        self.assertFalse(ChatMessage.objects.filter(pk=line.pk).exists())

    def test_deleting_a_group_also_tells_people_removed_in_the_last_30_days(self) -> None:
        chat.update_group(self.c.owner, self.group, {"member_ids": [self.c.member.pk]})  # Priya removed today
        self.assertIn(self.group.pk, [c.pk for c, _ in chat.conversations_for_member(self.priya)])  # read-only
        gone = Member.objects.create(owner=self.c.owner, name="Ravi Old", email="ravi@acme.in")
        ConversationMember.objects.create(conversation=self.group, member=gone,
                                          joined_at=timezone.now() - timedelta(days=60),
                                          left_at=timezone.now() - chat.KEEP_READ_ONLY - timedelta(days=1))
        group_id = self.group.pk
        self.clear()
        chat.delete_group(self.c.owner, self.group)
        removed = self.by_subject("chat.conversation.removed")
        self.assertEqual(set(removed), {self.o, self.k, self.p})  # not Ravi: he no longer lists it
        self.assertEqual(removed[self.p], {"conversation_id": group_id, "reason": "deleted"})

    def test_deleting_a_group_blanks_rows_written_before_it(self) -> None:
        line = chat.post(self.group, "for the group only", None)
        chat.delete_group(self.c.owner, self.group)
        for row in self.rows(ref=f"chat:{line.pk}"):
            self.assertEqual(row.data["line"]["body"], "")
        self.assertNotIn("for the group only", str([r.data for r in LiveEvent.objects.all()]))

    def test_a_direct_chat_starts_for_both_members_only_and_once(self) -> None:
        self.clear()
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        self.assertEqual(set(self.subjects()), {self.k, self.p})
        self.assertEqual(self.rows()[0].data["conversation"]["id"], conv.pk)
        self.clear()
        chat.start_direct(self.priya, self.c.member.pk)  # already there: nothing new
        self.assertEqual(self.rows(), [])

    def test_a_switched_off_member_leaves_and_the_others_see_it(self) -> None:
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        self.clear()
        device_services.deactivate_member(self.priya)
        removed = [(r.recipient, r.data["conversation_id"]) for r in self.rows(type="chat.conversation.removed")]
        self.assertEqual(sorted(removed), sorted([(self.p, self.group.pk), (self.p, conv.pk)]))
        upsert = [(r.recipient, r.data["conversation"]["id"]) for r in self.rows(type="chat.conversation.upsert")]
        self.assertIn((self.o, self.group.pk), upsert)
        self.assertIn((self.k, conv.pk), upsert)
        self.assertNotIn((self.o, conv.pk), upsert)  # a direct chat never reaches the owner

    def test_settings_change_once_and_only_when_it_changed(self) -> None:
        self.clear()
        self.as_owner()
        self.assertEqual(self.api.patch("/api/chat/settings/", {"allow_member_dm": False}, format="json").status_code,
                         200)
        rows = self.by_subject("chat.settings")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        self.assertEqual(rows[self.k], {"allow_member_dm": False, "allow_files": True})
        self.clear()
        self.api.patch("/api/chat/settings/", {"allow_member_dm": False}, format="json")
        self.assertEqual(self.rows(), [])
        self.assertFalse(ChatSettings.objects.get(owner=self.c.owner).allow_member_dm)

    def test_a_task_card_in_a_group_goes_out_as_a_line(self) -> None:
        self.clear()
        task = work_tasks.create_team_task(self.c.owner, [self.c.member], "Ship it", group=self.group,
                                           post_in_group=True)
        rows = self.by_subject("chat.message.new")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        self.assertEqual(rows[self.o]["line"]["task_id"], task.pk)

    def test_undoing_an_approve_removes_the_repeat_copys_card_line(self) -> None:
        task = work_tasks.create_team_task(self.c.owner, [self.c.member], "Weekly stock check", group=self.group,
                                           post_in_group=True, repeat="week")
        self.as_owner()
        r = self.api.post(f"/api/devices/tasks/{task.pk}/action/", {"action": "approve"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        copy = Task.objects.get(repeat_of=task)
        card = ChatMessage.objects.get(task=copy)
        admin_card = copy.message_id
        self.assertTrue(self.rows(type="chat.message.new", ref=f"chat:{card.pk}"))
        # The copy's admin card line as an earlier outbox row would carry it (D7 emits it later).
        LiveEvent.objects.create(owner=self.c.owner, recipient=self.o, type="admin_chat.message.new",
                                 ref=f"admin:{admin_card}", data={"message": {"id": admin_card,
                                                                              "title": "Weekly stock check"}})
        r = self.api.post(f"/api/devices/tasks/{task.pk}/action/", {"action": "undo"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(ChatMessage.objects.filter(pk=card.pk).exists())
        deleted = self.by_subject("chat.message.deleted")
        self.assertEqual(set(deleted), {self.o, self.k, self.p})
        self.assertEqual((deleted[self.k]["line_id"], deleted[self.k]["conversation_id"]), (card.pk, self.group.pk))
        self.assertIsNotNone(deleted[self.k]["deleted_at"])
        for row in self.rows(ref=f"admin:{admin_card}", type="admin_chat.message.new"):
            self.assertEqual(row.data["message"]["title"], "")
        # core C45 (DECISIONS L70): clients drop the card from the admin chat.
        gone = self.by_subject("admin_chat.message.deleted")
        self.assertEqual(set(gone), {self.o, self.k})
        self.assertEqual(gone[self.k], {"member_id": self.c.member.pk, "message_id": admin_card})
        self.assertNotIn("Weekly stock check", str([r.data for r in LiveEvent.objects.filter(ref__in=[
            f"chat:{card.pk}", f"admin:{admin_card}"])]))

    def test_nothing_is_written_when_live_is_off_for_the_company(self) -> None:
        switch.set_mode(self.c.owner, "off")
        switch.clear_cache()
        self.clear()
        line = chat.post(self.group, "still saved", None)
        self.assertTrue(ChatMessage.objects.filter(pk=line.pk).exists())
        self.assertEqual(self.rows(type="chat.message.new"), [])

    def test_a_rolled_back_post_leaves_no_row(self) -> None:
        self.clear()
        with self.assertRaises(RuntimeError), transaction.atomic():
            chat.post(self.group, "never", None)
            self.assertEqual(len(self.rows(type="chat.message.new")), 3)
            raise RuntimeError("the outer change failed")
        self.assertEqual(self.rows(), [])
        self.assertFalse(ChatMessage.objects.filter(body="never").exists())

    def test_a_failed_emit_never_breaks_the_post(self) -> None:
        self.clear()
        with mock.patch.object(LiveEvent.objects, "bulk_create", side_effect=RuntimeError("disk full")), \
                self.assertLogs("zinwe.live", level="ERROR"):
            line = chat.post(self.group, "kept", None)
        self.assertTrue(ChatMessage.objects.filter(pk=line.pk, body="kept").exists())
        self.assertEqual(self.rows(), [])


# --- admin chat (z_devices.services) -------------------------------------------------------------------------------


class AdminChatHookTests(_Case):
    def send(self, **data: Any) -> Any:
        self.as_owner()
        data.setdefault("title", "" if data.get("file_id") else "Note")
        return self.api.post(f"/api/devices/members/{self.c.member.pk}/message/", data, format="json")

    def test_an_owner_note_goes_to_the_owner_and_that_member_with_client_ref(self) -> None:
        r = self.send(body="Please check the report", client_ref="n-9")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["client_ref"], "n-9")
        self.assertIsNone(r.json()["edited_at"])
        rows = self.by_subject("admin_chat.message.new")
        self.assertEqual(set(rows), {self.o, self.k})
        for data in rows.values():
            self.assertEqual((data["member_id"], data["message"]["id"]), (self.c.member.pk, r.json()["id"]))
        # core C49 (wave 17 finding 20): the owner sent it, so only the owner's row carries the ref.
        self.assertEqual({s: d["client_ref"] for s, d in rows.items()}, {self.o: "n-9", self.k: None})
        self.assertEqual(len(self.rows()), 2)  # one row per subject, nothing else
        # v2.0 (core C49): now stored, so a repeat within 10 minutes answers the same line (z_chat test_v20_via).
        self.assertEqual(Message.objects.get(pk=r.json()["id"]).client_ref, "n-9")

    def test_an_email_only_note_stays_with_the_owner(self) -> None:
        r = self.send(body="By mail", channel="email")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.subjects(type="admin_chat.message.new"), [self.o])

    def test_a_service_send_without_the_view_also_goes_out(self) -> None:
        msg = device_services.send_message(self.c.owner, self.c.member, "Approved", "", Message.Severity.INFO)
        self.assertEqual(set(self.by_subject("admin_chat.message.new", ref=f"admin:{msg.pk}")), {self.o, self.k})

    def test_a_member_reply_from_the_pc(self) -> None:
        self.as_pc()
        r = self.api.post("/api/devices/messages/", {"body": "Done", "client_ref": "r-2"}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["client_ref"], "r-2")
        rows = self.by_subject("admin_chat.message.new")
        self.assertEqual(set(rows), {self.o, self.k})
        self.assertEqual(rows[self.o]["message"]["sender"], "member")
        self.assertEqual(rows[self.k]["client_ref"], "r-2")
        self.assertIsNone(rows[self.o]["client_ref"])  # core C49: the sender's own subject only

    def test_a_line_about_a_task_is_also_a_task_thread_line(self) -> None:
        task = work_tasks.create_team_task(self.c.owner, [self.c.member, self.priya], "Ship v2")
        self.clear()
        r = self.send(body="How is it going?", about_task=task.pk)
        self.assertEqual(r.status_code, 201, r.content)
        line_id = r.json()["id"]
        self.assertEqual(set(self.by_subject("admin_chat.message.new")), {self.o, self.k})
        thread = self.by_subject("task.chat.message.new")
        self.assertEqual(set(thread), {self.o, self.k, self.p})  # the task's people, Priya too (L7)
        self.assertEqual((thread[self.p]["task_id"], thread[self.p]["line"]["id"]), (task.pk, line_id))
        self.clear()
        self.as_pc()
        r = self.api.post("/api/devices/messages/", {"body": "Nearly", "about_task": task.pk}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(set(self.by_subject("task.chat.message.new")), {self.o, self.k, self.p})
        self.assertEqual(set(self.by_subject("admin_chat.message.new")), {self.o, self.k})

    def test_a_file_note_carries_its_file(self) -> None:
        self.as_owner()
        reg = self.api.post("/api/chat/files/", {"name": "Brief.pdf", "size": 2048, "mime": "application/pdf",
                                                 "local_ref": "C:\\Docs\\Brief.pdf", "browser_id": "br-7f3a9c21e5",
                                                 "thumb_b64": JPEG_B64}, format="json")
        self.assertEqual(reg.status_code, 201, reg.content)
        self.clear()
        r = self.send(body="Read this", file_id=reg.json()["id"])
        self.assertEqual(r.status_code, 201, r.content)
        rows = self.by_subject("admin_chat.message.new")
        self.assertEqual(rows[self.o]["message"]["file"]["id"], reg.json()["id"])
        self.assertTrue(rows[self.k]["message"]["file"]["thumb_url"].startswith("/api/member/chat/files/"))
        self.assertEqual(len(self.rows(type="admin_chat.message.new")), 2)  # once, after the attach

    def test_delivered_and_read_marks_go_out_once(self) -> None:
        first = self.send(body="One").json()["id"]
        second = self.send(body="Two").json()["id"]
        self.clear()
        self.as_pc()
        self.api.get("/api/devices/messages/")  # the PC pulled them: "Delivered"
        rows = self.by_subject("admin_chat.read")
        self.assertEqual(set(rows), {self.o, self.k})
        self.assertEqual((rows[self.o]["side"], rows[self.o]["state"], rows[self.o]["ids"]),
                         ("member", "delivered", sorted([first, second])))
        self.clear()
        self.api.get("/api/devices/messages/")  # nothing new: no row
        self.assertEqual(self.rows(), [])
        self.api.post("/api/devices/messages/read/")
        rows = self.by_subject("admin_chat.read")
        self.assertEqual((rows[self.o]["state"], rows[self.o]["ids"]), ("read", sorted([first, second])))
        self.clear()
        self.api.post("/api/devices/messages/read/")
        self.assertEqual(self.rows(), [])

    def test_the_owner_opening_the_chat_sends_seen(self) -> None:
        reply = device_services.reply_from_member(self.c.member.devices.first(), "Hello")
        self.clear()
        self.as_owner()
        self.api.get(f"/api/devices/members/{self.c.member.pk}/messages/")
        rows = self.by_subject("admin_chat.read")
        self.assertEqual(set(rows), {self.o, self.k})
        self.assertEqual((rows[self.k]["side"], rows[self.k]["state"], rows[self.k]["ids"]), ("owner", "read", [reply.pk]))
        self.clear()
        self.api.get(f"/api/devices/members/{self.c.member.pk}/messages/")
        self.assertEqual(self.rows(), [])

    def test_a_racing_mark_names_only_the_lines_it_changed(self) -> None:
        first = self.send(body="One").json()["id"]
        second = self.send(body="Two").json()["id"]
        self.clear()
        real = device_services._stamp

        def racing(ids: list[int], still: Any, **values: Any) -> list[int]:
            Message.objects.filter(pk=first).update(delivered_at=values["delivered_at"])  # another request won it
            return real(ids, still, **values)

        with mock.patch.object(device_services, "_stamp", side_effect=racing):
            self.assertEqual(device_services.mark_delivered(self.c.member.devices.first()), 1)
        self.assertEqual(self.by_subject("admin_chat.read")[self.o]["ids"], [second])


class OutboxScrubTests(_Case):
    def test_scrubbing_many_lines_writes_in_batches_not_a_row_at_a_time(self) -> None:
        group = chat.create_group(self.c.owner, "Design", "", [self.c.member.pk, self.priya.pk])
        lines = [chat.post(group, f"secret {i}", None) for i in range(4)]
        rows = LiveEvent.objects.filter(ref__in=[f"chat:{x.pk}" for x in lines]).count()
        self.assertGreaterEqual(rows, 12)  # 4 lines x 3 people
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from . import publish

        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(publish.scrub_chat_lines([x.pk for x in lines]), rows)
        updates = [q["sql"] for q in ctx.captured_queries if q["sql"].lstrip().upper().startswith("UPDATE")]
        self.assertEqual(len(updates), 1, updates)
        self.assertNotIn("secret", str([r.data for r in LiveEvent.objects.all()]))


class StampLockOrderTests(_Case):
    def test_the_delivered_and_read_stamps_lock_rows_in_id_order(self) -> None:
        for title in ("One", "Two", "Three"):
            device_services.send_message(self.c.owner, self.c.member, title, "", Message.Severity.INFO)
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(device_services.mark_read_by_member(self.c.member.devices.first()), 3)
        # The locking read of `_stamp` (FOR UPDATE on PostgreSQL) is the one that filters by the ids it was given.
        locking = [q["sql"] for q in ctx.captured_queries
                   if q["sql"].lstrip().upper().startswith("SELECT") and '"z_devices_message"."id" IN (' in q["sql"]
                   and "read_by_member" in q["sql"].split("WHERE")[1]]
        self.assertEqual(len(locking), 1, ctx.captured_queries)
        order = locking[0].upper().split("ORDER BY", 1)[1]
        self.assertNotIn("CREATED_AT", order)  # by id alone, not the model's default (-created_at, -id)
        self.assertTrue(order.strip().startswith(("1 ASC", '"Z_DEVICES_MESSAGE"."ID" ASC')), order)


class FileStateHookTests(_Case):
    """L10: a write that changes a shown admin chat line sets `Message.edited_at` and sends `admin_chat.message.updated`;
    a team chat file keeps `ChatMessage.edited_at` (the "edited" label) and sends nothing in v1.7 (G3)."""

    def owner_note_with_file(self) -> tuple[str, int]:
        self.as_owner()
        reg = self.api.post("/api/chat/files/", {"name": "Plan.pdf", "size": 1024, "mime": "application/pdf",
                                                 "local_ref": "C:\\Docs\\Plan.pdf", "browser_id": "br-7f3a9c21e5"},
                            format="json")
        self.assertEqual(reg.status_code, 201, reg.content)
        r = self.api.post(f"/api/devices/members/{self.c.member.pk}/message/",
                          {"title": "", "body": "", "file_id": reg.json()["id"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return reg.json()["id"], r.json()["id"]

    def test_stopping_a_file_updates_the_line(self) -> None:
        file_id, message_id = self.owner_note_with_file()
        self.clear()
        self.assertEqual(self.api.post(f"/api/chat/files/{file_id}/stop/").status_code, 200)
        message = Message.objects.get(pk=message_id)
        self.assertIsNotNone(message.edited_at)
        rows = self.by_subject("admin_chat.message.updated")
        self.assertEqual(set(rows), {self.o, self.k})
        self.assertEqual(parse_datetime(rows[self.o]["message"]["edited_at"]), message.edited_at)
        self.assertEqual(rows[self.k]["message"]["file"]["state"], "stopped")
        self.clear()
        self.api.post(f"/api/chat/files/{file_id}/stop/")  # already stopped: nothing changes
        self.assertEqual(self.rows(), [])

    def test_a_file_gone_from_its_holder_updates_the_line_once(self) -> None:
        file_id, message_id = self.owner_note_with_file()
        self.clear()
        self.assertEqual(self.api.patch(f"/api/chat/files/{file_id}/", {"gone": True}, format="json").status_code, 200)
        self.assertIsNotNone(Message.objects.get(pk=message_id).edited_at)
        self.assertEqual(set(self.by_subject("admin_chat.message.updated")), {self.o, self.k})
        self.clear()
        self.api.patch(f"/api/chat/files/{file_id}/", {"gone": True}, format="json")
        self.assertEqual(self.rows(), [])

    def test_a_sha_only_patch_changes_nothing_shown(self) -> None:
        file_id, message_id = self.owner_note_with_file()
        self.clear()
        r = self.api.patch(f"/api/chat/files/{file_id}/", {"sha256": "a" * 64}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIsNone(Message.objects.get(pk=message_id).edited_at)
        self.assertEqual(self.rows(), [])

    def test_a_team_chat_file_stop_sends_g3_file_state_and_keeps_edited_at(self) -> None:
        """v1.8 Z5 (L12 G3, spec v18 §3.10): a stop is a `chat.message.edited` with reason `file_state` to the line's
        audience; `edited_at` stays untouched (never shown as "edited")."""
        group = chat.create_group(self.c.owner, "Design", "", [self.c.member.pk])
        self.as_owner()
        reg = self.api.post("/api/chat/files/", {"name": "Plan.pdf", "size": 1024, "mime": "application/pdf",
                                                 "local_ref": "C:\\Docs\\Plan.pdf", "browser_id": "br-7f3a9c21e5"},
                            format="json")
        posted = self.api.post(f"/api/chat/groups/{group.pk}/messages/", {"body": "", "file_id": reg.json()["id"]},
                               format="json")
        self.assertEqual(posted.status_code, 201, posted.content)
        self.clear()
        self.assertEqual(self.api.post(f"/api/chat/files/{reg.json()['id']}/stop/").status_code, 200)
        self.assertIsNone(ChatMessage.objects.get(pk=posted.json()["id"]).edited_at)
        rows = self.rows()
        self.assertEqual(sorted(r.recipient for r in rows), sorted([self.o, self.k]))
        for row in rows:
            self.assertEqual((row.type, row.data["reason"]), ("chat.message.edited", "file_state"))
            self.assertEqual(row.data["line"]["file"]["state"], "stopped")
            self.assertEqual(row.data["line"]["file"]["stopped_by"], "sender")
            self.assertIsNotNone(row.data["line"]["file"]["state_at"])
            self.assertIsNone(row.data["line"]["edited_at"])

    def test_the_line_changed_helper_skips_a_file_with_no_admin_line(self) -> None:
        # Not attached anywhere (v1.9: an attached file with no line, message or task is a note's file, BD5a).
        f = mock.Mock(member_message_id=None, chat_line_id=None, task_id=None, attached_at=None)
        with mock.patch("z_live.events.admin_line_updated") as updated, \
                mock.patch("z_notes.events.note_file_changed") as note_changed:
            chat_files._line_changed(f)
        updated.assert_not_called()
        note_changed.assert_not_called()


# --- v1.8 G2: pin / mute / unread live sync (specs/v18.md §3.10, core C47 A1) ----------------------------------------


class FlagsAndPrefsTests(_Case):
    """Y3: a member's own chat flags reach only their other devices; the owner's list prefs reach only the owner."""

    def setUp(self) -> None:
        super().setUp()
        self.group = chat.create_group(self.c.owner, "Design", "", [self.c.member.pk, self.priya.pk])
        chat.post(self.group, "Hero v3 is up", self.priya, self.group.people.get(member=self.priya))
        self.clear()

    def patch_flags(self, conversation_id: int, body: dict[str, Any]) -> dict[str, Any]:
        self.as_pc()
        r = self.api.patch(f"/api/devices/chat/{conversation_id}/", body, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_a_pin_goes_to_the_members_own_subject_only_with_reason_flags(self) -> None:
        answer = self.patch_flags(self.group.pk, {"pinned": True})
        rows = self.rows()
        self.assertEqual([(r.type, r.recipient) for r in rows], [("chat.conversation.upsert", self.k)])
        data = rows[0].data
        self.assertEqual(data["reason"], "flags")
        self.assertEqual(rows[0].ref, f"conv:{self.group.pk}")
        for key in ("id", "kind", "pinned", "muted", "unread", "read_only", "can_post", "name", "last"):
            self.assertEqual(data["conversation"][key], answer[key], key)  # the REST answer for that member
        self.assertTrue(data["conversation"]["pinned"])

    def test_mute_and_mark_as_unread_send_the_new_snapshot(self) -> None:
        self.patch_flags(self.group.pk, {"muted": True})
        self.assertTrue(self.rows()[0].data["conversation"]["muted"])
        chat.mark_read(self.group, self.group.people.get(member=self.c.member))
        self.clear()
        answer = self.patch_flags(self.group.pk, {"unread": True})
        rows = self.rows(type="chat.conversation.upsert")
        self.assertEqual([r.recipient for r in rows], [self.k])
        self.assertEqual((rows[0].data["conversation"]["unread"], answer["unread"]), (1, 1))  # moved back on purpose

    def test_a_patch_that_changes_nothing_sends_nothing(self) -> None:
        self.patch_flags(self.group.pk, {"muted": False, "pinned": False})
        self.assertEqual(self.rows(), [])
        self.patch_flags(self.group.pk, {"unread": False})
        self.assertEqual(self.rows(), [])

    def test_a_direct_chats_flags_never_reach_the_owner(self) -> None:
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        self.clear()
        self.patch_flags(conv.pk, {"pinned": True})
        self.assertEqual(self.subjects(), [self.k])
        self.assertNotIn(self.p, self.subjects())  # the other person's list is theirs

    def test_rolled_back_flags_leave_no_row(self) -> None:
        row = self.group.people.get(member=self.c.member)
        with self.assertRaises(RuntimeError), transaction.atomic():
            chat.set_member_flags(row, {"pinned": True})
            raise RuntimeError("roll back")
        self.assertEqual(self.rows(), [])

    def test_live_off_writes_no_flags_row(self) -> None:
        switch.set_mode(self.c.owner, "off")
        self.clear()
        self.patch_flags(self.group.pk, {"pinned": True})
        self.assertEqual(self.rows(), [])

    def test_owner_prefs_put_sends_chat_prefs_to_the_owner_only(self) -> None:
        self.as_owner()
        body = {"pins": [f"g{self.group.pk}", f"p{self.c.member.pk}"], "muted": [f"p{self.priya.pk}"], "marked": []}
        r = self.api.put("/api/chat/prefs/", body, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        rows = self.rows()
        self.assertEqual([(x.type, x.recipient) for x in rows], [("chat.prefs", self.o)])
        self.assertEqual(rows[0].data, self.api.get("/api/chat/prefs/").json())
        self.assertEqual(rows[0].data, r.json())

    def test_a_refused_prefs_put_sends_nothing(self) -> None:
        self.as_owner()
        r = self.api.put("/api/chat/prefs/", {"pins": ["x1"], "muted": [], "marked": []}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(self.rows(), [])

    def test_a_group_patch_with_pinned_sends_chat_prefs_and_a_rename_does_not(self) -> None:
        self.as_owner()
        r = self.api.patch(f"/api/chat/groups/{self.group.pk}/", {"muted": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([(x.type, x.recipient) for x in self.rows()], [("chat.prefs", self.o)])
        self.assertEqual(self.rows()[0].data["muted"], [f"g{self.group.pk}"])
        self.clear()
        self.api.patch(f"/api/chat/groups/{self.group.pk}/", {"name": "Design team"}, format="json")
        self.assertNotIn("chat.prefs", self.types())

    def test_a_group_unpin_and_unmute_after_a_prefs_put_agree_everywhere(self) -> None:
        # Y3 review: the stored list said pinned + muted while the group's own flags said neither.
        self.as_owner()
        g = f"g{self.group.pk}"
        pk = f"p{self.c.member.pk}"
        r = self.api.put("/api/chat/prefs/", {"pins": [pk, g], "muted": [g], "marked": []}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.clear()
        r = self.api.patch(f"/api/chat/groups/{self.group.pk}/", {"pinned": False, "muted": False}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["pinned"], r.json()["muted"]), (False, False))
        rows = self.rows(type="chat.prefs")
        self.assertEqual(len(rows), 1)
        expected = {"pins": [pk], "muted": [], "marked": []}
        self.assertEqual(rows[0].data, expected)
        self.assertEqual(self.api.get("/api/chat/prefs/").json(), expected)
        self.assertEqual(ChatSettings.objects.get(owner=self.c.owner).owner_prefs["pins"], [pk])  # stored list too
        # Pinning again puts it back at the end of the pin order, and GET agrees with the event.
        self.clear()
        self.api.patch(f"/api/chat/groups/{self.group.pk}/", {"pinned": True}, format="json")
        rows = self.rows(type="chat.prefs")
        self.assertEqual(rows[0].data["pins"], [pk, g])
        self.assertEqual(self.api.get("/api/chat/prefs/").json(), rows[0].data)

    def test_a_stale_stored_group_key_follows_the_groups_own_flag(self) -> None:
        # Rows written before the fix: the stored list kept a group key whose flag is off.
        g = f"g{self.group.pk}"
        ChatSettings.objects.update_or_create(owner=self.c.owner,
                                              defaults={"owner_prefs": {"pins": [g], "muted": [g], "marked": [g]}})
        self.assertEqual(chat.owner_prefs(self.c.owner), {"pins": [], "muted": [], "marked": [g]})

    def test_a_fourth_group_pin_is_refused_and_writes_nothing(self) -> None:
        # core C48(d) (DECISIONS L76): 400 on `pinned` + code pin_limit, the member side's answer; nothing written or sent.
        self.as_owner()
        pins = [f"p{self.c.member.pk}", f"p{self.priya.pk}", "p999"]
        self.api.put("/api/chat/prefs/", {"pins": pins, "muted": [], "marked": []}, format="json")
        self.clear()
        r = self.api.patch(f"/api/chat/groups/{self.group.pk}/", {"pinned": True, "name": "Renamed"}, format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(r.json(), {"pinned": ["You can pin up to 3 chats."], "code": "pin_limit"})
        self.group.refresh_from_db()
        self.assertFalse(self.group.owner_pinned)
        self.assertNotEqual(self.group.name, "Renamed")  # the rest of the PATCH is not written either
        self.assertEqual(self.api.get("/api/chat/prefs/").json()["pins"], pins)
        self.assertEqual(ChatSettings.objects.get(owner=self.c.owner).owner_prefs["pins"], pins)
        self.assertEqual(self.rows(), [])

    def test_a_group_already_pinned_can_be_patched_pinned_again_at_the_cap(self) -> None:
        self.as_owner()
        g = f"g{self.group.pk}"
        pins = [f"p{self.c.member.pk}", f"p{self.priya.pk}", g]
        self.api.put("/api/chat/prefs/", {"pins": pins, "muted": [], "marked": []}, format="json")
        r = self.api.patch(f"/api/chat/groups/{self.group.pk}/", {"pinned": True, "muted": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["pinned"], r.json()["muted"]), (True, True))
        self.assertEqual(self.api.get("/api/chat/prefs/").json()["pins"], pins)

    def test_a_third_group_pin_is_still_allowed(self) -> None:
        self.as_owner()
        pins = [f"p{self.c.member.pk}", f"p{self.priya.pk}"]
        self.api.put("/api/chat/prefs/", {"pins": pins, "muted": [], "marked": []}, format="json")
        r = self.api.patch(f"/api/chat/groups/{self.group.pk}/", {"pinned": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.api.get("/api/chat/prefs/").json()["pins"], [*pins, f"g{self.group.pk}"])

    def test_a_prefs_put_that_changes_nothing_sends_nothing(self) -> None:
        self.as_owner()
        body = {"pins": [f"g{self.group.pk}"], "muted": [f"p{self.priya.pk}"], "marked": []}
        self.assertEqual(self.api.put("/api/chat/prefs/", body, format="json").status_code, 200)
        self.assertEqual(self.types(), ["chat.prefs"])
        self.clear()
        r = self.api.put("/api/chat/prefs/", body, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.rows(), [])
