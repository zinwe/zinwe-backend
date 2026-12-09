"""
CHAT-02 K5: the chat and admin chat write paths call `z_live.events.*` inside their saving transaction (contract
`core.md` §3.14 "Where to call them", §3.7; DECISIONS L7, L10). Each test goes through the real service or REST path
and reads the outbox rows it left.
"""
from __future__ import annotations

from typing import Any
from unittest import mock

from django.db import transaction
from django.utils.dateparse import parse_datetime
from rest_framework.test import APIClient

from z_chat import files as chat_files
from z_chat import services as chat
from z_chat.models import ChatMessage, ChatSettings
from z_devices import services as device_services
from z_devices import work_tasks
from z_devices.models import Message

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

    def test_an_owner_post_echoes_client_ref_in_the_answer_and_the_event_and_never_stores_it(self) -> None:
        self.clear()
        self.as_owner()
        r = self.api.post(f"/api/chat/groups/{self.group.pk}/messages/", {"body": "hello", "client_ref": "c-17"},
                          format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["client_ref"], "c-17")
        rows = self.by_subject("chat.message.new")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        for data in rows.values():
            self.assertEqual((data["client_ref"], data["kind"], data["line"]["id"]), ("c-17", "group", r.json()["id"]))
        self.assertNotIn("client_ref", {f.name for f in ChatMessage._meta.get_fields()})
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
        self.assertEqual(set(self.by_subject("chat.message.new")), {self.o, self.k, self.p})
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
        self.clear()
        self.as_owner()
        self.assertEqual(self.api.post("/api/chat/read-all/").status_code, 200)
        self.assertEqual(sorted(r.data["conversation_id"] for r in self.rows(type="chat.read", recipient=self.o)),
                         sorted([self.group.pk, other.pk]))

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
        self.assertEqual(self.rows(), [])

    def test_deleting_a_group_tells_everyone_and_scrubs_its_lines(self) -> None:
        line = chat.post(self.group, "for the group only", None)
        self.clear()
        chat.delete_group(self.c.owner, self.group)
        rows = self.by_subject("chat.conversation.removed")
        self.assertEqual(set(rows), {self.o, self.k, self.p})
        self.assertEqual(rows[self.o]["reason"], "deleted")
        self.assertFalse(ChatMessage.objects.filter(pk=line.pk).exists())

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
            self.assertEqual((data["member_id"], data["client_ref"], data["message"]["id"]),
                             (self.c.member.pk, "n-9", r.json()["id"]))
        self.assertEqual(len(self.rows()), 2)  # one row per subject, nothing else
        self.assertNotIn("client_ref", {f.name for f in Message._meta.get_fields()})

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

    def test_a_team_chat_file_stop_keeps_the_edited_label_and_sends_nothing(self) -> None:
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
        self.assertEqual(self.rows(), [])

    def test_the_line_changed_helper_skips_a_file_with_no_admin_line(self) -> None:
        f = mock.Mock(member_message_id=None)
        with mock.patch("z_live.events.admin_line_updated") as updated:
            chat_files._line_changed(f)
        updated.assert_not_called()
