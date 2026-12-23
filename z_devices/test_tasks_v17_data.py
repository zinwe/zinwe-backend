"""
TASK-06, be-tasks D4 (contract tasks 6.4, 9.1 C and items 1-3, 9.2, 9.3, 11 "TASK-06"; DECISIONS D3, L46):

- migration C (`0035_tasks_v17_data`) run forward and back on a fresh SQLite database with sample to-dos;
- `move_todos()` (shared by migration C and the post-switch `manage.py move_todos`): fields, idempotency, the deploy
  window (rows created / edited / deleted by the old process), the X-16 merge, line re-linking, due pairs;
- the legacy `todos/` endpoints driven exactly as Windows agents 1.3-1.5 drive them (`BackendClient.GetTodosAsync` /
  `SendTodoAsync`, `Contracts.cs` `DeviceTodo`), against personal tasks made by every path;
- privacy (D3): new personal tasks are private everywhere for the owner; moved to-dos stay readable.
"""
from __future__ import annotations

import importlib
import io
import os
import re
from unittest import mock
from datetime import date, datetime, time, timedelta
from typing import Any

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from z_auth._testing import CommitTestCase
from z_auth.models import User

from . import task_due
from .models import Member, MemberTodo, Message, Task, TaskActivity, TaskPerson, TaskStep
from .test_member_todos import CLIENT_ID, TODO_KEYS, TODOS_URL, stamp, todo_url
from .test_tasks_api import API, ApiCase, url
from .tests import MEMBERS_URL
from .migrations._todo_move_0035 import UnmoveRefused as FrozenUnmoveRefused
from .todo_move import Models, UnmoveRefused, move_todos, unmove, used_since_move

# The Windows app's own rule for a to-do id (window-app `TodoSync`, and the backend's TODO_CLIENT_ID).
AGENT_CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
DEVICE_TASKS = "/api/devices/tasks/"
FEED = "/api/devices/notifications/"


def personal() -> Any:
    return Task.objects.filter(kind=Task.Kind.PERSONAL)


def row(member: Member, client_id: str, title: str = "Order toner", at: datetime | None = None,
        **kw: Any) -> MemberTodo:
    """A to-do as the v1.6 process wrote it (`member_todos.py` before v1.7)."""
    return MemberTodo.objects.create(owner=member.owner, member=member, client_id=client_id, title=title,
                                     updated_at=at or stamp(-30), **kw)


# --- Migration C on a fresh database ------------------------------------------------------------------------------


class MigrationCTests(CommitTestCase):
    """`migrate` forward from 0034 with sample to-dos (live, done, deleted, steps, a date, a thread line), then back."""

    START = [("z_devices", "0034_tasks_v17")]
    C = [("z_devices", "0035_tasks_v17_data")]

    def migrate(self, targets: list[tuple[str, str]]) -> None:
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(targets)

    def model(self, name: str, targets: list[tuple[str, str]] | None = None) -> Any:
        """The z_devices model as the schema is at `targets` (default C; 0034 has the same schema). Later migrations
        add columns to Task / Message (v2.0 0037: `via`, `client_ref`, `source_app`), so those rows are written and
        read here with the historical models, never today's (which would name columns 0034 doesn't have)."""
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        return executor.loader.project_state(targets or self.C).apps.get_model("z_devices", name)

    def personal(self) -> Any:
        return self.model("Task").objects.filter(kind="personal")

    def tearDown(self) -> None:
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())  # leave the database fully migrated
        super().tearDown()

    def test_forward_moves_every_todo_and_back_removes_them(self) -> None:
        self.migrate(self.START)
        # 0035 changes no schema: rows of tables no later migration changes are written with today's models; Task
        # and Message (v2.0 columns) go through the historical models (`model`).
        owner = User.objects.create_user("owner@acme.in", "pw-12345678")
        asha = Member.objects.create(owner=owner, name="Asha Rao", email="asha@acme.in")
        ben = Member.objects.create(owner=owner, name="Ben", email="ben@acme.in")
        made = timezone.now() - timedelta(days=3)
        live = row(asha, "aaaaaaaa11111111", "Call Karan", made + timedelta(hours=1), due_date=date(2026, 12, 9),
                   steps=[{"title": "Find the number", "done": True}, {"title": "Call", "done": False}])
        done_at = made + timedelta(hours=2)
        done = row(asha, "bbbbbbbb22222222", "Send the GST invoice", done_at, status="done", done_at=done_at)
        gone_at = made + timedelta(hours=3)
        gone = row(ben, "cccccccc33333333", "", gone_at, deleted_at=gone_at)
        MemberTodo.objects.filter(pk=live.pk).update(created_at=made)
        HMessage, HTask = self.model("Message"), self.model("Task")
        line = HMessage.objects.create(owner_id=owner.pk, member_id=asha.pk, sender="owner",
                                       title="About: Call Karan", about_todo_id=live.pk)
        # Part 1: a task an older process wrote with due_at only.
        old = HTask.objects.create(owner_id=owner.pk, member_id=asha.pk, title="Old task", status="sent")
        due = timezone.make_aware(datetime(2026, 12, 10, 16, 30), task_due._zone())
        HTask.objects.filter(pk=old.pk).update(due_at=due, due_date=None, due_time=None)

        self.migrate(self.C)

        self.assertEqual(self.personal().count(), 3)
        moved = {r.client_id: r.moved_to for r in self.model("MemberTodo").objects.select_related("moved_to")}
        call, invoice, deleted = moved["aaaaaaaa11111111"], moved["bbbbbbbb22222222"], moved["cccccccc33333333"]
        for task in (call, invoice, deleted):
            self.assertEqual((task.kind, task.visibility, task.created_by, task.created_via),
                             ("personal", "owner_can_read", "member", "windows"))
        self.assertEqual((call.title, call.status, call.client_updated_at, call.created_at, call.member_id),
                         ("Call Karan", "progress", live.updated_at, made, asha.pk))
        self.assertEqual((call.due_date, call.due_time), (date(2026, 12, 9), None))
        self.assertEqual(call.due_at, task_due.compose(date(2026, 12, 9), None))
        self.assertEqual([(s.title, s.done) for s in call.steps.order_by("position")],
                         [("Find the number", True), ("Call", False)])
        self.assertEqual(call.people.get().member_id, asha.pk)
        self.assertEqual((invoice.status, invoice.people.get().done_at), ("done", done_at))
        self.assertEqual((deleted.deleted_at, deleted.title, deleted.steps.count()), (gone_at, "", 0))
        line.refresh_from_db()
        self.assertEqual((line.about_task_id, line.about_todo_id), (call.pk, live.pk))  # about_todo kept
        old.refresh_from_db()
        self.assertEqual((old.due_date, old.due_time), (date(2026, 12, 10), time(16, 30)))
        self.assertEqual(old.kind, "assigned")
        self.assertEqual(MemberTodo.objects.count(), 3)  # the old table stays, read-only, one release

        self.migrate(self.START)  # reverse: the personal tasks it made go, the links are cleared

        self.assertEqual(self.personal().count(), 0)
        self.assertFalse(MemberTodo.objects.filter(moved_to__isnull=False).exists())
        line.refresh_from_db()
        self.assertEqual((line.about_task_id, line.about_todo_id), (None, live.pk))
        self.assertTrue(HTask.objects.filter(pk=old.pk).exists())

        self.migrate(self.C)  # and forward again: the same three
        self.assertEqual(self.personal().count(), 3)
        del done, gone

    def test_forward_merges_into_a_task_with_the_same_client_id(self) -> None:
        """X-16 inside the migration too: a (member, client_id) task already there is merged into, never inserted."""
        self.migrate(self.START)
        owner = User.objects.create_user("owner@acme.in", "pw-12345678")
        asha = Member.objects.create(owner=owner, name="Asha Rao", email="asha@acme.in")
        mine = self.model("Task").objects.create(
            owner_id=owner.pk, member_id=asha.pk, title="Made on the new process", status="todo", kind="personal",
            visibility="private", created_by="member", client_id=CLIENT_ID, client_updated_at=stamp(-60))
        TaskPerson.objects.create(task_id=mine.pk, member=asha)
        todo = row(asha, CLIENT_ID, "Newer from the old process", stamp(-5))
        self.migrate(self.C)
        self.assertEqual(self.personal().count(), 1)
        mine.refresh_from_db()
        self.assertEqual((mine.title, mine.visibility, mine.client_updated_at),
                         ("Newer from the old process", "private", todo.updated_at))
        self.assertEqual(MemberTodo.objects.get().moved_to_id, mine.pk)


    def test_the_reverse_refuses_once_a_moved_task_was_used(self) -> None:
        """Review finding 9: migrating back to 0034 would delete work done on moved to-dos since the switch."""
        self.migrate(self.START)
        owner = User.objects.create_user("owner@acme.in", "pw-12345678")
        asha = Member.objects.create(owner=owner, name="Asha Rao", email="asha@acme.in")
        row(asha, "aaaaaaaa11111111", "Call Karan", stamp(-30))
        self.migrate(self.C)
        task = self.personal().get()
        self.model("Task").objects.filter(pk=task.pk).update(title="Edited on the phone",
                                                             client_updated_at=stamp(-1))
        with self.assertRaises(FrozenUnmoveRefused):  # 0035 runs its frozen copy (L61)
            self.migrate(self.START)
        self.assertEqual(self.personal().get().title, "Edited on the phone")  # nothing deleted
        with mock.patch.dict(os.environ, {"ZINWE_UNMOVE_FORCE": "1"}):
            self.migrate(self.START)
        self.assertEqual(self.personal().count(), 0)


# --- move_todos(): the post-switch run and its idempotency ---------------------------------------------------------


class MoveTodosTests(ApiCase):
    def move(self) -> Any:
        return move_todos()

    def test_a_second_and_third_run_change_nothing(self) -> None:
        row(self.member, "aaaaaaaa11111111", steps=[{"title": "one", "done": True}])
        row(self.member, "bbbbbbbb22222222", status="done", done_at=stamp(-30))
        first = self.move()
        self.assertEqual((first.created, first.merged, first.reapplied), (2, 0, 0))
        self.assertEqual(len(first.changed_ids), 2)
        state = list(personal().order_by("pk").values_list("pk", "rev", "updated_at", "title", "status"))
        steps = list(TaskStep.objects.order_by("pk").values_list("pk", "done", "position"))
        for _ in range(2):
            again = self.move()
            self.assertEqual((again.created, again.merged, again.reapplied, again.relinked, again.changed_ids),
                             (0, 0, 0, 0, []))
        self.assertEqual(list(personal().order_by("pk").values_list("pk", "rev", "updated_at", "title", "status")),
                         state)
        self.assertEqual(list(TaskStep.objects.order_by("pk").values_list("pk", "done", "position")), steps)

    def test_the_deploy_window_create_edit_and_delete_by_the_old_process(self) -> None:
        edited = row(self.member, "aaaaaaaa11111111", "Before", stamp(-30))
        removed = row(self.member, "bbbbbbbb22222222", "Will go", stamp(-30))
        self.move()  # migration C (before the switch)
        # The v1.6 process still serves: it creates one, edits one, deletes one (its own rules on MemberTodo).
        made = row(self.member, "cccccccc33333333", "Made in the window", stamp(-3))
        MemberTodo.objects.filter(pk=edited.pk).update(title="Edited in the window", updated_at=stamp(-2),
                                                       due_date=date(2026, 12, 20))
        MemberTodo.objects.filter(pk=removed.pk).update(title="", deleted_at=stamp(-1), updated_at=stamp(-1))
        rev_before = MemberTodo.objects.get(pk=edited.pk).moved_to.rev

        result = self.move()  # the post-switch step

        self.assertEqual((result.created, result.reapplied), (1, 2))
        by_id = {r.client_id: r.moved_to for r in MemberTodo.objects.select_related("moved_to")}
        self.assertEqual((by_id[made.client_id].title, by_id[made.client_id].visibility),
                         ("Made in the window", "owner_can_read"))
        self.assertEqual((by_id[edited.client_id].title, by_id[edited.client_id].due_date),
                         ("Edited in the window", date(2026, 12, 20)))
        self.assertGreater(by_id[edited.client_id].rev, rev_before)  # F-16: the move bumps rev
        self.assertIsNotNone(by_id[removed.client_id].deleted_at)
        self.assertEqual(by_id[removed.client_id].title, "")
        self.assertEqual(sorted(result.changed_ids), sorted(t.pk for t in by_id.values()))
        third = self.move()
        self.assertEqual((third.created, third.reapplied, third.changed_ids), (0, 0, []))

    def test_an_old_agent_put_to_the_new_process_first_is_merged_x16(self) -> None:
        """Old process made the row; an old agent's PUT reached the new process before the post-switch step."""
        todo = row(self.member, CLIENT_ID, "From the old process", stamp(-10))
        self.as_device(self.token)
        put = self.client.put(todo_url(), {"title": "From the new process", "updated_at": stamp(-5).isoformat()},
                              format="json")
        self.assertEqual(put.status_code, 201, put.content)
        result = self.move()
        self.assertEqual((result.created, result.merged), (0, 1))
        task = personal().get()
        self.assertEqual((task.title, task.visibility), ("From the new process", "private"))  # newest wins, kept
        self.assertEqual(MemberTodo.objects.get(pk=todo.pk).moved_to_id, task.pk)
        # The other way round: the old process's row is the newer one.
        newer = row(self.member, "dddddddd44444444", "Old process, newer", stamp(-1))
        self.client.put(todo_url("dddddddd44444444"), {"title": "New process, older",
                                                        "updated_at": stamp(-4).isoformat()}, format="json")
        self.move()
        self.assertEqual(MemberTodo.objects.get(pk=newer.pk).moved_to.title, "Old process, newer")
        self.assertEqual(personal().count(), 2)

    def test_the_move_keeps_the_to_do_rules(self) -> None:
        # A done older than 5 minutes stays done when the window's row says open; a newer delete wins.
        done_at = stamp(-30)
        todo = row(self.member, "aaaaaaaa11111111", "Done long ago", done_at, status="done", done_at=done_at)
        self.move()
        MemberTodo.objects.filter(pk=todo.pk).update(status="open", done_at=None, updated_at=stamp(-1),
                                                     title="Reopened late")
        self.move()
        task = MemberTodo.objects.get(pk=todo.pk).moved_to
        self.assertEqual((task.status, task.title, task.people.get().done_at), ("done", "Reopened late", done_at))
        # An older row never overwrites a newer task (a phone edit after the move).
        stale = row(self.member, "bbbbbbbb22222222", "Old words", stamp(-20))
        self.move()
        phone = MemberTodo.objects.get(pk=stale.pk).moved_to
        self.as_member()
        self.ok(self.call("patch", url(phone.pk), {"title": "Phone words"}))
        MemberTodo.objects.filter(pk=stale.pk).update(updated_at=stamp(-10))  # still older than the phone edit
        self.move()
        phone.refresh_from_db()
        self.assertEqual(phone.title, "Phone words")

    def test_thread_lines_are_linked_each_run(self) -> None:
        todo = row(self.member, "aaaaaaaa11111111")
        self.move()
        task = MemberTodo.objects.get(pk=todo.pk).moved_to
        # An old dashboard tab posted about the to-do through the old process after migration C.
        line = Message.objects.create(owner=self.owner, member=self.member, sender="owner", title="x", about_todo=todo)
        self.assertEqual(self.move().relinked, 1)
        line.refresh_from_db()
        self.assertEqual((line.about_task_id, line.about_todo_id), (task.pk, todo.pk))
        self.assertEqual(self.move().relinked, 0)

    def test_due_pairs_an_old_process_moved_are_rederived(self) -> None:
        task = self.assigned(due={"date": date(2026, 12, 12), "time": time(10, 0)})
        later = timezone.make_aware(datetime(2026, 12, 14, 15, 45), task_due._zone())
        Task.objects.filter(pk=task.pk).update(due_at=later)  # a v1.6 writer: due_at only
        self.assertEqual(self.move().healed, 1)
        task.refresh_from_db()
        self.assertEqual((task.due_date, task.due_time, task.due_at), (date(2026, 12, 14), time(15, 45), later))
        self.assertEqual(self.move().healed, 0)

    def test_the_management_command(self) -> None:
        row(self.member, "aaaaaaaa11111111")
        out = io.StringIO()
        call_command("move_todos", stdout=out)
        self.assertIn("1 to-do(s) moved", out.getvalue())
        out = io.StringIO()
        call_command("move_todos", "--batch", "1", stdout=out)
        self.assertIn("0 to-do(s) moved", out.getvalue())

    def test_batches_cover_every_row(self) -> None:
        for i in range(7):
            row(self.member, f"batch-{i:04d}-abcd", f"t{i}")
        result = move_todos(batch=2)
        self.assertEqual(result.created, 7)
        self.assertFalse(MemberTodo.objects.filter(moved_to__isnull=True).exists())

    def test_historical_models_class(self) -> None:
        from django.apps import apps

        M = Models.historical(apps)
        self.assertIs(M.Task, Task)  # the live registry gives the real classes; the migration passes its own
        self.assertIs(M.MemberTodo, MemberTodo)


# --- L61: migration 0035 runs a frozen copy of the move; today both give the same result ---------------------------


class FrozenMoveTests(ApiCase):
    """DECISIONS L61: `migrations/_todo_move_0035.py` is 0035's own copy (never edited again). Until the live module
    changes on purpose, both must leave the same rows: the same scenario runs through each, rolled back in between."""

    def scenario(self, move: Any) -> dict[str, Any]:
        now = stamp(0)
        self.assigned(client_id="clash-0001-abcd", title="Assigned, holds the id")
        healed = self.assigned(title="Old due pair", due={"date": date(2026, 12, 12), "time": time(10, 0)})
        Task.objects.filter(pk=healed.pk).update(due_at=timezone.make_aware(datetime(2026, 12, 14, 15, 45),
                                                                              task_due._zone()))
        steps = [{"title": "one", "done": True}, {"title": "two", "done": False}]
        open_row = row(self.member, "aaaaaaaa11111111", "Open with steps", stamp(-50), steps=steps,
                       due_date=date(2026, 12, 20))
        row(self.member, "bbbbbbbb22222222", "Done long ago", stamp(-40), status="done", done_at=stamp(-40))
        row(self.member, "cccccccc33333333", "", stamp(-35), deleted_at=stamp(-35))
        row(self.karan, "dddddddd44444444", "Karan's", stamp(-30))
        row(self.member, "clash-0001-abcd", "Clashing to-do", stamp(-30))
        merged = row(self.member, CLIENT_ID, "From the old process", stamp(-20))
        self.as_device(self.token)
        put = self.client.put(todo_url(), {"title": "From the new process", "updated_at": stamp(-10).isoformat()},
                              format="json")
        self.assertEqual(put.status_code, 201, put.content)
        Message.objects.create(owner=self.owner, member=self.member, sender="owner", title="x", about_todo=open_row)
        first = move(now)
        # The deploy window: the v1.6 process edits, creates and deletes; then the post-switch step.
        MemberTodo.objects.filter(pk=open_row.pk).update(title="Edited in the window", updated_at=stamp(-2),
                                                         status="done", done_at=stamp(-2))
        MemberTodo.objects.filter(pk=merged.pk).update(title="", deleted_at=stamp(-1), updated_at=stamp(-1))
        row(self.member, "eeeeeeee55555555", "Made in the window", stamp(-3))
        Message.objects.create(owner=self.owner, member=self.member, sender="member", title="y", about_todo=open_row)
        second = move(stamp(1))
        return {"first": self.result(first), "second": self.result(second), "rows": self.rows(), "now": now}

    def result(self, result: Any) -> dict[str, Any]:
        data = {k: getattr(result, k) for k in ("created", "merged", "reapplied", "relinked", "healed", "reset",
                                                "skipped")}
        data["changed"] = sorted(self.key(Task.objects.get(pk=i)) for i in result.changed_ids)
        return data

    @staticmethod
    def key(task: Task) -> tuple[Any, ...]:
        return (task.kind, task.member_id, task.client_id or "", task.title if not task.client_id else "")

    def rows(self) -> list[Any]:
        out: list[Any] = []
        for task in sorted(Task.objects.all(), key=self.key):
            fields = {f.attname: getattr(task, f.attname) for f in Task._meta.concrete_fields
                      if f.attname not in ("id", "message_id", "created_at", "updated_at", "status_changed_at")}
            fields["steps"] = list(task.steps.order_by("position").values_list("title", "done", "position"))
            fields["people"] = list(task.people.order_by("position").values_list("member_id", "done_at", "position"))
            fields["activity"] = sorted(task.activity.values_list("action", "by", "note"))
            out.append(fields)
        out.append(sorted((t.client_id, self.key(t.moved_to) if t.moved_to else ())
                          for t in MemberTodo.objects.select_related("moved_to")))
        out.append(sorted((m.title, self.key(m.about_task) if m.about_task else ())
                          for m in Message.objects.select_related("about_task")))
        return out

    @staticmethod
    def clock(start: datetime) -> Any:
        """
        Finding be-int17 #2: both scenarios run on the same made-up clock (a start, then 1 ms more per call), so every
        stamp and every auto_now field gets the same value in both runs. With the real clock the two runs started a
        moment apart and a time could round to the other side of a second (382249 vs 382248), a flaky failure.
        """
        ticks = iter(range(10 ** 9))
        return mock.patch("django.utils.timezone.now", side_effect=lambda: start + timedelta(milliseconds=next(ticks)))

    def run_both(self) -> tuple[dict[str, Any], dict[str, Any]]:
        from django.apps import apps
        from django.db import transaction

        from .migrations import _todo_move_0035 as frozen

        start = timezone.now().replace(microsecond=0)
        sid = transaction.savepoint()
        with self.clock(start):
            live_side = self.scenario(lambda now: move_todos(now=now))
        transaction.savepoint_rollback(sid)
        self.assertFalse(Task.objects.exists())
        with self.clock(start):
            frozen_side = self.scenario(lambda now: frozen.move_todos(frozen.Models.historical(apps), now=now))
        return live_side, frozen_side

    def test_frozen_and_live_move_give_the_same_rows_l61(self) -> None:
        live_side, frozen_side = self.run_both()
        self.assertEqual(live_side["first"], frozen_side["first"])
        self.assertEqual(live_side["second"], frozen_side["second"])
        self.assertEqual(live_side["first"]["skipped"], 1)
        self.assertGreater(live_side["second"]["reapplied"], 0)
        self.assertEqual((live_side["first"]["healed"], live_side["first"]["merged"]), (1, 1))
        self.assertGreater(live_side["second"]["relinked"], 0)
        titles = {r["title"] for r in frozen_side["rows"] if isinstance(r, dict)}
        self.assertTrue({"Edited in the window", "Made in the window", "Karan's"} <= titles, titles)
        for a, b in zip(live_side["rows"], frozen_side["rows"]):
            self.assertEqual(self.normal(a, live_side["now"]), self.normal(b, frozen_side["now"]))
        self.assertEqual(len(live_side["rows"]), len(frozen_side["rows"]))

    @staticmethod
    def normal(value: Any, now: datetime) -> Any:
        """Times relative to the scenario's start (both runs share one made-up clock, so these are exact); owner/member
        ids are the same."""
        if isinstance(value, dict):
            return {k: FrozenMoveTests.normal(v, now) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return type(value)(FrozenMoveTests.normal(v, now) for v in value)
        if isinstance(value, datetime):
            return (value - now).total_seconds()
        return value

    def test_files_on_moved_tasks_block_the_reverse(self) -> None:
        from z_chat.models import ChatFile

        todo = row(self.member, "aaaaaaaa11111111")
        move_todos()
        task = MemberTodo.objects.get(pk=todo.pk).moved_to
        self.assertEqual(used_since_move(Models.real(), [task.pk]), [])
        ChatFile.objects.create(owner=self.owner, by_member=self.member, name="a.pdf", size=1, task=task)
        self.assertEqual(used_since_move(Models.real(), [task.pk]), ["1 file(s) added to them"])
        with self.assertRaisesRegex(UnmoveRefused, "1 file"):
            unmove(Models.real())


# --- The legacy to-do path, as Windows agents 1.3-1.5 drive it ----------------------------------------------------


class AgentCase(ApiCase):
    """Exact calls of `BackendClient.GetTodosAsync` / `SendTodoAsync` (window-app 1.3-1.5) against personal tasks."""

    def agent_get(self) -> dict[str, Any]:
        self.as_device(self.token)
        response = self.client.get(TODOS_URL)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(set(body), {"member_id", "todos"})
        for todo in body["todos"]:
            self.assertEqual(set(todo), TODO_KEYS)
            self.assertRegex(todo["client_id"], AGENT_CLIENT_ID)  # the agent drops a to-do without one
            self.assertIn(todo["status"], ("open", "done"))  # never todo / progress
        return body

    def agent_send(self, client_id: str, raw: str) -> Any:
        self.as_device(self.token)
        return self.client.put(todo_url(client_id), raw, content_type="application/json; charset=utf-8")

    def agent_delete(self, client_id: str, raw: str) -> Any:
        self.as_device(self.token)
        return self.client.delete(todo_url(client_id), raw, content_type="application/json; charset=utf-8")

    def by_client_id(self, client_id: str) -> dict[str, Any]:
        return next(t for t in self.agent_get()["todos"] if t["client_id"] == client_id)


class OldAgentTodoTests(AgentCase):

    def test_a_phone_task_shows_as_a_to_do_and_the_agent_can_work_it(self) -> None:
        self.as_member()
        made = self.ok(self.call("post", API, {"title": "Book the venue", "who": {"me": True},
                                                "checklist": [{"title": "Call"}, {"title": "Pay"}]}), 201)
        cid = made["client_id"]
        self.assertRegex(cid, r"^s[0-9a-f]{31}$")  # a server id for a task made without one (contract 9.2)
        todo = self.by_client_id(cid)
        self.assertEqual((todo["id"], todo["title"], todo["status"], todo["deleted"]),
                         (made["id"], "Book the venue", "open", False))
        self.assertEqual(todo["steps"], [{"title": "Call", "done": False}, {"title": "Pay", "done": False}])
        # The agent ticks a step and marks it done, its clock a little later.
        at = (timezone.now() + timedelta(seconds=5)).isoformat()
        put = self.agent_send(cid, '{"title":"Book the venue","due_date":null,"steps":[{"title":"Call","done":true},'
                                   '{"title":"Pay","done":true}],"status":"done","updated_at":"' + at + '"}')
        self.assertEqual(put.status_code, 200, put.content)
        self.assertEqual(put.json()["status"], "done")
        self.as_member()
        now = self.ok(self.call("get", url(made["id"])))
        self.assertEqual(now["status"], "done")
        self.assertEqual([s["done"] for s in now["steps"]], [True, True])
        self.assertIsNotNone(now["my_undo"])  # the agent's done is undoable on the phone for 5 minutes
        self.assertEqual(personal().count(), 1)
        undone = self.ok(self.call("post", url(made["id"], "action/"), {"action": "undo"}))
        self.assertEqual((undone["status"], [s["done"] for s in undone["steps"]]), ("todo", [False, False]))
        todo = self.by_client_id(cid)
        self.assertEqual((todo["status"], todo["done_at"]), ("open", None))

    def test_a_to_do_sent_done_at_once_is_undoable_too(self) -> None:
        put = self.agent_send(CLIENT_ID, '{"title":"Quick one","steps":[],"status":"done","updated_at":"'
                              + stamp().isoformat() + '"}')
        self.assertEqual((put.status_code, put.json()["status"]), (201, "done"))
        task = personal().get()
        self.as_member()
        self.assertEqual(self.ok(self.call("get", url(task.pk)))["my_undo"]["action"], "done")
        self.assertEqual(self.ok(self.call("post", url(task.pk, "action/"), {"action": "undo"}))["status"], "todo")

    def test_a_phone_edit_reaches_the_agent_at_its_next_sync_x18(self) -> None:
        sent = stamp(-10)
        self.agent_send(CLIENT_ID, '{"title":"Call Karan","due_date":"2026-11-02","steps":[],"status":"open",'
                                   '"updated_at":"' + sent.isoformat() + '"}')
        task = personal().get()
        self.assertEqual(datetime.fromisoformat(self.by_client_id(CLIENT_ID)["updated_at"].replace("Z", "+00:00")),
                         sent)
        self.as_member()
        self.ok(self.call("patch", url(task.pk), {"title": "Call Karan back"}))
        todo = self.by_client_id(CLIENT_ID)
        self.assertEqual(todo["title"], "Call Karan back")
        self.assertGreater(datetime.fromisoformat(todo["updated_at"].replace("Z", "+00:00")), sent)  # it wins there
        task.refresh_from_db()
        self.assertEqual(datetime.fromisoformat(todo["updated_at"].replace("Z", "+00:00")), task.client_updated_at)
        self.assertEqual(datetime.fromisoformat(todo["created_at"].replace("Z", "+00:00")), task.created_at)

    def test_a_ticked_step_reads_open_and_a_due_time_is_kept(self) -> None:
        self.as_member()
        made = self.ok(self.call("post", API, {"title": "Ship it", "who": {"me": True}, "checklist": ["a", "b"],
                                                "due": {"date": "2026-12-12", "time": "16:00"}}), 201)
        step = made["steps"][0]["id"]
        self.ok(self.call("post", url(made["id"], "action/"), {"action": "tick", "step_id": step}))
        self.assertEqual(Task.objects.get(pk=made["id"]).status, "progress")
        todo = self.by_client_id(made["client_id"])
        self.assertEqual((todo["status"], todo["due_date"]), ("open", "2026-12-12"))  # no time for old agents
        # The agent saves it back with the same day: the phone's 16:00 stays; another day drops it.
        at = (timezone.now() + timedelta(seconds=5)).isoformat()
        self.agent_send(made["client_id"], '{"title":"Ship it!","due_date":"2026-12-12","steps":[{"title":"a",'
                                           '"done":true},{"title":"b","done":false}],"status":"open",'
                                           '"updated_at":"' + at + '"}')
        task = Task.objects.get(pk=made["id"])
        self.assertEqual((task.title, task.due_date, task.due_time), ("Ship it!", date(2026, 12, 12), time(16, 0)))
        self.assertEqual(list(task.steps.order_by("position").values_list("pk", flat=True))[0], step)  # tick kept
        at = (timezone.now() + timedelta(seconds=10)).isoformat()
        self.agent_send(made["client_id"], '{"title":"Ship it!","due_date":"2026-12-13","steps":[],"status":"open",'
                                           '"updated_at":"' + at + '"}')
        task.refresh_from_db()
        self.assertEqual((task.due_date, task.due_time, task.status), (date(2026, 12, 13), None, "todo"))

    def test_the_old_device_task_list_never_shows_personal_tasks(self) -> None:
        assigned = self.assigned()
        self.personal(title="Mine only")
        self.agent_send(CLIENT_ID, '{"title":"A to-do","steps":[],"status":"open","updated_at":"'
                        + stamp().isoformat() + '"}')
        self.as_device(self.token)
        listed = self.client.get(DEVICE_TASKS).json()
        self.assertIsInstance(listed, list)  # still a bare array (9.3)
        self.assertEqual([t["id"] for t in listed], [assigned.pk])
        self.assertTrue(all(t["status"] not in ("todo", "done") for t in listed))

    def test_delete_and_undo_as_the_agent_does_them(self) -> None:
        self.agent_send(CLIENT_ID, '{"title":"Call Karan","steps":[{"title":"x","done":false}],"status":"open",'
                                   '"updated_at":"2026-10-30T09:00:00.125+00:00"}')
        gone = self.agent_delete(CLIENT_ID, '{"updated_at":"2026-10-30T09:01:00+00:00"}')
        self.assertEqual((gone.json()["deleted"], gone.json()["title"], gone.json()["steps"]), (True, "", []))
        todo = self.by_client_id(CLIENT_ID)
        self.assertTrue(todo["deleted"])  # every PC of the member learns of it
        self.as_member()
        self.assertEqual(self.call("get", url(personal().get().pk)).status_code, 404)
        back = self.agent_send(CLIENT_ID, '{"title":"Call Karan","steps":[],"status":"open",'
                                          '"updated_at":"2026-10-30T09:02:00+00:00"}')
        self.assertEqual((back.json()["deleted"], back.json()["title"]), (False, "Call Karan"))
        self.ok(self.call("get", url(personal().get().pk)))

    def test_a_retry_after_a_lost_answer_is_one_task(self) -> None:
        raw = '{"title":"Once","steps":[],"status":"open","updated_at":"2026-10-30T09:00:00+00:00"}'
        self.assertEqual(self.agent_send(CLIENT_ID, raw).status_code, 201)
        self.assertEqual(self.agent_send(CLIENT_ID, raw).status_code, 200)
        self.assertEqual(personal().count(), 1)

    def test_an_assigned_tasks_client_id_is_not_a_to_do(self) -> None:
        self.assigned(client_id=CLIENT_ID)
        put = self.agent_send(CLIENT_ID, '{"title":"x","steps":[],"status":"open","updated_at":"'
                              + stamp().isoformat() + '"}')
        self.assertEqual(put.status_code, 400)
        self.assertIn("client_id", put.json())
        self.assertEqual(Task.objects.get(client_id=CLIENT_ID).title, "Send the GST invoice")

    def test_threads_about_a_to_do_use_its_task(self) -> None:
        todo = row(self.member, "aaaaaaaa11111111", "Order toner")
        move_todos()
        task = MemberTodo.objects.get(pk=todo.pk).moved_to
        self.as_owner()
        # The legacy JSON's id (the task) and a pre-move id (the MemberTodo row) both land on the task.
        for about in (task.pk, todo.pk):
            sent = self.call("post", f"{MEMBERS_URL}{self.member.pk}/message/", {"title": "x", "about_todo": about})
            self.assertEqual(self.ok(sent, 201)["about_task"], task.pk)
        rows = self.client.get(f"{MEMBERS_URL}{self.member.pk}/todos/").json()
        self.assertEqual(next(r for r in rows if r["id"] == task.pk)["talk_count"], 2)
        # A private personal task can't take an owner's line, by either id (D3, X-23).
        mine = self.personal(title="Private")
        sent = self.call("post", f"{MEMBERS_URL}{self.member.pk}/message/", {"title": "x", "about_todo": mine.pk})
        self.assertEqual(self.ok(sent, 400), {"about_todo": ["That to-do wasn't found."]})
        # The member's PC replying about it: linked to the task.
        self.as_device(self.token)
        reply = self.call("post", "/api/devices/messages/", {"body": "on it", "about_todo": task.pk})
        self.assertEqual(self.ok(reply, 201)["about_task"], task.pk)
        reply = self.call("post", "/api/devices/messages/", {"body": "mine", "about_todo": mine.pk})
        self.assertIsNone(self.ok(reply, 201)["about_task"])  # no thread on a private task (L7)


# --- Privacy (DECISIONS D3) -------------------------------------------------------------------------------------


class PersonalPrivacyTests(AgentCase):
    def test_new_personal_tasks_are_private_to_the_owner_everywhere(self) -> None:
        self.agent_send(CLIENT_ID, '{"title":"Agent made","steps":[],"status":"done","updated_at":"'
                        + stamp().isoformat() + '"}')
        phone = self.personal(title="Phone made")
        agent = personal().get(client_id=CLIENT_ID)
        self.assertEqual({agent.visibility, phone.visibility}, {"private"})
        self.as_owner()
        self.assertEqual(self.client.get(TODOS_URL).json(), [])
        self.assertEqual(self.client.get(f"{MEMBERS_URL}{self.member.pk}/todos/").json(), [])
        self.assertEqual(self.listed(scope="all", status="all"), [])
        for task in (agent, phone):
            self.assertEqual(self.call("get", url(task.pk)).status_code, 404)
        # No owner feed row and no push for a personal done (X-20).
        since = (timezone.now() - timedelta(minutes=1)).isoformat()
        items = self.client.get(FEED, {"since": since}).json()["items"]
        self.assertEqual([i for i in items if i["kind"] == "task"], [])

    def test_moved_to_dos_stay_readable_by_the_owner(self) -> None:
        todo = row(self.member, CLIENT_ID, "From before", status="done", done_at=stamp(-30))
        move_todos()
        task = MemberTodo.objects.get(pk=todo.pk).moved_to
        self.as_owner()
        self.assertEqual([t["id"] for t in self.client.get(TODOS_URL).json()], [task.pk])
        body = self.ok(self.call("get", url(task.pk)))
        self.assertEqual((body["kind"], body["visibility"], body["status"]), ("personal", "owner_can_read", "done"))
        self.assertEqual(self.call("patch", url(task.pk), {"title": "Owner edit"}).status_code, 403)  # read-only
        self.assertEqual(self.listed(scope="personal", status="all"), [task.pk])
        # Still the member's: the agent keeps editing it through the old path.
        self.as_device(self.token)
        put = self.client.put(todo_url(), {"title": "Edited by the agent", "updated_at": stamp(1).isoformat(),
                                           "status": "done"}, format="json")
        self.assertEqual(put.json()["id"], task.pk)
        task.refresh_from_db()
        self.assertEqual((task.title, task.visibility), ("Edited by the agent", "owner_can_read"))

    def test_activity_rows_of_a_legacy_write(self) -> None:
        self.as_device(self.token)
        self.client.put(todo_url(), {"title": "t", "updated_at": stamp(-2).isoformat()}, format="json")
        self.client.put(todo_url(), {"title": "t", "status": "done", "updated_at": stamp(-1).isoformat()},
                        format="json")
        task = personal().get()
        rows = list(TaskActivity.objects.filter(task=task).order_by("id").values_list("action", "by"))
        self.assertEqual(rows, [("created", "member"), ("done", "member")])
        self.assertIsNotNone(TaskActivity.objects.get(task=task, action="done").undo_until)
        # Reopened inside the window: the done's undo is used up.
        self.client.put(todo_url(), {"title": "t", "status": "open", "updated_at": stamp().isoformat()},
                        format="json")
        self.assertIsNotNone(TaskActivity.objects.get(task=task, action="done").undone_at)
        self.assertEqual(Task.objects.get(pk=task.pk).status, "todo")


# --- Review fixes (wave 3, be-tasks D4 findings 1/4, 5, 7, 8, 9) ---------------------------------------------------


class ReviewFixTests(AgentCase):
    def merged_into_private(self) -> tuple[MemberTodo, Task, Message]:
        """X-16: the old process made the row (and a line about it), an old agent's PUT made a private task first."""
        todo = row(self.member, CLIENT_ID, "From the old process", stamp(-10))
        old_line = Message.objects.create(owner=self.owner, member=self.member, sender="owner", title="x",
                                          about_todo=todo)
        put = self.agent_send(CLIENT_ID, '{"title":"From the new process","steps":[],"status":"open",'
                                         '"updated_at":"' + stamp(-5).isoformat() + '"}')
        self.assertEqual(put.status_code, 201, put.content)
        move_todos()
        task = personal().get()
        self.assertEqual((task.visibility, MemberTodo.objects.get(pk=todo.pk).moved_to_id), ("private", task.pk))
        return todo, task, old_line

    def test_no_line_reaches_a_private_task_merged_x16_findings_1_4(self) -> None:
        todo, task, old_line = self.merged_into_private()
        self.assertFalse(Task.objects.filter(pk=todo.pk, kind="personal").exclude(visibility="private").exists())
        # The owner (a stale old dashboard tab) posting about the pre-move id: refused, as for the task id.
        self.as_owner()
        sent = self.call("post", f"{MEMBERS_URL}{self.member.pk}/message/", {"title": "x", "about_todo": todo.pk})
        self.assertEqual(self.ok(sent, 400), {"about_todo": ["That to-do wasn't found."]})
        # The member's PC replying about it: a plain line, neither the task nor the row.
        self.as_device(self.token)
        reply = self.ok(self.call("post", "/api/devices/messages/", {"body": "on it", "about_todo": todo.pk}), 201)
        line = Message.objects.get(pk=reply["id"])
        self.assertEqual((line.about_task_id, line.about_todo_id), (None, None))
        # The post-switch step never links the line from before the merge to it, and leaves its rev alone.
        rev = Task.objects.get(pk=task.pk).rev
        result = move_todos()
        self.assertEqual((result.relinked, result.changed_ids), (0, []))
        old_line.refresh_from_db()
        self.assertEqual((old_line.about_task_id, old_line.about_todo_id), (None, todo.pk))
        self.assertEqual(Task.objects.get(pk=task.pk).rev, rev)
        self.assertFalse(Message.objects.filter(about_task_id=task.pk).exists())

    def test_a_window_line_about_a_row_merged_later_stays_unlinked(self) -> None:
        """The row isn't moved yet when the line is posted; the post-switch step merges it into a private task."""
        todo = row(self.member, CLIENT_ID, "From the old process", stamp(-10))
        self.agent_send(CLIENT_ID, '{"title":"New","steps":[],"status":"open","updated_at":"'
                        + stamp(-5).isoformat() + '"}')
        self.as_owner()
        sent = self.ok(self.call("post", f"{MEMBERS_URL}{self.member.pk}/message/",
                                 {"title": "x", "about_todo": todo.pk}), 201)  # not moved yet: kept on the row
        move_todos()
        line = Message.objects.get(pk=sent["id"])
        self.assertEqual((line.about_task_id, line.about_todo_id), (None, todo.pk))

    def test_a_pre_move_id_whose_task_was_deleted_is_refused(self) -> None:
        todo = row(self.member, "aaaaaaaa11111111")
        move_todos()
        task = MemberTodo.objects.get(pk=todo.pk).moved_to
        Task.objects.filter(pk=task.pk).update(deleted_at=timezone.now())  # deleted on the phone since
        self.as_owner()
        sent = self.call("post", f"{MEMBERS_URL}{self.member.pk}/message/", {"title": "x", "about_todo": todo.pk})
        self.assertEqual(sent.status_code, 400)

    def test_linked_lines_bump_rev_and_join_changed_ids_finding_7(self) -> None:
        todo = row(self.member, "aaaaaaaa11111111")
        move_todos()
        task = MemberTodo.objects.get(pk=todo.pk).moved_to
        Message.objects.create(owner=self.owner, member=self.member, sender="owner", title="x", about_todo=todo)
        result = move_todos()
        self.assertEqual((result.relinked, result.changed_ids), (1, [task.pk]))
        self.assertEqual(Task.objects.get(pk=task.pk).rev, task.rev + 1)
        again = move_todos()
        self.assertEqual((again.relinked, again.changed_ids), (0, []))
        self.assertEqual(Task.objects.get(pk=task.pk).rev, task.rev + 1)

    def test_v16_statuses_on_personal_tasks_are_reset_finding_5(self) -> None:
        """In the deploy window a v1.6 process lists moved to-dos as assigned tasks and may act on them."""
        ids = {}
        for cid, status in (("aaaaaaaa11111111", "review"), ("bbbbbbbb22222222", "approved"),
                            ("cccccccc33333333", "cancelled"), ("dddddddd44444444", "help")):
            steps = [{"title": "one", "done": True}] if status == "cancelled" else []
            todo = row(self.member, cid, steps=steps)
            ids[status] = todo
        move_todos()
        tasks = {s: MemberTodo.objects.get(pk=t.pk).moved_to for s, t in ids.items()}
        for status, task in tasks.items():
            Task.objects.filter(pk=task.pk).update(status=status)
        revs = {s: Task.objects.get(pk=t.pk).rev for s, t in tasks.items()}
        result = move_todos()
        self.assertEqual(result.reset, 4)
        self.assertEqual(result.changed_ids, sorted(t.pk for t in tasks.values()))
        self.assertIn("4 status(es) reset", result.summary())
        now = {s: Task.objects.get(pk=t.pk) for s, t in tasks.items()}
        self.assertEqual({s: t.status for s, t in now.items()},
                         {"review": "done", "approved": "done", "cancelled": "progress", "help": "todo"})
        for status, task in now.items():
            self.assertGreater(task.rev, revs[status])
            done_at = TaskPerson.objects.get(task=task, member=self.member).done_at
            self.assertEqual(done_at is not None, status in ("review", "approved"))
        # The old agent reads them as to-dos again (open / done only), and a second run changes nothing.
        self.assertEqual({t["client_id"]: t["status"] for t in self.agent_get()["todos"]},
                         {"aaaaaaaa11111111": "done", "bbbbbbbb22222222": "done", "cccccccc33333333": "open",
                          "dddddddd44444444": "open"})
        self.assertEqual((move_todos().reset, move_todos().changed_ids), (0, []))

    def test_a_row_an_assigned_task_holds_is_counted_and_shown_finding_8(self) -> None:
        self.assigned(client_id=CLIENT_ID)
        row(self.member, CLIENT_ID, "Clashing to-do")
        result = move_todos()
        self.assertEqual((result.created, result.merged, result.skipped), (0, 0, 1))
        self.assertIn("1 left unmoved (an assigned task holds the id)", result.summary())
        self.assertFalse(personal().exists())
        out = io.StringIO()
        call_command("move_todos", stdout=out)
        self.assertIn("1 left unmoved", out.getvalue())  # each run shows it again until the lead sorts it out

    def test_unmove_refuses_after_post_switch_use_finding_9(self) -> None:
        todo = row(self.member, "aaaaaaaa11111111")
        move_todos()
        task = MemberTodo.objects.get(pk=todo.pk).moved_to
        unmove(Models.real())  # nothing used yet: the reverse runs
        self.assertFalse(personal().exists())
        move_todos()
        task = MemberTodo.objects.get(pk=todo.pk).moved_to
        # A line posted on the task since the switch.
        Message.objects.create(owner=self.owner, member=self.member, sender="owner", title="x", about_task=task)
        with self.assertRaisesRegex(UnmoveRefused, "1 chat line"):
            unmove(Models.real())
        Message.objects.filter(about_task=task).delete()
        # A phone edit.
        self.as_member()
        self.ok(self.call("patch", url(task.pk), {"title": "Phone words"}))
        with self.assertRaisesRegex(UnmoveRefused, "edited since the move"):
            unmove(Models.real())
        self.assertTrue(personal().filter(pk=task.pk).exists())
        # The migration's reverse reads the force switch from the environment.
        from django.apps import apps

        migration = importlib.import_module("z_devices.migrations.0035_tasks_v17_data")
        with self.assertRaises(FrozenUnmoveRefused):  # 0035 runs its frozen copy (L61)
            migration.backward(apps, None)
        with mock.patch.dict(os.environ, {"ZINWE_UNMOVE_FORCE": "1"}):
            migration.backward(apps, None)
        self.assertFalse(personal().exists())
