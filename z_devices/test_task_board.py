"""
TASK-05 (be-tasks D6): the Day board (contract tasks 6.3, TD6, DECISIONS L37). `GET /api/tasks/?view=day` gives the
whole board with each task's `board` {lane, rank, placed}; `PUT /api/tasks/<id>/place/` places a tile for today only.
Moving Today <-> Next never changes the due date (L37); dragging to Done is the action with its undo, out of Done the
undo (a member 409 after 5 minutes, the owner reopens).
"""
from __future__ import annotations

import random
import threading
from datetime import date, timedelta
from typing import Any
from unittest import skipUnless

from django.db import connection
from django.utils import timezone

from z_apps._testing import make_company
from z_auth._testing import CommitTestCase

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
        self.assertEqual(set(page), {"results", "next_cursor", "server_time", "truncated"})
        self.assertIs(page["truncated"], False)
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


class BoardReviewFixTests(BoardCase):
    """be-tasks D5-D7 review (wave 4): findings 2, 3, 5, 6, 9, 12."""

    def test_member_drag_out_of_a_tile_someone_else_closed_is_undo_locked_finding_2(self) -> None:
        task = self.assigned()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.boss, task.pk, "cancel")
        self.as_member()
        body = self.put(task, "today", code=409)  # Asha has nothing of her own to undo
        self.assertEqual(body["code"], "undo_locked")
        self.assertIn("reopen", body["detail"])
        self.assertEqual(body["task"]["status"], "cancelled")
        self.assertEqual(Task.objects.get(pk=task.pk).status, Task.Status.CANCELLED)

    def test_member_drag_out_after_her_undo_was_used_is_undo_locked_finding_2(self) -> None:
        task = self.assigned()
        self.as_member()
        self.put(task, "done")
        self.put(task, "today")  # her undo, used
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.boss, task.pk, "cancel")
        self.assertEqual(self.put(task, "next", code=409)["code"], "undo_locked")
        self.assertFalse(TaskPlacement.objects.filter(task=task, lane="next").exists())

    def test_owner_board_has_no_personal_tasks_and_placing_one_is_403_finding_3(self) -> None:
        own = self.personal(self.asha, title="readable to-do")
        Task.objects.filter(pk=own.pk).update(visibility=Task.Visibility.OWNER_CAN_READ)
        work = self.assigned(title="assigned")
        self.assertEqual(set(self.lanes(self.boss)), {work.pk})
        self.assertEqual(day_board(self.boss, scope="personal")["results"], [])
        self.assertIn(own.pk, self.lanes(self.asha))  # still on Asha's own board
        self.as_owner()
        for lane in ("today", "next", "done"):
            self.assertEqual(self.call("put", url(own.pk, "place/"), {"lane": lane}).status_code, 403)
        self.assertFalse(TaskPlacement.objects.filter(task=own).exists())
        self.assertEqual(Task.objects.get(pk=own.pk).status, Task.Status.TODO)

    def test_owner_drags_a_cancelled_tile_back_after_the_window_restores_it_finding_12(self) -> None:
        task = self.assigned()
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.boss, task.pk, "cancel")
        self.expire_undo(task)
        self.as_owner()
        back = self.put(task, "today")
        self.assertNotEqual(back["task"]["status"], "cancelled")
        self.assertEqual(back["board"], {"lane": "today", "rank": back["board"]["rank"], "placed": True})
        self.assertTrue(TaskActivity.objects.filter(task=task, action="restored").exists())

    def test_tied_neighbours_are_spread_before_placing_between_them_finding_9(self) -> None:
        a, b, c = (self.assigned(title=t) for t in "abc")
        place(self.boss, a.pk, "next")
        place(self.boss, b.pk, "next", a.pk)
        TaskPlacement.objects.filter(task__in=[a, b]).update(rank="i")  # the tie an old race left
        place(self.boss, c.pk, "next", a.pk)  # between a and b
        ranks = dict(TaskPlacement.objects.values_list("task_id", "rank"))
        self.assertLess(ranks[a.pk], ranks[c.pk])
        self.assertLess(ranks[c.pk], ranks[b.pk])
        self.assertEqual(self.order(self.boss), [a.pk, c.pk, b.pk])
        d = self.assigned(title="d")
        place(self.boss, d.pk, "next", c.pk)  # and later drops still land where they were dropped
        self.assertEqual(self.order(self.boss), [a.pk, c.pk, d.pk, b.pk])

    def test_an_insert_race_updates_the_other_row_never_500_finding_5(self) -> None:
        from unittest import mock

        from django.db import IntegrityError

        task = self.assigned()
        place(self.boss, task.pk, "today")  # the row the other request made
        with mock.patch.object(TaskPlacement.objects, "update_or_create", side_effect=IntegrityError("dup")):
            answer = place(self.boss, task.pk, "next")
        self.assertEqual(answer["board"]["lane"], "next")
        self.assertEqual(list(TaskPlacement.objects.values_list("lane", flat=True)), ["next"])

    def test_the_cap_keeps_the_done_lane_and_logs_finding_6(self) -> None:
        from unittest import mock

        done = self.personal(self.asha, title="done today")
        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.asha, done.pk, "done")
        opened = [self.personal(self.asha, title=f"open {i}") for i in range(3)]
        with mock.patch.object(task_service, "DAY_BOARD_MAX", 2), \
                self.assertLogs("z_devices.task_service", "WARNING"):
            board = day_board(self.asha)
        ids = [t.pk for t in board["results"]]
        self.assertEqual(ids, [opened[2].pk, opened[1].pk, done.pk])  # the newest open ones, and Done still shows
        self.assertTrue(board["truncated"])
        self.assertFalse(day_board(self.asha)["truncated"])

    def test_the_done_cap_also_says_truncated_c34_finding_4(self) -> None:
        """tasks C34 caps 500 open + 100 done today: a Done lane cut by its own cap says `truncated` too."""
        from unittest import mock

        done = [self.personal(self.asha, title=f"done {i}") for i in range(3)]
        with self.captureOnCommitCallbacks(execute=True):
            for task in done:
                task_service.act(self.asha, task.pk, "done")
        opened = self.personal(self.asha, title="open")
        with mock.patch.object(task_service, "DAY_BOARD_DONE_MAX", 2), \
                self.assertLogs("z_devices.task_service", "WARNING") as logs:
            board = day_board(self.asha)
        self.assertTrue(board["truncated"])
        self.assertIn("done today", logs.output[0])
        ids = [t.pk for t in board["results"]]
        self.assertEqual(len(ids), 3)
        self.assertEqual(ids[0], opened.pk)  # the open tile is never pushed out by Done
        self.assertTrue(set(ids[1:]) < {t.pk for t in done})
        with mock.patch.object(task_service, "DAY_BOARD_DONE_MAX", 3):
            self.assertFalse(day_board(self.asha)["truncated"])  # exactly at the cap: nothing left out
        self.as_member(self.phone)
        with mock.patch.object(task_service, "DAY_BOARD_DONE_MAX", 2), self.assertLogs("z_devices.task_service"):
            self.assertIs(self.ok(self.call("get", API, view="day"))["truncated"], True)

    def test_the_api_carries_truncated_c34(self) -> None:
        """tasks C34 (DECISIONS L71): `GET /api/tasks/?view=day` adds `truncated: bool`; the list view doesn't."""
        from unittest import mock

        opened = [self.personal(self.asha, title=f"open {i}") for i in range(3)]
        self.as_member(self.phone)
        with mock.patch.object(task_service, "DAY_BOARD_MAX", 2), self.assertLogs("z_devices.task_service", "WARNING"):
            page = self.ok(self.call("get", API, view="day"))
        self.assertIs(page["truncated"], True)
        self.assertEqual([t["id"] for t in page["results"]], [opened[2].pk, opened[1].pk])
        page = self.ok(self.call("get", API, view="day"))
        self.assertIs(page["truncated"], False)
        self.assertEqual(len(page["results"]), 3)
        self.assertNotIn("truncated", self.ok(self.call("get", API)))


@skipUnless(connection.vendor == "postgresql", "PostgreSQL only: the advisory lock and READ COMMITTED races")
class PlaceRaceTests(CommitTestCase):
    """Findings 5 and 9 on the real database: two drops at once for one viewer never share a rank, and two writes of
    the same placement never answer 500 (`_lock_board`)."""

    def setUp(self) -> None:
        self.company = make_company("boardrace")
        self.boss = task_service.Actor.for_owner(self.company.owner)
        self.tasks = [task_service.create(self.boss, title=f"Race {i}",
                                          who={"member_ids": [self.company.member.pk]})[0] for i in range(2)]

    def race(self, calls: list[tuple[int, str]]) -> list[Any]:
        barrier = threading.Barrier(len(calls))
        out: list[Any] = [None] * len(calls)

        def run(i: int, task_id: int, lane: str) -> None:
            try:
                barrier.wait(timeout=10)
                out[i] = place(self.boss, task_id, lane)
            except Exception as exc:  # noqa: BLE001 -- the test reads it
                out[i] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(i, *call)) for i, call in enumerate(calls)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        return out

    def test_two_drops_into_an_empty_lane_get_different_ranks(self) -> None:
        out = self.race([(self.tasks[0].pk, "next"), (self.tasks[1].pk, "next")])
        self.assertFalse([o for o in out if isinstance(o, Exception)], out)
        ranks = list(TaskPlacement.objects.values_list("rank", flat=True))
        self.assertEqual(len(ranks), 2)
        self.assertEqual(len(set(ranks)), 2, ranks)

    def test_the_same_placement_twice_at_once_is_one_row(self) -> None:
        out = self.race([(self.tasks[0].pk, "today"), (self.tasks[0].pk, "next")])
        self.assertFalse([o for o in out if isinstance(o, Exception)], out)
        self.assertEqual(TaskPlacement.objects.filter(task=self.tasks[0]).count(), 1)


class PlacePcClockC38Tests(BoardCase):
    """C38 (contract tasks.md change row; Wave 9 finding): `PUT /place/` takes the PC's optional `client_updated_at`
    like the other PC writes (C37). Dragging to Done or out of it dates the write with the PC's clock; it is never
    refused by it, the stored clock never moves back, a member session's value is ignored, a bad one is 400."""

    from .test_tasks_api import DeviceLastWriteWinsC37Tests as _C37

    T0 = _C37.T0
    stamp = _C37.stamp
    made_on_pc = _C37.made_on_pc

    def place_at(self, task_id: int, lane: str, minutes: int | None, code: int = 200) -> Any:
        body: dict[str, Any] = {"lane": lane}
        if minutes is not None:
            body["client_updated_at"] = self.stamp(minutes)
        return self.ok(self.call("put", url(task_id, "place/"), body), code)

    def stored(self, task_id: int) -> Task:
        return Task.objects.get(pk=task_id)

    def test_drag_to_done_and_back_take_the_pc_clock(self) -> None:
        made = self.made_on_pc(0)
        body = self.place_at(made["id"], "done", 3)
        self.assertEqual(body["task"]["status"], "done")
        self.assertEqual(self.stored(made["id"]).client_updated_at, self.T0 + timedelta(minutes=3))
        back = self.place_at(made["id"], "today", 4)
        self.assertEqual(back["board"]["lane"], "today")
        task = self.stored(made["id"])
        self.assertNotEqual(task.status, Task.Status.DONE)
        self.assertEqual(task.client_updated_at, self.T0 + timedelta(minutes=4))
        # An edit stamped after the drag applies (the finding: a slow PC clock lost its next edit).
        later = (self.T0 + timedelta(minutes=4, seconds=10)).isoformat()
        edited = self.ok(self.call("patch", url(made["id"]), {"title": "Call the bank now",
                                                              "client_updated_at": later}))
        self.assertEqual(edited["title"], "Call the bank now")

    def test_an_older_clock_still_places_and_never_moves_back(self) -> None:
        made = self.made_on_pc(10)
        self.assertEqual(self.place_at(made["id"], "done", 5)["task"]["status"], "done")
        self.assertEqual(self.stored(made["id"]).client_updated_at, self.T0 + timedelta(minutes=10))

    def test_a_lane_move_without_done_writes_no_clock(self) -> None:
        made = self.made_on_pc(0)
        self.place_at(made["id"], "next", 30)
        self.assertEqual(self.stored(made["id"]).client_updated_at, self.T0)

    def test_without_a_clock_is_server_time_and_a_member_session_is_ignored(self) -> None:
        made = self.made_on_pc(0)
        before = timezone.now()
        self.place_at(made["id"], "done", None)
        self.assertGreaterEqual(self.stored(made["id"]).client_updated_at, before)
        other = self.made_on_pc(0, client_id="pc-todo-0002")
        self.as_member()
        before = timezone.now()
        self.place_at(other["id"], "done", 5)
        self.assertGreaterEqual(self.stored(other["id"]).client_updated_at, before)

    def test_a_bad_clock_is_400_and_places_nothing(self) -> None:
        made = self.made_on_pc(0)
        response = self.call("put", url(made["id"], "place/"), {"lane": "done", "client_updated_at": "yesterday"})
        self.assertEqual(response.status_code, 400)
        self.assertIn("client_updated_at", response.json())
        self.assertNotEqual(self.stored(made["id"]).status, Task.Status.DONE)
