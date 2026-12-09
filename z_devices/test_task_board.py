"""
TASK-05 (be-tasks D6): the Day board (contract tasks 6.3, TD6, DECISIONS L37). `GET /api/tasks/?view=day` gives the
whole board with each task's `board` {lane, rank, placed}; `PUT /api/tasks/<id>/place/` places a tile for today only.
Moving Today <-> Next never changes the due date (L37); dragging to Done is the action with its undo, out of Done the
undo (a member 409 after 5 minutes, the owner reopens).
"""
from __future__ import annotations

import random
from datetime import date, timedelta

from django.utils import timezone

from . import task_service
from .models import Task, TaskActivity, TaskPerson, TaskPlacement
from .task_service import board_day, day_board, place, rank_between, spread_ranks
from .test_tasks_api import API, ApiCase, url
from .work_tasks import TaskRefused


class BoardCase(ApiCase):
    def setUp(self) -> None:
        super().setUp()
        self.today = board_day(self.owner)

    def lanes(self, actor: task_service.Actor) -> dict[int, str]:
        board = day_board(actor)
        return {t.pk: board["boards"][t.pk]["lane"] for t in board["results"]}

    def order(self, actor: task_service.Actor) -> list[int]:
        return [t.pk for t in day_board(actor)["results"]]

    def put(self, task: Task, lane: str, after_id: int | None = None, code: int = 200) -> dict:
        body = {"lane": lane} if after_id is None else {"lane": lane, "after_id": after_id}
        return self.ok(self.call("put", url(task.pk, "place/"), body), code)

    def expire_undo(self, task: Task) -> None:
        TaskActivity.objects.filter(task=task).update(undo_until=timezone.now() - timedelta(seconds=1))


class ComputedLaneTests(BoardCase):
    def test_owner_lanes(self) -> None:
        due_today = self.assigned(title="a", due={"date": self.today})
        overdue = self.assigned(title="b", due={"date": self.today - timedelta(days=2)})
        later = self.assigned(title="c", due={"date": self.today + timedelta(days=3)})
        no_due = self.assigned(title="d")
        review = self.assigned(title="e")
        Task.objects.filter(pk=review.pk).update(status=Task.Status.REVIEW)
        self.assertEqual(self.lanes(self.boss), {due_today.pk: "today", overdue.pk: "today", later.pk: "next",
                                                 no_due.pk: "next", review.pk: "today"})

    def test_member_lanes(self) -> None:
        new = self.assigned(title="new today, not seen")
        seen = self.assigned(title="seen, no due")
        TaskPerson.objects.filter(task=seen).update(seen_at=timezone.now())
        started = self.assigned(title="started")
        TaskPerson.objects.filter(task=started).update(seen_at=timezone.now(), started_at=timezone.now())
        later = self.assigned(title="later", due={"date": self.today + timedelta(days=1)})
        TaskPerson.objects.filter(task=later).update(seen_at=timezone.now())
        self.assertEqual(self.lanes(self.asha), {new.pk: "today", seen.pk: "next", started.pk: "today",
                                                 later.pk: "next"})

    def test_done_today_shows_in_done_and_older_done_is_gone(self) -> None:
        done = self.personal(self.asha)
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.asha, done.pk, "done")
        old = self.personal(self.asha, title="old")
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.asha, old.pk, "done")
        long_ago = timezone.now() - timedelta(days=3)
        Task.objects.filter(pk=old.pk).update(status_changed_at=long_ago)
        TaskPerson.objects.filter(task=old).update(done_at=long_ago)
        lanes = self.lanes(self.asha)
        self.assertEqual(lanes.get(done.pk), "done")
        self.assertNotIn(old.pk, lanes)

    def test_the_api_view_day_answers_the_board(self) -> None:
        task = self.assigned(due={"date": self.today})
        self.as_owner()
        page = self.ok(self.call("get", API, view="day"))
        self.assertEqual(set(page), {"results", "next_cursor", "server_time"})
        self.assertEqual(page["results"][0]["board"], {"lane": "today", "rank": None, "placed": False})
        self.assertEqual(page["results"][0]["id"], task.pk)
        self.assertNotIn("board", self.ok(self.call("get", url(task.pk))))  # only the day view carries it


class PlaceTests(BoardCase):
    def test_today_next_never_changes_the_due_date_l37(self) -> None:
        due = self.today + timedelta(days=4)
        task = self.assigned(due={"date": due})
        rev = Task.objects.get(pk=task.pk).rev
        self.as_owner()
        body = self.put(task, "today")
        self.assertEqual((body["task_id"], body["board"]["lane"], body["board"]["placed"]), (task.pk, "today", True))
        self.assertIsNotNone(body["updated_at"])
        self.assertNotIn("task", body)
        task.refresh_from_db()
        self.assertEqual((task.due_date, task.rev), (due, rev))  # neither the due date nor the Task JSON moved
        self.assertEqual(self.lanes(self.boss)[task.pk], "today")
        self.put(task, "next")
        task.refresh_from_db()
        self.assertEqual(task.due_date, due)
        self.assertEqual(self.lanes(self.boss)[task.pk], "next")

    def test_placements_are_per_viewer(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]})
        TaskPerson.objects.filter(task=task).update(seen_at=timezone.now())
        self.as_member()
        self.put(task, "today")
        self.assertEqual(self.lanes(self.asha)[task.pk], "today")
        self.assertEqual(self.lanes(self.karan_a)[task.pk], "next")
        self.assertEqual(self.lanes(self.boss)[task.pk], "next")
        self.assertEqual(TaskPlacement.objects.get().viewer_member_id, self.member.pk)

    def test_yesterdays_placement_is_ignored(self) -> None:
        task = self.assigned()
        place(self.boss, task.pk, "today")
        self.assertEqual(self.lanes(self.boss)[task.pk], "today")
        TaskPlacement.objects.update(day=self.today - timedelta(days=1))
        self.assertEqual(day_board(self.boss)["boards"][task.pk], {"lane": "next", "rank": None, "placed": False})
        place(self.boss, task.pk, "today")  # today's placement replaces it
        self.assertEqual(TaskPlacement.objects.get().day, self.today)

    def test_rank_order_and_after_id(self) -> None:
        a, b, c = (self.assigned(title=t) for t in "abc")
        loose = self.assigned(title="loose")
        place(self.boss, a.pk, "next")
        place(self.boss, c.pk, "next", a.pk)
        place(self.boss, b.pk, "next", a.pk)  # between a and c
        self.assertEqual(self.order(self.boss), [loose.pk, a.pk, b.pk, c.pk])  # unplaced first, then by rank
        place(self.boss, c.pk, "next")  # no after_id: first among the placed
        self.assertEqual(self.order(self.boss), [loose.pk, c.pk, a.pk, b.pk])
        with self.assertRaises(TaskRefused):
            place(self.boss, a.pk, "next", a.pk)
        with self.assertRaises(TaskRefused):
            place(self.boss, a.pk, "later")
        self.as_owner()
        self.assertIn("lane", self.put(a, "later", code=400))

    def test_long_keys_are_spread_again(self) -> None:
        a, b = self.assigned(title="a"), self.assigned(title="b")
        place(self.boss, a.pk, "next")
        TaskPlacement.objects.filter(task=a).update(rank="0" * 29 + "1")
        place(self.boss, b.pk, "next")  # before a: the key would grow past 30 characters
        ranks = dict(TaskPlacement.objects.values_list("task_id", "rank"))
        self.assertLess(ranks[b.pk], ranks[a.pk])
        self.assertTrue(all(len(r) <= 30 for r in ranks.values()), ranks)

    def test_a_task_off_the_board_is_not_found(self) -> None:
        task = self.assigned(who={"member_ids": [self.karan.pk]})
        self.as_member()
        self.assertEqual(self.call("put", url(task.pk, "place/"), {"lane": "today"}).status_code, 404)


class DragDoneTests(BoardCase):
    def test_member_drags_to_done_and_back_with_undo(self) -> None:
        task = self.assigned()
        self.as_member()
        body = self.put(task, "done")
        self.assertEqual(body["board"], {"lane": "done", "rank": None, "placed": False})
        self.assertIsNone(body["updated_at"])
        self.assertIsNotNone(body["task"]["my_undo"])
        self.assertIn(body["task"]["status"], ("review", "done"))
        back = self.put(task, "today")
        self.assertEqual(back["board"]["lane"], "today")
        self.assertEqual(back["task"]["status"], "sent")
        self.assertIsNone(TaskPerson.objects.get(task=task).done_at)

    def test_member_drag_back_after_the_window_is_409(self) -> None:
        task = self.personal(self.asha)
        self.as_member()
        self.put(task, "done")
        self.expire_undo(task)
        body = self.put(task, "next", code=409)
        self.assertEqual(body["code"], "undo_locked")
        self.assertEqual(Task.objects.get(pk=task.pk).status, Task.Status.DONE)

    def test_owner_drags_to_done_approves_and_reopens_after_the_window(self) -> None:
        task = self.assigned()
        self.as_owner()
        body = self.put(task, "done")
        self.assertEqual(body["task"]["status"], "approved")
        self.expire_undo(task)
        back = self.put(task, "today")
        self.assertNotIn(back["task"]["status"], ("approved", "done", "cancelled"))
        self.assertEqual(back["board"]["lane"], "today")

    def test_a_done_tile_dropped_on_done_again_changes_nothing(self) -> None:
        task = self.personal(self.asha)
        place(self.asha, task.pk, "done")
        rev = Task.objects.get(pk=task.pk).rev
        answer = place(self.asha, task.pk, "done")
        self.assertEqual((answer["board"]["lane"], Task.objects.get(pk=task.pk).rev), ("done", rev))


class RankKeyTests(ApiCase):
    def test_rank_between_is_strictly_between_and_never_ends_in_zero(self) -> None:
        rng = random.Random(7)
        keys = [rank_between(None, None)]
        for _ in range(400):
            keys.sort()
            i = rng.randrange(len(keys) + 1)
            low = keys[i - 1] if i > 0 else None
            high = keys[i] if i < len(keys) else None
            key = rank_between(low, high)
            self.assertTrue(set(key) <= set(task_service.RANK_DIGITS), key)
            self.assertFalse(key.endswith("0"), key)
            self.assertTrue((low is None or low < key) and (high is None or key < high), (low, key, high))
            keys.append(key)
        self.assertEqual(len(set(keys)), len(keys))
        self.assertLess(rank_between(None, "01"), "01")
        self.assertGreater(rank_between("zz", None), "zz")

    def test_spread_ranks_are_ordered_and_short(self) -> None:
        for n in (1, 2, 17, 500):
            keys = spread_ranks(n)
            self.assertEqual(keys, sorted(set(keys)))
            self.assertTrue(all(k and not k.endswith("0") for k in keys))
            self.assertLessEqual(max(map(len, keys)), 3)

    def test_board_day_is_the_work_zone_date(self) -> None:
        self.assertIsInstance(board_day(self.owner), date)
