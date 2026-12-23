"""
BE-01 / BE-02 (be-tasks D7): every task write path sends its live events (contract tasks 8, core 3.7 / 3.14, R1, L7),
inside the saving transaction (F-05a): a rollback leaves no row. The recipients and payloads themselves are tested in
`z_live/test_events.py`; these tests check that each path emits, with which reason, and to whom.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.cache import cache
from django.db import transaction
from django.test import override_settings
from django.utils import timezone

from z_chat import files
from z_chat.models import ChatFile
from z_live import switch
from z_live.models import LiveEvent

from . import task_service, work_tasks
from .models import Device, MemberTodo, Message, Task, TaskPerson
from .task_service import Actor, place
from .test_member_todos import stamp
from .test_tasks_api import API, ApiCase, url
from .todo_move import move_todos


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class EventCase(ApiCase):
    def setUp(self) -> None:
        cache.clear()
        switch.clear_cache()
        super().setUp()
        self.o = f"o{self.owner.pk}"
        self.a = f"m{self.member.pk}"
        self.k = f"m{self.karan.pk}"
        LiveEvent.objects.all().delete()

    def clear(self) -> None:
        LiveEvent.objects.all().delete()

    def rows(self, type: str | None = None) -> list[LiveEvent]:
        qs = LiveEvent.objects.order_by("id")
        return list(qs.filter(type=type) if type else qs)

    def reasons(self, type: str = "task.upsert") -> set[tuple[str, str]]:
        return {(r.recipient, r.data.get("reason")) for r in self.rows(type)}

    def one_reason(self, type: str = "task.upsert") -> str:
        found = {r.data.get("reason") for r in self.rows(type)}
        self.assertEqual(len(found), 1, found)
        return found.pop()


class UpsertTests(EventCase):
    def test_create_edit_and_a_noop_edit(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]})
        self.assertEqual(self.reasons(), {(self.o, "created"), (self.a, "created"), (self.k, "created")})
        self.assertEqual({r.ref for r in self.rows()}, {f"task:{task.pk}"})
        self.clear()
        self.as_owner()
        self.ok(self.call("patch", url(task.pk), {"title": "New words"}))
        self.assertEqual(self.one_reason(), "edited")
        self.clear()
        self.ok(self.call("patch", url(task.pk), {"title": "New words"}))  # nothing changed: nothing sent
        self.assertEqual(self.rows("task.upsert"), [])

    def test_actions_and_undo(self) -> None:
        task = self.assigned()
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.asha, task.pk, "start")
        self.assertTrue(self.one_reason().startswith("action:"))
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.asha, task.pk, "done")
        self.assertTrue(self.one_reason().startswith("action:"))
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.asha, task.pk, "undo")
        self.assertEqual(self.one_reason(), "undone")

    def test_a_rollback_leaves_no_event_f05a(self) -> None:
        task = self.assigned()
        self.clear()
        try:
            with transaction.atomic():
                task_service.edit(self.boss, task.pk, {"title": "Rolled back"})
                self.assertTrue(self.rows("task.upsert"))
                raise RuntimeError("boom")
        except RuntimeError:
            pass
        self.assertEqual(self.rows(), [])

    def test_a_private_personal_task_never_reaches_the_owner(self) -> None:
        own = self.personal(self.asha)
        with self.captureOnCommitCallbacks(execute=True):
            task_service.edit(self.asha, own.pk, {"title": "Mine"})
            task_service.act(self.asha, own.pk, "done")
            task_service.delete(self.asha, own.pk)
        self.assertTrue(self.rows())
        self.assertNotIn(self.o, {r.recipient for r in self.rows()})

    def test_files_added_removed_and_stopped(self) -> None:
        task = self.assigned()
        device = Device.objects.get(member=self.member)
        pc = Actor.for_device(device)
        made = [ChatFile.objects.create(owner=self.owner, by_member=self.member, name=f"f{i}.pdf", size=1,
                                        kind="document", holder=f"d{device.pk}") for i in range(2)]
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.attach(pc, task.pk, made[0].pk)
            task_service.attach(pc, task.pk, made[1].pk)
        self.assertEqual(self.one_reason(), "file_added")
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.detach(pc, task.pk, made[0].pk)
        self.assertEqual(self.one_reason(), "file_removed")
        self.assertEqual(len(self.rows("task.upsert")), 2)  # owner + Asha, once (the stop inside sends no second)
        self.clear()
        rev = Task.objects.get(pk=task.pk).rev
        with transaction.atomic():
            files.stop(ChatFile.objects.get(pk=made[1].pk))  # the sender stops sharing a file on a task
        self.assertEqual(self.one_reason(), "file_removed")
        self.assertGreater(Task.objects.get(pk=task.pk).rev, rev)

    def test_approve_sends_the_repeat_copy_and_its_undo_removes_it(self) -> None:
        task = self.assigned(repeat="week")
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.boss, task.pk, "approve")
        copy = Task.objects.get(repeat_of_id=task.pk)
        by_task = {(r.data["task_id"], r.data["reason"]) for r in self.rows("task.upsert")}
        self.assertIn((copy.pk, "created"), by_task)
        self.assertIn((task.pk, "action:approved"), by_task)
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.boss, task.pk, "undo")
        self.assertFalse(Task.objects.filter(pk=copy.pk).exists())
        self.assertIn(copy.pk, {r.data["task_id"] for r in self.rows("task.removed")})
        self.assertEqual({r.data["reason"] for r in self.rows("task.upsert")}, {"undone"})


class AdminCardTests(EventCase):
    """core C45 / DECISIONS L70: the task card `Message` in the admin chat follows the task live. A hard-deleted card
    sends `admin_chat.message.deleted`; a card moved to someone else sends `deleted` for the old member + `new` for
    the new one; a member's first "seen" sends `admin_read` (side member, state read) for the card."""

    def deleted(self) -> set[tuple[str, int, int]]:
        return {(r.recipient, r.data["member_id"], r.data["message_id"]) for r in self.rows("admin_chat.message.deleted")}

    def new(self) -> set[tuple[str, int, int]]:
        return {(r.recipient, r.data["member_id"], r.data["message"]["id"])
                for r in self.rows("admin_chat.message.new")}

    def test_undoing_an_approve_deletes_the_copys_card(self) -> None:
        task = self.assigned(repeat="week")
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.boss, task.pk, "approve")
        card = Task.objects.get(repeat_of_id=task.pk).message_id
        self.assertIsNotNone(card)
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.boss, task.pk, "undo")
        self.assertFalse(Message.objects.filter(pk=card).exists())
        self.assertEqual(self.deleted(), {(self.o, self.member.pk, card), (self.a, self.member.pk, card)})
        self.assertEqual({r.ref for r in self.rows("admin_chat.message.deleted")}, {f"admin:{card}"})

    def test_reassign_moves_the_card_deleted_then_new(self) -> None:
        task = self.assigned()
        card = task.message_id
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.boss, task.pk, "reassign", member_id=self.karan.pk)
        self.assertEqual(Message.objects.get(pk=card).member_id, self.karan.pk)
        self.assertEqual(self.deleted(), {(self.o, self.member.pk, card), (self.a, self.member.pk, card)})
        self.assertEqual(self.new(), {(self.o, self.karan.pk, card), (self.k, self.karan.pk, card)})
        order = [r.type for r in self.rows() if r.type.startswith("admin_chat.message.") and r.recipient == self.o]
        self.assertEqual(order, ["admin_chat.message.deleted", "admin_chat.message.new"])

    def test_an_any_mode_take_moves_the_card_and_its_undo_moves_it_back(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]}, mode="any",
                             checklist=[{"title": "Draft"}])  # one step: Karan's tick takes AND settles it
        card = task.message_id
        step = task.steps.order_by("position").first()
        self.assertEqual(Message.objects.get(pk=card).member_id, self.member.pk)
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.karan_a, task.pk, "tick", step_id=step.pk)  # an undoable take (L15, settles)
        self.assertEqual(self.deleted(), {(self.o, self.member.pk, card), (self.a, self.member.pk, card)})
        self.assertEqual(self.new(), {(self.o, self.karan.pk, card), (self.k, self.karan.pk, card)})
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.karan_a, task.pk, "undo")
        self.assertEqual(Message.objects.get(pk=card).member_id, self.member.pk)
        self.assertEqual(self.deleted(), {(self.o, self.karan.pk, card), (self.k, self.karan.pk, card)})
        self.assertEqual(self.new(), {(self.o, self.member.pk, card), (self.a, self.member.pk, card)})

    def test_a_take_by_the_first_person_moves_nothing(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]}, mode="any")
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.asha, task.pk, "start")
        self.assertEqual(self.rows("admin_chat.message.deleted"), [])
        self.assertEqual(self.rows("admin_chat.message.new"), [])

    def test_the_members_first_seen_sends_admin_read_for_the_card(self) -> None:
        task = self.assigned()
        card = task.message_id
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.asha, task.pk, "seen")
        rows = {r.recipient: r.data for r in self.rows("admin_chat.read")}
        self.assertEqual(set(rows), {self.o, self.a})
        for data in rows.values():
            self.assertEqual((data["member_id"], data["side"], data["state"], data["ids"]),
                             (self.member.pk, "member", "read", [card]))
        self.assertTrue(Message.objects.get(pk=card).read_by_member)
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.asha, task.pk, "seen")  # already seen: no tick moves
        self.assertEqual(self.rows("admin_chat.read"), [])

    def new_cards(self) -> dict[str, dict]:
        return {r.recipient: r.data["message"] for r in self.rows("admin_chat.message.new")}

    def test_the_moved_card_carries_the_saved_task_and_the_new_members_ticks_finding_3_7(self) -> None:
        """Finding be-int17 #3: the `new` card is rendered after the task row is saved (its embedded task is the new
        member's, with the new status). #7: the card's ticks are the new member's, not the old one's: unread until
        their first look, which sends `admin_read` even though the task is past `sent`."""
        task = self.assigned()
        card = task.message_id
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.asha, task.pk, "seen")
            task_service.act(self.asha, task.pk, "cantdo", note="Away this week")
        self.assertTrue(Message.objects.get(pk=card).read_by_member)
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.boss, task.pk, "reassign", member_id=self.karan.pk)
        cards = self.new_cards()
        self.assertEqual(set(cards), {self.o, self.k})
        for message in cards.values():
            self.assertEqual(message["task"]["member_id"], self.karan.pk)
            self.assertNotEqual(message["task"]["status"], "cantdo")
            self.assertEqual([p["member_id"] for p in message["task"]["people"]], [self.karan.pk])
            self.assertEqual((message["read_by_member"], message["read_by_member_at"], message["delivered_at"]),
                             (False, None, None))
        row = Message.objects.get(pk=card)
        self.assertEqual((row.member_id, row.read_by_member, row.read_by_member_at), (self.karan.pk, False, None))
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.karan_a, task.pk, "seen")  # status is `seen`, not `sent`: still Karan's first look
        rows = {r.recipient: r.data for r in self.rows("admin_chat.read")}
        self.assertEqual(set(rows), {self.o, self.k})
        self.assertEqual(rows[self.o]["ids"], [card])
        self.assertTrue(Message.objects.get(pk=card).read_by_member)
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.karan_a, task.pk, "seen")
        self.assertEqual(self.rows("admin_chat.read"), [])

    def test_a_take_and_its_undo_render_the_saved_task_finding_3(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]}, mode="any",
                             checklist=[{"title": "Draft"}])  # one step: Karan's tick takes AND settles it
        card = task.message_id
        step = task.steps.order_by("position").first()
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.karan_a, task.pk, "tick", step_id=step.pk)
        cards = self.new_cards()
        self.assertEqual(set(cards), {self.o, self.k})
        for message in cards.values():
            self.assertEqual(message["task"]["member_id"], self.karan.pk)
            self.assertEqual(message["task"]["status"], "review")  # saved before the render, never the old `sent`
            self.assertEqual([p["member_id"] for p in message["task"]["people"]], [self.karan.pk])
            self.assertTrue(message["read_by_member"])  # the taker has looked at it: it is theirs and started
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.karan_a, task.pk, "undo")
        cards = self.new_cards()
        self.assertEqual(set(cards), {self.o, self.a})
        for message in cards.values():
            self.assertEqual(message["task"]["member_id"], self.member.pk)
            self.assertEqual(message["task"]["status"], "sent")
            self.assertEqual(sorted(p["member_id"] for p in message["task"]["people"]),
                             sorted([self.member.pk, self.karan.pk]))
            self.assertFalse(message["read_by_member"])  # Asha never looked at it
        self.assertFalse(Message.objects.get(pk=card).read_by_member)

    def test_live_off_sends_none_of_them(self) -> None:
        task = self.assigned()
        with self.settings(ZINWE_LIVE_DEFAULT="off"):
            switch.clear_cache()
            self.clear()
            with self.captureOnCommitCallbacks(execute=True):
                task_service.act(self.asha, task.pk, "seen")
                task_service.act(self.boss, task.pk, "reassign", member_id=self.karan.pk)
            switch.clear_cache()
        self.assertEqual(self.rows(), [])


class RemovedTests(EventCase):
    def test_any_mode_take_removes_the_others(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]}, mode="any")
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.karan_a, task.pk, "start")
        removed = [(r.recipient, r.data["reason"]) for r in self.rows("task.removed")]
        self.assertEqual(removed, [(self.a, "taken")])
        self.assertIn(self.k, {r.recipient for r in self.rows("task.upsert")})

    def test_personal_delete_reaches_the_owner_only_when_it_could_read_it(self) -> None:
        own = self.personal(self.asha)
        Task.objects.filter(pk=own.pk).update(visibility=Task.Visibility.OWNER_CAN_READ)
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.delete(self.asha, own.pk)
        self.assertEqual({(r.recipient, r.data["reason"]) for r in self.rows("task.removed")},
                         {(self.o, "deleted"), (self.a, "deleted")})


class PlacedTests(EventCase):
    def test_placed_goes_to_the_viewer_only(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]})
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            place(self.asha, task.pk, "today")
            place(self.boss, task.pk, "next")
        rows = [(r.recipient, r.data["board"]["lane"], r.data["board"]["placed"]) for r in self.rows("task.placed")]
        self.assertEqual(rows, [(self.a, "today", True), (self.o, "next", True)])
        self.assertEqual(self.rows("task.upsert"), [])  # the Task JSON didn't change (L37)

    def test_drag_to_done_is_an_upsert(self) -> None:
        task = self.assigned()
        self.clear()
        with self.captureOnCommitCallbacks(execute=True):
            place(self.asha, task.pk, "done")
        self.assertTrue(self.one_reason().startswith("action:"))
        self.assertEqual(self.rows("task.placed"), [])


class ThreadTests(EventCase):
    def test_a_task_thread_line_also_goes_to_the_admin_chat_l7(self) -> None:
        task = self.assigned()
        self.clear()
        self.as_device(self.token)
        self.ok(self.call("post", url(task.pk, "chat/"), {"body": "On it"}), 201)
        types = {r.type for r in self.rows()}
        self.assertTrue({"task.chat.message.new", "admin_chat.message.new"} <= types, types)
        self.assertEqual({r.recipient for r in self.rows("task.chat.message.new")}, {self.o, self.a})

    def test_the_owner_read_sends_task_chat_read_and_admin_read(self) -> None:
        task = self.assigned()
        self.as_device(self.token)
        self.ok(self.call("post", url(task.pk, "chat/"), {"body": "On it"}), 201)
        self.clear()
        self.as_owner()
        self.call("post", url(task.pk, "chat/read/"))
        self.assertTrue(self.rows("task.chat.read"))
        admin = self.rows("admin_chat.read")
        self.assertTrue(admin)
        self.assertEqual(admin[0].data.get("side", "owner"), "owner")
        self.assertFalse(Message.objects.filter(about_task=task, sender="member", read_by_owner=False).exists())
        self.clear()
        self.call("post", url(task.pk, "chat/read/"))  # nothing new to read: no admin_chat.read again
        self.assertEqual(self.rows("admin_chat.read"), [])


class LegacyPathTests(EventCase):
    def test_legacy_todo_put_and_delete_emit(self) -> None:
        from .test_member_todos import todo_url

        self.as_device(self.token)
        put = self.client.put(todo_url(), {"title": "From an old agent", "updated_at": stamp(-1).isoformat()},
                              format="json")
        self.assertEqual(put.status_code, 201, put.content)
        self.assertEqual(self.reasons(), {(self.a, "created")})  # private: the owner gets nothing
        self.clear()
        self.client.put(todo_url(), {"title": "Edited by the old agent", "updated_at": stamp(0).isoformat()},
                        format="json")
        self.assertEqual(self.one_reason(), "edited")
        self.clear()
        gone = self.client.delete(todo_url(), {"updated_at": stamp(1).isoformat()}, format="json")
        self.assertIn(gone.status_code, (200, 204), gone.content)
        self.assertEqual({(r.recipient, r.data["reason"]) for r in self.rows("task.removed")}, {(self.a, "deleted")})

    def test_legacy_task_routes_emit_too(self) -> None:
        """Old agents and the v1.6 dashboard (`/api/devices/tasks/…`) go through the same service: same events."""
        from .test_tasks import task_url

        task = self.assigned()
        self.clear()
        self.as_owner()
        self.ok(self.call("patch", task_url(task.pk), {"title": "Edited on the old page"}))
        self.assertEqual(self.reasons(), {(self.o, "edited"), (self.a, "edited")})
        self.clear()
        self.as_device(self.token)
        self.ok(self.call("post", task_url(task.pk) + "action/", {"action": "start"}))
        self.assertTrue(self.one_reason().startswith("action:"))
        self.clear()
        self.ok(self.call("post", task_url(task.pk) + "chat/", {"body": "From the 1.5 tray"}), 201)
        self.assertEqual({r.recipient for r in self.rows("task.chat.message.new")}, {self.o, self.a})
        self.assertEqual({r.recipient for r in self.rows("admin_chat.message.new")}, {self.o, self.a})
        self.clear()
        self.as_owner()
        self.ok(self.call("post", task_url(task.pk) + "chat/read/"))
        self.assertTrue(self.rows("task.chat.read"))
        self.assertEqual([(r.recipient, r.data["side"]) for r in self.rows("admin_chat.read")],
                         [(self.o, "owner"), (self.a, "owner")])
        self.clear()
        self.ok(self.call("post", task_url(task.pk) + "action/", {"action": "approve"}))
        self.assertEqual(self.reasons(), {(self.o, "action:approved"), (self.a, "action:approved")})

    def test_the_post_switch_move_sends_moved(self) -> None:
        MemberTodo.objects.create(owner=self.owner, member=self.member, client_id="aaaaaaaa11111111",
                                  title="Window to-do", updated_at=stamp(-30))
        self.clear()
        result = move_todos()
        self.assertEqual(result.created, 1)
        self.assertEqual(self.one_reason(), "moved")
        self.clear()
        self.assertEqual(move_todos().changed_ids, [])
        self.assertEqual(self.rows(), [])


class ReviewFixEventTests(EventCase):
    """be-tasks D5-D7 review (wave 4): findings 1, 11, 13."""

    def test_a_window_delete_the_move_reapplies_is_task_removed_finding_1(self) -> None:
        row = MemberTodo.objects.create(owner=self.owner, member=self.member, client_id="bbbbbbbb22222222",
                                        title="Window to-do", updated_at=stamp(-30))
        move_todos()
        task = Task.objects.get(member=self.member, client_id="bbbbbbbb22222222")
        self.clear()
        # The v1.6 process deletes the row in the deploy window; the post-switch move runs again.
        MemberTodo.objects.filter(pk=row.pk).update(deleted_at=stamp(-1), updated_at=stamp(-1), title="")
        result = move_todos()
        self.assertEqual((result.reapplied, result.changed_ids), (1, [task.pk]))
        self.assertEqual(self.rows("task.upsert"), [])
        removed = self.rows("task.removed")
        self.assertEqual({(r.recipient, r.data["reason"]) for r in removed}, {(self.o, "deleted"), (self.a, "deleted")})
        self.assertEqual({r.data["rev"] for r in removed}, {Task.objects.get(pk=task.pk).rev})

    def test_a_merged_delete_is_removed_and_a_row_made_deleted_sends_nothing_finding_1(self) -> None:
        from .test_member_todos import todo_url

        self.as_device(self.token)
        made = self.client.put(todo_url("cccccccc33333333"), {"title": "Made by the new process",
                                                              "updated_at": stamp(-5).isoformat()}, format="json")
        self.assertEqual(made.status_code, 201, made.content)
        MemberTodo.objects.create(owner=self.owner, member=self.member, client_id="cccccccc33333333", title="",
                                  updated_at=stamp(-1), deleted_at=stamp(-1))  # the old process deleted it later
        MemberTodo.objects.create(owner=self.owner, member=self.member, client_id="dddddddd44444444", title="",
                                  updated_at=stamp(-2), deleted_at=stamp(-2))  # deleted before anyone saw a task
        self.clear()
        result = move_todos()
        self.assertEqual((result.merged, result.created), (1, 1))
        self.assertEqual(self.rows("task.upsert"), [])
        merged = Task.objects.get(member=self.member, client_id="cccccccc33333333")
        self.assertIsNotNone(merged.deleted_at)
        # The merged task is the new process's private one: Asha's devices drop it, the owner hears nothing.
        self.assertEqual([(r.recipient, r.data["task_id"]) for r in self.rows("task.removed")], [(self.a, merged.pk)])

    def test_a_respread_moves_and_sends_the_other_tiles_finding_11(self) -> None:
        a, b = self.assigned(title="a"), self.assigned(title="b")
        place(self.boss, a.pk, "next")
        from .models import TaskPlacement

        TaskPlacement.objects.filter(task=a).update(rank="0" * 29 + "1")
        old = TaskPlacement.objects.get(task=a).updated_at
        self.clear()
        with transaction.atomic():
            place(self.boss, b.pk, "next")  # before a: the lane is spread again
        moved = TaskPlacement.objects.get(task=a)
        self.assertGreater(moved.updated_at, old)
        sent = {r.data["task_id"]: r.data for r in self.rows("task.placed")}
        self.assertEqual(set(sent), {a.pk, b.pk})
        self.assertEqual({r.recipient for r in self.rows("task.placed")}, {self.o})
        self.assertEqual(sent[a.pk]["board"]["rank"], moved.rank)
        self.assertEqual(sent[a.pk]["updated_at"], moved.updated_at.isoformat().replace("+00:00", "Z"))

    def test_a_file_that_grows_too_old_updates_its_task_finding_13(self) -> None:
        task = self.assigned()
        device = Device.objects.get(member=self.member)
        pc = Actor.for_device(device)
        live, stopped = (ChatFile.objects.create(owner=self.owner, by_member=self.member, name=f"{n}.pdf", size=1,
                                                 kind="document", holder=f"d{device.pk}") for n in ("live", "stop"))
        with self.captureOnCommitCallbacks(execute=True):
            task_service.attach(pc, task.pk, live.pk)
            task_service.attach(pc, task.pk, stopped.pk)
        with transaction.atomic():
            files.stop(ChatFile.objects.get(pk=stopped.pk))
        ChatFile.objects.filter(task=task).update(expires_at=timezone.now() - timedelta(minutes=1))
        stopped_state_at = ChatFile.objects.get(pk=stopped.pk).state_at
        rev = Task.objects.get(pk=task.pk).rev
        self.clear()
        before = timezone.now()
        result = files.prune_chat_files()
        self.assertEqual((result.expired, result.failed), (2, []))
        self.assertEqual(Task.objects.get(pk=task.pk).rev, rev + 1)
        # DECISIONS L79 be-drive (1): a task file turning old sends reason `file_state`, and prune sets its `state_at`
        # (a stopped file keeps showing `stopped` and keeps its own `state_at`).
        self.assertEqual(self.reasons(), {(self.o, "file_state"), (self.a, "file_state")})
        self.assertGreaterEqual(ChatFile.objects.get(pk=live.pk).state_at, before)
        self.assertEqual(ChatFile.objects.get(pk=stopped.pk).state_at, stopped_state_at)
        states = {a["name"]: a["state"] for a in self.rows("task.upsert")[0].data["task"]["attachments"]}
        self.assertEqual(states, {"live.pdf": "old", "stop.pdf": "stopped"})
        self.clear()
        files.prune_chat_files()  # nothing new grew old: nothing sent
        self.assertEqual(self.rows(), [])
