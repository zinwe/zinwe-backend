"""
TASK-07 (be-tasks D5): files on tasks (contract tasks 6.6, R4, DECISIONS L38). A file stays on the sender's PC; the
task holds the record (`ChatFile.task`). At most 20 per task, kept 30 days, no video (or audio) in v1.7, risky types
refused; a member session can't add one (403 files_need_pc). Who may download is decided in `z_chat.files`.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.utils import timezone

from z_chat import files
from z_chat.models import ChatFile

from . import task_service
from .models import Device, Task, TaskActivity
from .task_service import FILES_PER_TASK, TaskForbidden, TaskNotFound
from .test_tasks_api import API, ApiCase, url
from .work_tasks import TaskRefused


class FileCase(ApiCase):
    def setUp(self) -> None:
        super().setUp()
        self.asha_device = Device.objects.get(member=self.member)

    def pc_file(self, member: Any = None, name: str = "invoice.pdf", kind: str = "document", **kw: Any) -> ChatFile:
        """A registration from a member's PC (or the owner's browser when member is None), not attached yet."""
        member = self.member if member is None else member
        holder = "browser:x" if member is False else f"d{Device.objects.get(member=member).pk}"
        return ChatFile.objects.create(owner=self.owner, by_member=None if member is False else member, name=name,
                                       size=1200, kind=kind, holder=holder, **kw)

    def owner_file(self, **kw: Any) -> ChatFile:
        return self.pc_file(member=False, **kw)

    def attach(self, actor: Any, task: Task, f: ChatFile) -> Task:
        with self.captureOnCommitCallbacks(execute=True):
            return task_service.attach(actor, task.pk, f.pk)


class AttachTests(FileCase):
    def test_owner_attaches_on_create_and_later(self) -> None:
        first, second = self.owner_file(name="brief.pdf"), self.owner_file(name="logo.png", kind="image")
        self.as_owner()
        body = self.ok(self.call("post", API, {"title": "Send the GST invoice", "who": {"member_ids": [self.member.pk]},
                                               "attachment_ids": [str(first.pk)]}), 201)
        self.assertEqual([a["id"] for a in body["attachments"]], [str(first.pk)])
        self.assertEqual((body["attachments"][0]["added_by"], body["attachments"][0]["by_member_id"]), ("owner", None))
        later = self.ok(self.call("post", url(body["id"], "attachments/"), {"file_id": str(second.pk)}))
        self.assertEqual({a["id"] for a in later["attachments"]}, {str(first.pk), str(second.pk)})
        self.assertGreater(later["rev"], body["rev"])
        second.refresh_from_db()
        self.assertEqual((second.task_id, second.task_added_by), (body["id"], "owner"))
        self.assertAlmostEqual(second.expires_at, second.created_at + timedelta(days=30), delta=timedelta(seconds=1))
        self.assertTrue(TaskActivity.objects.filter(task_id=body["id"], action="file_added", note="logo.png").exists())

    def test_member_pc_attaches_on_its_task(self) -> None:
        task = self.assigned()
        f = self.pc_file()
        self.as_device(self.token)
        body = self.ok(self.call("post", url(task.pk, "attachments/"), {"file_id": str(f.pk)}))
        self.assertEqual((body["attachments"][0]["added_by"], body["attachments"][0]["by_member_id"]),
                         ("member", self.member.pk))

    def test_member_pc_attaches_on_its_personal_task_but_the_owner_cannot(self) -> None:
        own = self.personal(self.asha_pc)
        self.attach(self.asha_pc, own, self.pc_file())
        with self.assertRaises(TaskNotFound):  # private: the owner doesn't see it at all
            task_service.attach(self.boss, own.pk, self.owner_file().pk)
        Task.objects.filter(pk=own.pk).update(visibility=Task.Visibility.OWNER_CAN_READ)
        with self.assertRaises(TaskForbidden):  # readable, never the owner's to change
            task_service.attach(self.boss, own.pk, self.owner_file().pk)

    def test_a_member_session_gets_files_need_pc_r4(self) -> None:
        task = self.assigned()
        self.as_member()
        body = self.ok(self.call("post", url(task.pk, "attachments/"), {"file_id": str(self.pc_file().pk)}), 403)
        self.assertEqual(body["code"], "files_need_pc")
        with self.assertRaises(TaskForbidden) as caught:
            task_service.attach(self.asha, task.pk, self.pc_file().pk)
        self.assertEqual(caught.exception.code, "files_need_pc")

    def test_someone_elses_or_used_file_is_not_found(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]})
        karans = self.pc_file(self.karan)
        with self.assertRaises(TaskRefused):
            task_service.attach(self.asha_pc, task.pk, karans.pk)  # not the caller's registration
        f = self.pc_file()
        self.attach(self.asha_pc, task, f)
        with self.assertRaises(TaskRefused):
            task_service.attach(self.asha_pc, task.pk, f.pk)  # already on a task
        stale = self.pc_file(created_at=timezone.now() - timedelta(hours=2))
        with self.assertRaises(TaskRefused):
            task_service.attach(self.asha_pc, task.pk, stale.pk)
        with self.assertRaises(TaskRefused):
            task_service.attach(self.asha_pc, task.pk, "not-a-uuid")

    def test_video_audio_and_risky_types_are_refused_l38(self) -> None:
        task = self.assigned()
        for name, kind in (("clip.mp4", "video"), ("note.m4a", "audio"), ("setup.exe", "file"), ("run.bat", "file")):
            f = self.pc_file(name=name, kind=kind)
            with self.assertRaisesMessage(TaskRefused, task_service.FILE_TYPE_REFUSED):
                task_service.attach(self.asha_pc, task.pk, f.pk)
            f.refresh_from_db()
            self.assertIsNone(f.task_id)

    def test_twenty_files_per_task_l38(self) -> None:
        task = self.assigned()
        for i in range(FILES_PER_TASK):
            self.attach(self.boss, task, self.owner_file(name=f"f{i}.pdf"))
        with self.assertRaisesMessage(TaskRefused, "at most 20"):
            task_service.attach(self.boss, task.pk, self.owner_file().pk)
        self.as_owner()
        refused = self.ok(self.call("post", API, {"title": "x", "who": {"member_ids": [self.member.pk]},
                                                  "attachment_ids": [str(self.owner_file().pk)] * 2}), 400)
        self.assertIn("attachment_ids", refused)  # the same file twice: the second is not found, nothing is made
        self.assertEqual(Task.objects.count(), 1)

    def test_a_task_not_on_the_callers_board_is_not_found(self) -> None:
        task = self.assigned(who={"member_ids": [self.karan.pk]})
        with self.assertRaises(TaskNotFound):
            task_service.attach(self.asha_pc, task.pk, self.pc_file().pk)


class DetachTests(FileCase):
    def test_owner_removes_any_file_and_it_stops_being_shared(self) -> None:
        task = self.assigned()
        f = self.pc_file()
        self.attach(self.asha_pc, task, f)
        self.as_owner()
        body = self.ok(self.call("delete", url(task.pk, f"attachments/{f.pk}/")))
        self.assertEqual(body["attachments"], [])
        f.refresh_from_db()
        self.assertIsNone(f.task_id)
        self.assertIsNotNone(f.stopped_at)
        self.assertTrue(TaskActivity.objects.filter(task=task, action="file_removed").exists())
        self.assertEqual(self.call("delete", url(task.pk, f"attachments/{f.pk}/")).status_code, 404)

    def test_a_member_removes_only_the_files_it_added(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]})
        mine, karans, owners = self.pc_file(), self.pc_file(self.karan), self.owner_file()
        self.attach(self.asha_pc, task, mine)
        self.attach(task_service.Actor.for_device(Device.objects.get(member=self.karan)), task, karans)
        self.attach(self.boss, task, owners)
        for other in (karans, owners):
            with self.assertRaises(TaskForbidden):
                task_service.detach(self.asha_pc, task.pk, other.pk)
        self.as_member()  # a member session may remove what it added (R4)
        self.ok(self.call("delete", url(task.pk, f"attachments/{mine.pk}/")))
        self.assertEqual(set(ChatFile.objects.filter(task=task).values_list("pk", flat=True)), {karans.pk, owners.pk})

    def test_owner_cannot_remove_from_a_personal_task(self) -> None:
        own = self.personal(self.asha_pc)
        f = self.pc_file()
        self.attach(self.asha_pc, own, f)
        Task.objects.filter(pk=own.pk).update(visibility=Task.Visibility.OWNER_CAN_READ)
        with self.assertRaises(TaskNotFound):
            task_service.detach(self.boss, own.pk, f.pk)
        with self.assertRaises(TaskNotFound):
            task_service.detach(self.asha_pc, own.pk, "nope")

    def test_deleting_a_personal_task_stops_its_files(self) -> None:
        own = self.personal(self.asha_pc)
        f = self.pc_file()
        self.attach(self.asha_pc, own, f)
        with self.captureOnCommitCallbacks(execute=True):
            task_service.delete(self.asha_pc, own.pk)
        f.refresh_from_db()
        self.assertIsNotNone(f.stopped_at)


class FileAccessTests(FileCase):
    """Who may download a task's file (`z_chat.files.owner_may_get` / `member_may_get`)."""

    def test_assigned_task_files(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]})
        f = self.pc_file()
        self.attach(self.asha_pc, task, f)
        f.refresh_from_db()
        self.assertTrue(files.owner_may_get(self.owner, f))
        self.assertTrue(files.member_may_get(self.member, f))
        self.assertTrue(files.member_may_get(self.karan, f))
        self.assertFalse(files.member_may_get(self.emily, f))  # not on the task

    def test_private_personal_task_files_are_the_members_only(self) -> None:
        own = self.personal(self.asha_pc)
        f = self.pc_file()
        self.attach(self.asha_pc, own, f)
        f.refresh_from_db()
        self.assertTrue(files.member_may_get(self.member, f))
        self.assertFalse(files.owner_may_get(self.owner, f))
        self.assertFalse(files.member_may_get(self.karan, f))
        Task.objects.filter(pk=own.pk).update(visibility=Task.Visibility.OWNER_CAN_READ)
        self.assertTrue(files.owner_may_get(self.owner, f))  # the owner reads an owner_can_read task

    def test_the_task_json_lists_files_for_each_viewer(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]})
        f = self.pc_file()
        self.attach(self.asha_pc, task, f)
        self.as_device(self.karan_token)
        body = self.ok(self.call("get", url(task.pk)))
        self.assertEqual([a["id"] for a in body["attachments"]], [str(f.pk)])
        self.assertEqual(body["attachments"][0]["by_member_id"], self.member.pk)

    def test_file_routes_follow_the_caller_and_events_use_member_routes(self) -> None:
        """Contract 5 `attachments[]` + member-api 2.4: owner -> owner routes, a PC -> device routes, a member session
        -> member routes; a live event for `m<id>` (PC and phone alike) renders member routes."""
        from django.test import override_settings

        from z_live import switch
        from z_live.models import LiveEvent

        task = self.assigned()
        f = self.pc_file(thumb=b"\xff\xd8\xff thumb")
        with override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on"):
            switch.clear_cache()
            self.attach(self.asha_pc, task, f)
            events = {r.recipient: r.data["task"]["attachments"][0]["thumb_url"]
                      for r in LiveEvent.objects.filter(type="task.upsert")}
        switch.clear_cache()
        routes = {"owner": "/api/chat/files/", "device": "/api/devices/chat/files/", "member": "/api/member/chat/files/"}
        self.assertIn(routes["owner"] + str(f.pk), events[f"o{self.owner.pk}"])
        self.assertIn(routes["member"] + str(f.pk), events[f"m{self.member.pk}"])
        for login, route in ((self.as_owner, "owner"), (lambda: self.as_device(self.token), "device"),
                             (self.as_member, "member")):
            login()
            thumb = self.ok(self.call("get", url(task.pk)))["attachments"][0]["thumb_url"]
            self.assertIn(routes[route] + str(f.pk), thumb)


class FileReviewFixTests(FileCase):
    """be-tasks D5-D7 review (wave 4): findings 4 and 10."""

    def test_only_files_that_still_open_count_towards_twenty_finding_4(self) -> None:
        task = self.assigned()
        made = [self.owner_file(name=f"f{i}.pdf") for i in range(FILES_PER_TASK)]
        for f in made:
            self.attach(self.boss, task, f)
        with self.assertRaisesMessage(TaskRefused, "at most 20"):
            task_service.attach(self.boss, task.pk, self.owner_file().pk)
        ChatFile.objects.filter(pk__in=[f.pk for f in made[:3]]).update(
            expires_at=timezone.now() - timedelta(minutes=1))  # 30 days are over (L38)
        ChatFile.objects.filter(pk=made[3].pk).update(stopped_at=timezone.now())
        ChatFile.objects.filter(pk=made[4].pk).update(gone_at=timezone.now())
        for _ in range(5):
            self.attach(self.boss, task, self.owner_file())
        with self.assertRaisesMessage(TaskRefused, "at most 20"):
            task_service.attach(self.boss, task.pk, self.owner_file().pk)
        self.assertEqual(ChatFile.objects.filter(task=task).count(), FILES_PER_TASK + 5)

    def test_an_old_agents_undo_of_a_legacy_delete_brings_the_files_back_finding_10(self) -> None:
        from .test_member_todos import CLIENT_ID, stamp, todo_url

        self.as_device(self.token)
        made = self.client.put(todo_url(), {"title": "Pay the rent", "updated_at": stamp(-10).isoformat()},
                               format="json")
        self.assertEqual(made.status_code, 201, made.content)
        task = Task.objects.get(member=self.member, client_id=CLIENT_ID)
        kept, sender_stopped = self.pc_file(name="lease.pdf"), self.pc_file(name="old.pdf")
        self.attach(self.asha_pc, task, kept)
        self.attach(self.asha_pc, task, sender_stopped)
        ChatFile.objects.filter(pk=sender_stopped.pk).update(stopped_at=timezone.now() - timedelta(minutes=8))
        # (Attaching moved the task's client time to now (X-18): the PC's later writes are newer.)
        gone = self.client.delete(todo_url(), {"updated_at": stamp(1).isoformat()}, format="json")
        self.assertIn(gone.status_code, (200, 204), gone.content)
        stopped = ChatFile.objects.get(pk=kept.pk)
        self.assertEqual(files.state(stopped), files.STATE_STOPPED)
        # v1.8 Z5 (wave 9 findings 4/10): the legacy delete stamps state_at and stopped_by like task_service.delete.
        self.assertEqual((stopped.stopped_by, stopped.state_at), ("sender", stopped.stopped_at))
        # A second, newer delete moves the stamp along with deleted_at.
        self.client.delete(todo_url(), {"updated_at": stamp(2).isoformat()}, format="json")
        stopped.refresh_from_db()
        self.assertEqual((stopped.stopped_by, stopped.state_at), ("sender", stopped.stopped_at))
        # The PC's Undo: the same to-do again, newer.
        before_undo = timezone.now()
        back = self.client.put(todo_url(), {"title": "Pay the rent", "updated_at": stamp(3).isoformat()},
                               format="json")
        self.assertEqual(back.status_code, 200, back.content)
        task.refresh_from_db()
        self.assertIsNone(task.deleted_at)
        shared = ChatFile.objects.get(pk=kept.pk)
        self.assertEqual(files.state(shared), files.STATE_OK)
        self.assertEqual(shared.stopped_by, "")  # shared again: no "stopped by" left behind
        self.assertGreaterEqual(shared.state_at, before_undo)
        self.assertIsNone(files.file_json(shared)["stopped_by"])
        self.assertEqual(files.state(ChatFile.objects.get(pk=sender_stopped.pk)), files.STATE_STOPPED)
        self.assertIsNotNone(task_service.get_task(self.asha_pc, task.pk))

    def test_a_legacy_undo_after_a_v17_delete_brings_the_files_back_finding_10(self) -> None:
        from .test_member_todos import CLIENT_ID, stamp, todo_url

        self.as_device(self.token)
        self.client.put(todo_url(), {"title": "Book the venue", "updated_at": stamp(-10).isoformat()}, format="json")
        task = Task.objects.get(member=self.member, client_id=CLIENT_ID)
        f = self.pc_file()
        self.attach(self.asha_pc, task, f)
        with self.captureOnCommitCallbacks(execute=True):
            task_service.delete(self.asha_pc, task.pk)
        stopped = ChatFile.objects.get(pk=f.pk)
        self.assertEqual(files.state(stopped), files.STATE_STOPPED)
        self.assertEqual(stopped.stopped_by, "sender")
        later = (timezone.now() + timedelta(minutes=1)).replace(microsecond=0)
        before_undo = timezone.now()
        back = self.client.put(todo_url(), {"title": "Book the venue", "updated_at": later.isoformat()},
                               format="json")
        self.assertEqual(back.status_code, 200, back.content)
        shared = ChatFile.objects.get(pk=f.pk)
        self.assertEqual(files.state(shared), files.STATE_OK)
        # v1.8 Z5 (wave 9 findings 4/10): the old agent's Undo clears stopped_by and moves state_at to now.
        self.assertEqual(shared.stopped_by, "")
        self.assertGreaterEqual(shared.state_at, before_undo)


class PcClockOnFilesC37Tests(FileCase):
    """Wave 9 findings 1/8: a PC's file add / remove on its personal task (and a POST with files) keep the PC's own
    clock (`client_updated_at`, tasks C37), so its next PATCH compares on one clock. The stored clock never goes
    back; without a clock, or from a member session, it stays server time as before."""

    T0 = timezone.now() - timedelta(days=2)  # a PC clock two days behind the server

    def at(self, minutes: int) -> str:
        return (self.T0 + timedelta(minutes=minutes)).isoformat()

    def test_post_with_files_keeps_the_pcs_clock(self) -> None:
        f = self.pc_file()
        self.as_device(self.token)
        made = self.ok(self.call("post", API, {"title": "Scan", "who": {"me": True}, "client_id": "pc-files-0001",
                                               "attachment_ids": [str(f.pk)], "client_updated_at": self.at(0)}), 201)
        self.assertEqual(Task.objects.get(pk=made["id"]).client_updated_at, self.T0)

    def test_add_then_remove_then_edit_on_the_pc_clock(self) -> None:
        from urllib.parse import urlencode

        first, second = self.pc_file(), self.pc_file(name="b.pdf")
        self.as_device(self.token)
        made = self.ok(self.call("post", API, {"title": "Scan", "who": {"me": True}, "client_id": "pc-files-0002",
                                               "client_updated_at": self.at(0)}), 201)
        self.ok(self.call("post", url(made["id"], "attachments/"), {"file_id": str(first.pk),
                                                                     "client_updated_at": self.at(1)}))
        self.assertEqual(Task.objects.get(pk=made["id"]).client_updated_at, self.T0 + timedelta(minutes=1))
        self.ok(self.call("post", url(made["id"], "attachments/"), {"file_id": str(second.pk),
                                                                     "client_updated_at": self.at(0)}))
        self.assertEqual(Task.objects.get(pk=made["id"]).client_updated_at, self.T0 + timedelta(minutes=1))  # no back
        self.ok(self.call("delete", url(made["id"], f"attachments/{first.pk}/") + "?"
                          + urlencode({"client_updated_at": self.at(2)})))
        self.assertEqual(Task.objects.get(pk=made["id"]).client_updated_at, self.T0 + timedelta(minutes=2))
        body = self.ok(self.call("patch", url(made["id"]), {"title": "Scan both", "client_updated_at": self.at(3)}))
        self.assertEqual(body["title"], "Scan both")

    def test_a_bad_clock_on_remove_is_400_and_removes_nothing(self) -> None:
        own = self.personal(self.asha_pc)
        f = self.pc_file()
        self.attach(self.asha_pc, own, f)
        self.as_device(self.token)
        r = self.call("delete", url(own.pk, f"attachments/{f.pk}/") + "?client_updated_at=soon")
        self.assertEqual(r.status_code, 400)
        f.refresh_from_db()
        self.assertEqual(f.task_id, own.pk)

    def test_without_a_clock_files_stay_on_server_time(self) -> None:
        own = self.personal(self.asha_pc)
        before = timezone.now()
        self.attach(self.asha_pc, own, self.pc_file())
        self.assertGreaterEqual(Task.objects.get(pk=own.pk).client_updated_at, before)
