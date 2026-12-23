"""v1.6 TASK-03: server undo (`action: "undo"`, `my_undo`, the 5-min lock, `rev`), contract _v2/contracts/tasks.md 6.2."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Iterator
from unittest import mock

import threading
from unittest import skipUnless

from django.db import connection
from django.db.models import NOT_PROVIDED
from django.utils import timezone
from rest_framework import status
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_auth._testing import CommitTestCase
from z_auth.models import User

from .models import Device, Member, Message, Task, TaskActivity, TaskPerson, TaskStep
from .owner_feed import feed
from .task_undo import TASK_KEYS, UNDO_WINDOW
from .test_member_todos import todo_url
from .test_plan_limits import PlanTestCase
from .test_tasks import TASKS_URL, TaskTestCase, action_url
from .test_team_tasks import TeamTaskCase
from .tests import MEMBERS_URL, DeviceTestCase


@contextmanager
def clock(when: datetime) -> Iterator[None]:
    with mock.patch("django.utils.timezone.now", return_value=when):
        yield


class UndoCase(TeamTaskCase):
    def setUp(self) -> None:
        super().setUp()
        User.objects.filter(pk=self.owner.pk).update(full_name="Neha Kapoor")
        self.owner.refresh_from_db()

    # --- helpers --------------------------------------------------------------------------------

    def state(self, task_id: int) -> dict[str, Any]:
        t = Task.objects.get(pk=task_id)
        return {
            "task": {k: getattr(t, k) for k in TASK_KEYS},
            "people": sorted(
                (p.member_id, p.seen_at, p.started_at, p.done_at, p.flag, p.flag_note)
                for p in TaskPerson.objects.filter(task_id=task_id)
            ),
            "steps": sorted((s.pk, s.done, s.done_by_id, s.done_at) for s in TaskStep.objects.filter(task_id=task_id)),
        }

    def row(self, body: dict[str, Any]) -> TaskActivity:
        return TaskActivity.objects.get(pk=body["my_undo"]["activity_id"])

    def undo_member(self, task_id: int, when: datetime | None = None, token: str | None = None, **extra: Any):  # type: ignore[no-untyped-def]
        if when is None:
            return self.member_act(task_id, "undo", token=token, **extra)
        with clock(when):
            return self.member_act(task_id, "undo", token=token, **extra)

    def undo_owner(self, task_id: int, when: datetime | None = None, **extra: Any):  # type: ignore[no-untyped-def]
        if when is None:
            return self.owner_act(task_id, "undo", **extra)
        with clock(when):
            return self.owner_act(task_id, "undo", **extra)

    def assert_refused(self, response: Any, code: str) -> dict[str, Any]:
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.content)
        body = response.json()
        self.assertEqual(body["code"], code)
        self.assertTrue(body["detail"])
        self.assertIn("id", body["task"])
        return body


class MemberUndoTests(UndoCase):
    def test_member_done_answer_has_my_undo(self) -> None:
        task = self.make()
        body = self.member_act(task["id"], "done").json()
        self.assertEqual(body["status"], "review")
        mine = body["my_undo"]
        self.assertEqual(mine["action"], "done")
        self.assertTrue(295 <= mine["seconds_left"] <= 300, mine)
        row = self.row(body)
        self.assertEqual(row.undo_until, row.at + UNDO_WINDOW)
        self.assertEqual(body["activity"][-1]["id"], row.pk)
        self.assertIsNotNone(body["activity"][-1]["undo_until"])
        self.assertIsNone(body["activity"][-1]["undone_at"])

    def test_undo_at_4_59_restores_the_exact_previous_state(self) -> None:
        task = self.make(steps=["One", "Two"])
        self.member_act(task["id"], "start")
        self.member_act(task["id"], "tick", step_id=task["steps"][0]["id"])
        self.member_act(task["id"], "help", note="Which file?")
        self.owner_act(task["id"], "reply", note="The October one.")
        before = self.state(task["id"])
        done = self.member_act(task["id"], "done", note="Sent.").json()
        self.assertEqual(done["status"], "review")
        row = self.row(done)
        r = self.undo_member(task["id"], row.at + timedelta(minutes=4, seconds=59))
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.state(task["id"]), before)
        body = r.json()
        self.assertEqual(body["status"], "progress")
        self.assertIsNone(body["my_undo"])
        self.assertEqual((body["activity"][-1]["action"], body["activity"][-1]["note"]), ("undone", "done"))
        row.refresh_from_db()
        self.assertIsNotNone(row.undone_at)

    def test_undo_at_5_01_is_locked(self) -> None:
        task = self.make()
        row = self.row(self.member_act(task["id"], "done").json())
        r = self.undo_member(task["id"], row.at + timedelta(minutes=5, seconds=1))
        body = self.assert_refused(r, "undo_locked")
        self.assertEqual(body["detail"], "This task is locked. Ask Neha to reopen it.")
        self.assertEqual(body["task"]["status"], "review")
        self.assertIn("me", body["task"])
        self.assertEqual(Task.objects.get(pk=task["id"]).status, "review")

    def test_owner_approved_after_the_done_is_a_conflict(self) -> None:
        task = self.make()
        done = self.member_act(task["id"], "done").json()
        self.owner_act(task["id"], "approve")
        body = self.assert_refused(self.undo_member(task["id"], undo_of=done["my_undo"]["activity_id"]), "undo_conflict")
        self.assertEqual(body["detail"], "Neha has already changed it.")
        self.assertEqual(body["task"]["status"], "approved")

    def test_another_member_cannot_undo_and_the_owner_cannot_undo_a_members_done(self) -> None:
        body = self.team(steps=[], in_order=False)
        done = self.device_act(self.token, body["id"], "finish").json()
        activity_id = done["my_undo"]["activity_id"]
        self.assert_refused(self.undo_member(body["id"], token=self.karan_token, undo_of=activity_id), "undo_not_yours")
        self.assert_refused(self.undo_owner(body["id"], undo_of=activity_id), "undo_not_yours")
        # Without undo_of, neither has anything of their own to undo.
        self.assert_refused(self.undo_member(body["id"], token=self.karan_token), "nothing_to_undo")
        self.assert_refused(self.undo_owner(body["id"]), "nothing_to_undo")
        self.assertIsNone(TaskActivity.objects.get(pk=activity_id).undone_at)

    def test_undo_twice_is_a_no_op(self) -> None:
        task = self.make()
        self.member_act(task["id"], "start")
        activity_id = self.member_act(task["id"], "done").json()["my_undo"]["activity_id"]
        first = self.undo_member(task["id"], undo_of=activity_id)
        self.assertEqual(first.status_code, 200)
        rev = first.json()["rev"]
        for extra in ({"undo_of": activity_id}, {}):
            again = self.undo_member(task["id"], **extra)
            self.assertEqual(again.status_code, 200, again.content)
            self.assertEqual((again.json()["status"], again.json()["rev"]), ("progress", rev))
        self.assertEqual(TaskActivity.objects.filter(task_id=task["id"], action="undone").count(), 1)

    def test_multi_person_finish_undo_clears_only_their_own_done(self) -> None:
        body = self.team(steps=[], in_order=False)
        self.device_act(self.karan_token, body["id"], "start")
        mine = self.device_act(self.token, body["id"], "finish").json()
        self.assertEqual(mine["status"], "progress")
        self.assertEqual(mine["my_undo"]["action"], "finished")
        # Someone else's seen since does not block the undo.
        self.device_act(self.emily_token, body["id"], "seen")
        before = {p.member_id: p for p in TaskPerson.objects.filter(task_id=body["id"])}
        r = self.undo_member(body["id"])
        self.assertEqual(r.status_code, 200, r.content)
        after = {p.member_id: p for p in TaskPerson.objects.filter(task_id=body["id"])}
        self.assertIsNone(after[self.member.id].done_at)
        self.assertIsNotNone(before[self.member.id].done_at)
        for mid in (self.karan.id, self.emily.id):
            p, q = before[mid], after[mid]
            self.assertEqual((p.seen_at, p.started_at, p.done_at), (q.seen_at, q.started_at, q.done_at))
        self.assertIsNotNone(after[self.emily.id].seen_at)
        self.assertEqual(r.json()["status"], "progress")

    def test_finish_undo_is_a_conflict_once_someone_else_settled_the_task(self) -> None:
        body = self.team(member_ids=[self.member.id, self.karan.id], steps=[], in_order=False)
        self.device_act(self.karan_token, body["id"], "start")
        mine = self.device_act(self.token, body["id"], "finish").json()
        self.assertEqual((mine["status"], mine["my_undo"]["action"]), ("progress", "finished"))
        self.assertEqual(self.device_act(self.karan_token, body["id"], "finish").json()["status"], "review")
        r = self.assert_refused(self.undo_member(body["id"]), "undo_conflict")
        self.assertEqual(r["detail"], "Karan has already changed it.")
        self.assertIsNotNone(TaskPerson.objects.get(task_id=body["id"], member=self.member).done_at)

    def test_tick_that_settles_the_task_is_undone_as_done(self) -> None:
        body = self.team(member_ids=[self.member.id], steps=[{"title": "one", "owner_id": None}], in_order=False)
        sid = body["steps"][0]["id"]
        self.device_act(self.token, body["id"], "start")
        ticked = self.device_act(self.token, body["id"], "tick", step_id=sid).json()
        self.assertEqual(ticked["status"], "review")
        self.assertEqual(ticked["my_undo"]["action"], "done")
        r = self.undo_member(body["id"])
        self.assertEqual(r.status_code, 200, r.content)
        task = r.json()
        self.assertEqual(task["status"], "progress")
        self.assertIsNotNone(task["people"][0]["started_at"])
        self.assertFalse(task["steps"][0]["done"])
        self.assertIsNone(task["steps"][0]["done_by_id"])
        self.assertIsNone(task["people"][0]["done_at"])

    def test_any_mode_tick_that_takes_and_settles_puts_the_others_back(self) -> None:
        body = self.team(mode="any", in_order=False, steps=[{"title": "x", "owner_id": None}])
        ticked = self.device_act(self.emily_token, body["id"], "tick", step_id=body["steps"][0]["id"]).json()
        self.assertEqual((ticked["status"], [p["member_id"] for p in ticked["people"]]), ("review", [self.emily.id]))
        r = self.undo_member(body["id"], token=self.emily_token)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(set(TaskPerson.objects.filter(task_id=body["id"]).values_list("member_id", flat=True)),
                         {self.member.id, self.karan.id, self.emily.id})
        self.assertEqual(Task.objects.get(pk=body["id"]).status, "sent")

    def test_undo_of_another_tasks_activity_is_nothing_to_undo(self) -> None:
        a = self.make(title="A")
        b = self.make(title="B")
        other = self.member_act(a["id"], "done").json()["my_undo"]["activity_id"]
        self.assert_refused(self.undo_member(b["id"], undo_of=other), "nothing_to_undo")
        self.assertEqual(Task.objects.get(pk=a["id"]).status, "review")

    def test_undo_of_a_row_that_is_not_undoable(self) -> None:
        task = self.make()
        seen = self.member_act(task["id"], "seen").json()
        row = next(a for a in seen["activity"] if a["action"] == "seen")
        self.assert_refused(self.undo_member(task["id"], undo_of=row["id"]), "nothing_to_undo")
        self.assert_refused(self.undo_member(task["id"]), "nothing_to_undo")


class OwnerUndoTests(UndoCase):
    def test_approve_a_review_task_then_undo_goes_back_to_review(self) -> None:
        task = self.make()
        self.member_act(task["id"], "done")
        before = self.state(task["id"])
        approved = self.owner_act(task["id"], "approve").json()
        self.assertEqual(approved["my_undo"]["action"], "approved")
        r = self.undo_owner(task["id"])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["status"], "review")
        self.assertEqual(self.state(task["id"]), before)

    def test_reopen_then_undo_restores_the_cleared_done(self) -> None:
        for first in ("approve", None):
            with self.subTest(after=first or "review"):
                task = self.make()
                self.member_act(task["id"], "done")
                if first:
                    self.owner_act(task["id"], first)
                before = self.state(task["id"])
                reopened = self.owner_act(task["id"], "reopen", note="Again").json()
                self.assertEqual(reopened["status"], "progress")
                self.assertIsNone(reopened["people"][0]["done_at"])
                r = self.undo_owner(task["id"], undo_of=reopened["my_undo"]["activity_id"])
                self.assertEqual(r.status_code, 200, r.content)
                self.assertEqual(r.json()["status"], "approved" if first else "review")
                self.assertEqual(self.state(task["id"]), before)

    def test_cancel_then_undo_goes_back(self) -> None:
        task = self.make()
        self.member_act(task["id"], "start")
        before = self.state(task["id"])
        self.owner_act(task["id"], "cancel")
        r = self.undo_owner(task["id"])
        self.assertEqual(r.json()["status"], "progress")
        self.assertEqual(self.state(task["id"]), before)

    def test_owner_too_late(self) -> None:
        task = self.make()
        row = self.row(self.owner_act(task["id"], "approve").json())
        body = self.assert_refused(self.undo_owner(task["id"], row.at + timedelta(minutes=5, seconds=1)), "undo_locked")
        self.assertEqual(body["detail"], "Too late to undo. Use Reopen.")
        self.assertNotIn("me", body["task"])

    def test_undo_of_approve_deletes_the_unseen_repeat_copy(self) -> None:
        body = self.team(member_ids=[self.karan.id], steps=[], repeat="week")
        approved = self.owner_act(body["id"], "approve").json()
        copy = Task.objects.get(repeat_of_id=body["id"])
        row = TaskActivity.objects.get(pk=approved["my_undo"]["activity_id"])
        self.assertEqual(row.after["repeat_copy_id"], copy.pk)
        message_id = copy.message_id
        r = self.undo_owner(body["id"])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(Task.objects.filter(pk=copy.pk).exists())
        self.assertFalse(Message.objects.filter(pk=message_id).exists())
        self.assertEqual(r.json()["status"], "sent")
        # Approving again makes a fresh copy.
        self.owner_act(body["id"], "approve")
        self.assertEqual(Task.objects.filter(repeat_of_id=body["id"]).count(), 1)

    def test_undo_of_approve_keeps_a_copy_already_seen(self) -> None:
        body = self.team(member_ids=[self.karan.id], steps=[], repeat="week")
        self.owner_act(body["id"], "approve")
        copy = Task.objects.get(repeat_of_id=body["id"])
        self.device_act(self.karan_token, copy.pk, "seen")
        r = self.assert_refused(self.undo_owner(body["id"]), "undo_conflict")
        self.assertEqual(r["detail"], "The next copy has already started.")
        self.assertTrue(Task.objects.filter(pk=copy.pk).exists())
        self.assertEqual(Task.objects.get(pk=body["id"]).status, "approved")

    def test_my_undo_is_per_caller(self) -> None:
        task = self.make()
        self.member_act(task["id"], "done")
        self.as_owner()
        self.assertIsNone(self.client.get(f"{TASKS_URL}{task['id']}/").json()["my_undo"])
        self.owner_act(task["id"], "approve")
        self.as_device(self.token)
        # The member's done is still in its window, but the owner's approve changed it: still listed for them (the undo
        # itself answers undo_conflict); the owner's approve never shows on the member's side.
        mine = self.client.get(f"{TASKS_URL}{task['id']}/").json()["my_undo"]
        self.assertEqual(mine["action"], "done")
        self.as_owner()
        self.assertEqual(self.client.get(f"{TASKS_URL}{task['id']}/").json()["my_undo"]["action"], "approved")


class OldReopenPathTests(UndoCase):
    """Zinwe windows older than 1.6 take a review task back with start / untick: only inside the 5-min window."""

    def test_start_on_review_inside_the_window_works_and_marks_the_done_undone(self) -> None:
        task = self.make()
        row = self.row(self.member_act(task["id"], "done").json())
        with clock(row.at + timedelta(minutes=4)):
            r = self.member_act(task["id"], "start")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["status"], "progress")
        row.refresh_from_db()
        self.assertIsNotNone(row.undone_at)

    def test_start_on_review_after_the_window_is_locked(self) -> None:
        task = self.make()
        row = self.row(self.member_act(task["id"], "done").json())
        with clock(row.at + timedelta(minutes=5, seconds=1)):
            r = self.member_act(task["id"], "start")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"action": ["This task is locked. Ask Neha to reopen it."]})
        self.assertEqual(Task.objects.get(pk=task["id"]).status, "review")

    def test_untick_on_review(self) -> None:
        body = self.team(member_ids=[self.member.id], steps=[{"title": "one", "owner_id": None}], in_order=False)
        sid = body["steps"][0]["id"]
        row = self.row(self.device_act(self.token, body["id"], "tick", step_id=sid).json())
        with clock(row.at + timedelta(minutes=5, seconds=1)):
            r = self.device_act(self.token, body["id"], "untick", step_id=sid)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"action": ["This task is locked. Ask Neha to reopen it."]})
        self.assertTrue(TaskStep.objects.get(pk=sid).done)
        with clock(row.at + timedelta(minutes=4)):
            r = self.device_act(self.token, body["id"], "untick", step_id=sid)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["status"], "progress")


class TodoLockTests(UndoCase):
    def put(self, at: datetime, **body: Any):  # type: ignore[no-untyped-def]
        self.as_device(self.token)
        return self.client.put(todo_url(), {"title": "Call Karan", "updated_at": at.isoformat(), **body}, format="json")

    def test_reopen_after_5_minutes_keeps_done_but_applies_the_rest(self) -> None:
        start = (timezone.now() - timedelta(minutes=10)).replace(microsecond=0)
        self.put(start)
        done_at = start + timedelta(seconds=30)
        self.put(done_at, status="done")
        body = self.put(done_at + timedelta(minutes=6), status="open", title="Call Karan back").json()
        self.assertEqual((body["status"], body["title"]), ("done", "Call Karan back"))
        # v1.7 (TASK-06): the to-do is a personal task; its done time is the member's TaskPerson.done_at.
        task = Task.objects.get(kind=Task.Kind.PERSONAL)
        self.assertEqual(task.people.get().done_at, done_at)
        self.assertEqual(datetime.fromisoformat(body["done_at"].replace("Z", "+00:00")), done_at)

    def test_reopen_inside_5_minutes_works(self) -> None:
        start = (timezone.now() - timedelta(minutes=10)).replace(microsecond=0)
        self.put(start)
        done_at = start + timedelta(seconds=30)
        self.put(done_at, status="done")
        body = self.put(done_at + timedelta(minutes=4), status="open").json()
        self.assertEqual((body["status"], body["done_at"]), ("open", None))


class FeedRevAndShapeTests(UndoCase):
    def test_owner_feed_drops_an_undone_done(self) -> None:
        since = timezone.now() - timedelta(seconds=1)
        task = self.make()
        self.member_act(task["id"], "done")
        self.assertEqual(len([i for i in feed(self.owner, since)["items"] if i["kind"] == "task"]), 1)
        self.undo_member(task["id"])
        self.assertEqual([i for i in feed(self.owner, since)["items"] if i["kind"] == "task"], [])

    def test_rev_goes_up_on_every_saving_action_and_never_down(self) -> None:
        task = self.make(steps=["One"])
        self.assertEqual(task["rev"], 1)
        revs = [task["rev"]]
        steps = [
            lambda: self.member_act(task["id"], "seen"),
            lambda: self.member_act(task["id"], "start"),
            lambda: self.member_act(task["id"], "tick", step_id=task["steps"][0]["id"]),
            lambda: self.undo_member(task["id"]),
            lambda: self.member_act(task["id"], "done"),
            lambda: self.owner_act(task["id"], "approve"),
            lambda: self.undo_owner(task["id"]),
            lambda: self.owner_act(task["id"], "approve"),
            lambda: self.owner_act(task["id"], "reopen"),
            lambda: self.owner_act(task["id"], "cancel"),
            lambda: self.owner_act(task["id"], "restore"),
        ]
        for step in steps:
            r = step()
            self.assertEqual(r.status_code, 200, r.content)
            revs.append(r.json()["rev"])
        self.assertEqual(revs, sorted(set(revs)), revs)
        # A refused action changes nothing.
        self.assertEqual(self.member_act(task["id"], "help").status_code, 400)
        self.assertEqual(Task.objects.get(pk=task["id"]).rev, revs[-1])

    def test_a_stale_copy_cannot_move_rev_down(self) -> None:
        task = self.make()
        stale = Task.objects.get(pk=task["id"])
        self.member_act(task["id"], "seen")
        self.member_act(task["id"], "start")
        high = Task.objects.get(pk=task["id"]).rev
        stale.save(update_fields=["note"])
        self.assertEqual(Task.objects.get(pk=task["id"]).rev, high + 1)

    def test_legacy_shapes_and_action_words(self) -> None:
        task = self.make()
        self.member_act(task["id"], "done")
        self.undo_member(task["id"])  # a done straight from "sent" goes back to "sent"
        self.as_device(self.token)
        rows = self.client.get(TASKS_URL).json()
        self.assertIsInstance(rows, list)
        self.assertEqual(rows[0]["status"], "sent")
        for key in ("id", "member_id", "title", "status", "steps", "activity", "people", "me"):
            self.assertIn(key, rows[0])
        self.assertTrue(all(len(a) <= 16 for a in TaskActivity.objects.values_list("action", flat=True)))

    def test_old_schema_inserts_still_work(self) -> None:
        """0032-era code inserting rows without the new columns (a rolling deploy) still works."""
        self.assertIsNot(Task._meta.get_field("rev").db_default, NOT_PROVIDED)
        for name in ("undo_until", "undone_at", "before", "after"):
            self.assertTrue(TaskActivity._meta.get_field(name).null, name)
        now = timezone.now()
        with connection.cursor() as cur:
            cur.execute(
                "INSERT INTO z_devices_task (owner_id, member_id, title, note, priority, status, help_note, "
                "status_changed_at, status_changed_by, created_at, updated_at) "
                "VALUES (%s, %s, 'Old', '', 'normal', 'sent', '', %s, 'owner', %s, %s)",
                [self.owner.pk, self.member.pk, now, now, now],
            )
        old = Task.objects.get(title="Old")
        self.assertEqual(old.rev, 1)
        with connection.cursor() as cur:
            cur.execute(
                "INSERT INTO z_devices_taskactivity (task_id, at, by, action, note) VALUES (%s, %s, 'owner', 'created', '')",
                [old.pk, now],
            )
        row = TaskActivity.objects.get(task=old)
        self.assertEqual((row.undo_until, row.undone_at, row.before, row.after), (None, None, None, None))


class ReviewFixesTests(UndoCase):
    def test_message_list_cards_show_my_undo_for_the_member_not_the_owner(self) -> None:
        task = self.make()
        self.member_act(task["id"], "done")
        self.owner_act(task["id"], "approve")  # the owner's undo is now open too
        self.as_device(self.token)
        cards = [m["task"] for m in self.client.get("/api/devices/messages/").json() if m.get("task")]
        self.assertTrue(cards)
        for card in cards:
            self.assertEqual((card["my_undo"] or {}).get("action"), "done")

    def test_chat_line_in_the_copys_thread_keeps_the_copy(self) -> None:
        body = self.team(member_ids=[self.karan.id], steps=[], repeat="week")
        self.owner_act(body["id"], "approve")
        copy = Task.objects.get(repeat_of_id=body["id"])
        Message.objects.create(owner=self.owner, member=self.karan, sender=Message.Sender.MEMBER, body="hi", about_task=copy)
        self.assert_refused(self.undo_owner(body["id"]), "undo_conflict")
        self.assertTrue(Task.objects.filter(pk=copy.pk).exists())

    def test_first_seen_by_a_second_person_bumps_rev(self) -> None:
        body = self.team(member_ids=[self.karan.id], steps=[])
        self.member_act(body["id"], "seen")  # status leaves "sent"
        before = Task.objects.get(pk=body["id"]).rev
        self.device_act(self.karan_token, body["id"], "seen")
        self.assertGreater(Task.objects.get(pk=body["id"]).rev, before)

    def test_undo_will_not_put_back_a_deactivated_member(self) -> None:
        body = self.team(mode="any", in_order=False, steps=[{"title": "x", "owner_id": None}])
        self.device_act(self.emily_token, body["id"], "tick", step_id=body["steps"][0]["id"])
        Member.objects.filter(pk=self.karan.pk).update(is_active=False)
        r = self.assert_refused(self.undo_member(body["id"], token=self.emily_token), "undo_conflict")
        self.assertEqual(Task.objects.get(pk=body["id"]).status, "review")


@skipUnless(connection.vendor == "postgresql", "select_for_update only locks on PostgreSQL")
class UndoRaceTests(CommitTestCase):
    """Contract 9.4 T2: a member's undo racing the owner's approve on the same task. One wins, the other is refused."""

    client_class = APIClient
    def setUp(self) -> None:
        # Not `setUp = TaskTestCase.setUp`: its zero-arg super() needs a TaskTestCase instance and fails here.
        DeviceTestCase.setUp(self)
        self.token = self.enroll().json()["device_token"]

    @contextmanager
    def captureOnCommitCallbacks(self, *, using: str = "default", execute: bool = False):  # noqa: N802
        # TransactionTestCase commits for real, so on_commit callbacks already ran; the borrowed helpers only need the block.
        yield []

    enroll = DeviceTestCase.enroll
    make = TaskTestCase.make
    create = TaskTestCase.create
    as_owner = DeviceTestCase.as_owner
    as_device = DeviceTestCase.as_device
    owner_act = TaskTestCase.owner_act
    member_act = TaskTestCase.member_act

    def test_undo_and_approve_race(self) -> None:
        task = self.make()
        self.member_act(task["id"], "done")
        owner_token = Token.objects.get(user=self.owner).key
        results: dict[str, Any] = {}
        barrier = threading.Barrier(2)

        def run(name: str, auth: str) -> None:
            try:
                c = APIClient()
                c.credentials(HTTP_AUTHORIZATION=auth)
                barrier.wait(timeout=10)
                r = c.post(action_url(task["id"]), {"action": "undo" if name == "member" else "approve"}, format="json")
                results[name] = (r.status_code, r.json().get("code"))
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=("member", f"Device {self.token}")),
                   threading.Thread(target=run, args=("owner", f"Token {owner_token}"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        codes = sorted(v[0] for v in results.values())
        final = Task.objects.get(pk=task["id"]).status
        if results["member"][0] == 200:  # undo first: back to a working state. The owner may approve from a
            # working state too (work_tasks "approve" takes WORKING or REVIEW), so the approve after it may also land.
            if results["owner"][0] == 200:
                self.assertEqual(final, "approved", results)
            else:
                self.assertEqual(results["owner"][0], 400, results)
                self.assertIn(final, ("progress", "sent", "seen", "accepted"), results)
        else:  # approve first: the undo found the state changed
            self.assertEqual(results["member"], (409, "undo_conflict"), results)
            self.assertEqual((results["owner"][0], final), (200, "approved"), results)
        self.assertEqual(len(codes), 2, results)


class UndoPlanGateTests(PlanTestCase):
    """Without team_chat the action route answers as today: 403 (owner and device), the device list []."""

    def setUp(self) -> None:
        super().setUp()
        self.token = self.enroll().json()["device_token"]
        self.as_owner()
        self.task_id = self.client.post(f"{MEMBERS_URL}{self.member.id}/tasks/", {"title": "x"}, format="json").json()["id"]
        self.as_device(self.token)
        self.client.post(action_url(self.task_id), {"action": "done"}, format="json")
        self.use_plan("startups")

    def test_undo_is_locked_with_the_module(self) -> None:
        self.as_owner()
        self.assertEqual(self.client.post(action_url(self.task_id), {"action": "undo"}, format="json").status_code, 403)
        self.as_device(self.token)
        self.assertEqual(self.client.post(action_url(self.task_id), {"action": "undo"}, format="json").status_code, 403)
        self.assertEqual(self.client.get(TASKS_URL).json(), [])
        self.assertEqual(Task.objects.get().status, "review")


class SettledByTeammateTests(UndoCase):
    """
    DECISIONS L14: a 1.3-1.5 agent may still take a review task back (untick its own step, or start) inside 5 min
    after a teammate's action settled it, as before 1.6. The member has no done / finished row of their own then
    (their own step tick logs "step_done"), so before the fix this was refused as locked.
    """

    def settled_by_karan(self) -> tuple[dict[str, Any], int, TaskActivity]:
        body = self.team(member_ids=[self.member.id, self.karan.id], in_order=False, steps=[
            {"title": "Write the copy", "owner_id": self.member.id},
            {"title": "Build the hero", "owner_id": self.karan.id},
        ])
        mine, karans = body["steps"][0]["id"], body["steps"][1]["id"]
        self.assertEqual(self.device_act(self.token, body["id"], "tick", step_id=mine).json()["status"], "progress")
        settled = self.device_act(self.karan_token, body["id"], "tick", step_id=karans).json()
        self.assertEqual(settled["status"], "review")
        return body, mine, self.row(settled)

    def test_untick_own_step_inside_the_window_after_a_teammate_settled(self) -> None:
        body, mine, settling = self.settled_by_karan()
        self.assertEqual((settling.action, settling.member_id), ("done", self.karan.id))
        with clock(settling.at + timedelta(minutes=4)):
            r = self.device_act(self.token, body["id"], "untick", step_id=mine)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["status"], "progress")
        self.assertFalse(TaskStep.objects.get(pk=mine).done)
        settling.refresh_from_db()
        self.assertIsNotNone(settling.undone_at)  # the owner feed drops the done that no longer stands
        ids = [i["id"] for i in feed(self.owner, settling.at - timedelta(seconds=1))["items"]]
        self.assertNotIn(f"task-{settling.pk}", ids)

    def test_start_inside_the_window_after_a_teammate_settled(self) -> None:
        body, _mine, settling = self.settled_by_karan()
        with clock(settling.at + timedelta(minutes=2)):
            r = self.device_act(self.token, body["id"], "start")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["status"], "progress")

    def test_after_the_window_it_is_locked(self) -> None:
        body, mine, settling = self.settled_by_karan()
        with clock(settling.at + timedelta(minutes=5, seconds=1)):
            r = self.device_act(self.token, body["id"], "untick", step_id=mine)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"action": ["This task is locked. Ask Neha to reopen it."]})
        self.assertEqual(Task.objects.get(pk=body["id"]).status, "review")

    def test_a_settle_the_teammate_already_undid_does_not_open_it(self) -> None:
        body, mine, settling = self.settled_by_karan()
        self.assertEqual(self.undo_member(body["id"], token=self.karan_token).status_code, 200)
        # Karan's undo took it back to progress. A review that no live settle stands behind (forced here) stays locked.
        Task.objects.filter(pk=body["id"]).update(status="review")
        with clock(settling.at + timedelta(minutes=1)):
            r = self.device_act(self.token, body["id"], "untick", step_id=mine)
        self.assertEqual(r.status_code, 400)


class AnyModeTakeUndoTests(UndoCase):
    """DECISIONS L15: undo of an any-mode take restores Task.member, step owners and people positions."""

    def test_undo_restores_member_step_owners_and_positions(self) -> None:
        body = self.team(mode="any", in_order=False, steps=[
            {"title": "Write the copy", "owner_id": self.member.id},
            {"title": "Build the hero", "owner_id": self.karan.id},
            {"title": "Check on phones", "owner_id": self.emily.id},
        ])
        tid = body["id"]
        task0 = Task.objects.get(pk=tid)
        self.assertEqual(task0.member_id, self.member.id)
        message_member0 = Message.objects.get(pk=task0.message_id).member_id if task0.message_id else None
        positions0 = dict(TaskPerson.objects.filter(task_id=tid).values_list("member_id", "position"))
        owners0 = dict(TaskStep.objects.filter(task_id=tid).values_list("pk", "owner_id"))
        # Emily's step is the only one with steps of hers; untie the others so her single tick settles the task.
        TaskStep.objects.filter(task_id=tid).exclude(owner_id=self.emily.id).update(done=True, done_at=timezone.now())
        ticked = self.device_act(self.emily_token, tid, "tick", step_id=body["steps"][2]["id"]).json()
        self.assertEqual(ticked["status"], "review")
        took = Task.objects.get(pk=tid)
        self.assertEqual(took.member_id, self.emily.id)
        self.assertEqual(set(TaskStep.objects.filter(task_id=tid).values_list("owner_id", flat=True)) - {None},
                         {self.emily.id})
        row = self.row(ticked)
        self.assertEqual(row.before["task"]["member_id"], self.member.id)
        self.assertIn("owner_id", next(iter(row.before["steps"].values())))

        r = self.undo_member(tid, token=self.emily_token)
        self.assertEqual(r.status_code, 200, r.content)
        task = Task.objects.get(pk=tid)
        self.assertEqual(task.status, "sent")
        self.assertEqual(task.member_id, self.member.id)
        self.assertEqual(dict(TaskPerson.objects.filter(task_id=tid).values_list("member_id", "position")), positions0)
        self.assertEqual(dict(TaskStep.objects.filter(task_id=tid).values_list("pk", "owner_id")), owners0)
        if message_member0 is not None:
            self.assertEqual(Message.objects.get(pk=task.message_id).member_id, message_member0)
        self.assertEqual([p["member_id"] for p in r.json()["people"]], [self.member.id, self.karan.id, self.emily.id])

    def test_take_keys_only_when_take_ran(self) -> None:
        # All-mode settle: no take, so no member_id / owner_id / position keys (the v1.6 snapshot stays as it was).
        body = self.team(member_ids=[self.member.id], steps=[{"title": "one", "owner_id": None}], in_order=False)
        row = self.row(self.device_act(self.token, body["id"], "tick", step_id=body["steps"][0]["id"]).json())
        self.assertNotIn("member_id", row.before["task"])
        self.assertTrue(all("owner_id" not in s for s in row.before["steps"].values()))
        self.assertTrue(all("position" not in p for p in row.before["people"].values()))
        # Any-mode task where the member had already taken it (start): the settling tick takes nothing.
        body = self.team(mode="any", in_order=False, steps=[{"title": "x", "owner_id": None}])
        self.device_act(self.karan_token, body["id"], "start")
        row = self.row(self.device_act(self.karan_token, body["id"], "tick", step_id=body["steps"][0]["id"]).json())
        self.assertNotIn("member_id", row.before["task"])
        self.assertTrue(all("owner_id" not in s for s in row.before["steps"].values()))

    def test_a_reassign_after_the_take_is_a_conflict(self) -> None:
        body = self.team(mode="any", in_order=False, steps=[{"title": "x", "owner_id": None}])
        self.device_act(self.emily_token, body["id"], "tick", step_id=body["steps"][0]["id"])
        Task.objects.filter(pk=body["id"]).update(member=self.karan)  # someone moved the task on since
        self.assert_refused(self.undo_member(body["id"], token=self.emily_token), "undo_conflict")


class ActivityPrefetchTests(UndoCase):
    """Wave-3 review (int16 finding 12): lists and device polls never load the undo snapshots of every activity row."""

    def done_tasks(self, n: int) -> list[int]:
        ids = []
        for _ in range(n):
            task = self.make()
            self.member_act(task["id"], "done")
            ids.append(task["id"])
        return ids

    def test_prefetched_activity_defers_before_and_after(self) -> None:
        from .work_tasks import tasks_for_device, tasks_for_owner

        self.done_tasks(2)
        device = Device.objects.get(member=self.member)
        for tasks in (list(tasks_for_owner(self.owner, status="all")), list(tasks_for_device(device))):
            rows = [a for t in tasks for a in t.activity.all()]
            self.assertTrue(any(a.undo_until for a in rows))
            for a in rows:
                self.assertTrue({"before", "after"} <= a.get_deferred_fields(), a.get_deferred_fields())

    def test_lists_keep_my_undo_and_cost_no_query_per_undoable_row(self) -> None:
        from django.test.utils import CaptureQueriesContext

        def count(path: str, device: bool) -> tuple[int, list[dict[str, Any]]]:
            if device:
                self.as_device(self.token)
            else:
                self.as_owner()
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(path)
            self.assertEqual(response.status_code, 200, response.content)
            return len(queries), response.json()

        self.done_tasks(1)
        owner_one, _ = count(TASKS_URL + "?status=all", device=False)
        device_one, _ = count(TASKS_URL, device=True)
        self.done_tasks(3)
        owner_four, owner_body = count(TASKS_URL + "?status=all", device=False)
        device_four, device_body = count(TASKS_URL, device=True)
        self.assertEqual(owner_one, owner_four)
        self.assertEqual(device_one, device_four)
        self.assertEqual([t["my_undo"]["action"] for t in device_body], ["done"] * 4)
        for t in owner_body:
            self.assertTrue(all("before" not in a and "after" not in a for a in t["activity"]))
            self.assertTrue(any(a["undo_until"] for a in t["activity"]))
