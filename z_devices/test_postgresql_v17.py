"""
BE-01 K9 (contract tasks §9.1 items 4-5, DECISIONS L8, L23): what only PostgreSQL can show for the v1.7 task data.

- The roll-forward-only guard of `zinwe-server.sh` (`_v2/infra/k6/02-live-move-todos-guard.patch`) asks psql
  `SELECT count(*) FROM django_migrations WHERE app = '<app>' AND name = '<name>'` for each entry of
  `ROLL_FORWARD_ONLY`; the same SQL runs here on the real database. The entries must be real migrations (checked on
  every database, so a rename breaks the test run, not a rollback at night).
- The D4 joins of `todo_move`: `relink_lines`'s `.exclude(about_todo__moved_to__visibility=private)` across the
  nullable `moved_to` join, and `used_since_move`'s `moved_to__client_updated_at > F("updated_at")` comparison of two
  timestamps on different tables, down to the microsecond.

The PostgreSQL classes are skipped on SQLite (the local run); the first real run is the VPS test step.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import skipUnless

from django.db import connection
from django.db.migrations.loader import MigrationLoader
from django.test import TestCase
from django.utils import timezone

from z_apps._testing import make_company

from .models import Member, MemberTodo, Message, Task
from .todo_move import Models, move_todos, relink_lines, used_since_move

PG_ONLY = "PostgreSQL only: runs on the VPS test step"

ROLL_FORWARD_FILE = Path(__file__).with_name("roll_forward_only.txt")


def roll_forward_only() -> list[tuple[str, str]]:
    """`z_devices/roll_forward_only.txt` as zinwe-server.sh reads it: one `app:name` a line, `#` comments, blanks
    skipped. The script's own ROLL_FORWARD_ONLY array is only a floor (k6 guard_test.sh checks it equals this file)."""
    out = []
    for raw in ROLL_FORWARD_FILE.read_text(encoding="utf-8").splitlines():
        line = "".join(raw.split("#", 1)[0].split())
        if line:
            app, _, name = line.partition(":")
            out.append((app, name))
    return out


ROLL_FORWARD_ONLY = roll_forward_only()
GUARD_SQL = "SELECT count(*) FROM django_migrations WHERE app = %s AND name = %s"


def applied(app: str, name: str) -> int:
    with connection.cursor() as cur:
        cur.execute(GUARD_SQL, [app, name])
        return int(cur.fetchone()[0])


class RollForwardListTests(TestCase):
    """On every database: each guarded name is a migration on disk."""

    def test_the_file_starts_with_the_v17_floor_and_every_entry_is_safe_for_the_script(self) -> None:
        self.assertEqual(ROLL_FORWARD_ONLY[:2], [("z_devices", "0034_tasks_v17"), ("z_devices", "0035_tasks_v17_data")])
        for app, name in ROLL_FORWARD_ONLY:
            # The script puts these into SQL and a path, and refuses anything else (fail closed).
            self.assertRegex(app, re.compile(r"^[a-z_]+$"))
            self.assertRegex(name, re.compile(r"^[0-9a-z_]+$"))
        self.assertEqual(len(set(ROLL_FORWARD_ONLY)), len(ROLL_FORWARD_ONLY))

    def test_every_guarded_migration_exists(self) -> None:
        loader = MigrationLoader(None, ignore_no_migrations=True)
        for key in ROLL_FORWARD_ONLY:
            self.assertIn(key, loader.disk_migrations, f"{key} is in ROLL_FORWARD_ONLY but not on disk")
        # 0034 is the first v1.7 tasks migration (L23): the one before it is v1.6's last.
        parents = loader.disk_migrations[ROLL_FORWARD_ONLY[0]].dependencies
        self.assertTrue(any(app == "z_devices" and name < "0034" for app, name in parents), parents)


@skipUnless(connection.vendor == "postgresql", PG_ONLY)
class RollbackGuardSqlTests(TestCase):
    def test_the_guard_query_sees_the_v17_migrations(self) -> None:
        for app, name in ROLL_FORWARD_ONLY:
            self.assertEqual(applied(app, name), 1, f"{app}.{name}")

    def test_an_unknown_name_reads_zero(self) -> None:
        self.assertEqual(applied("z_devices", "9999_not_a_migration"), 0)

    def test_a_database_without_the_rows_reads_zero_so_the_guard_allows(self) -> None:
        # What a v1.6 database looks like to the guard (the rows are rolled back with the test transaction).
        with connection.cursor() as cur:
            cur.execute("DELETE FROM django_migrations WHERE app = %s AND name IN (%s, %s)",
                        ["z_devices", ROLL_FORWARD_ONLY[0][1], ROLL_FORWARD_ONLY[1][1]])
        for app, name in ROLL_FORWARD_ONLY:
            self.assertEqual(applied(app, name), 0)


def stamp_us(minutes: int, micro: int) -> datetime:
    return (timezone.now() + timedelta(minutes=minutes)).replace(microsecond=micro)


@skipUnless(connection.vendor == "postgresql", PG_ONLY)
class TodoMoveJoinTests(TestCase):
    def setUp(self) -> None:
        self.c = make_company("acme")
        self.owner = self.c.owner
        self.asha = Member.objects.create(owner=self.owner, name="Asha Rao", email="asha@acme.in")

    def todo(self, client_id: str, at: datetime | None = None, **kw: Any) -> MemberTodo:
        return MemberTodo.objects.create(owner=self.owner, member=self.asha, client_id=client_id, title="Order toner",
                                         updated_at=at or stamp_us(-30, 123456), **kw)

    def line(self, todo: MemberTodo) -> Message:
        return Message.objects.create(owner=self.owner, member=self.asha, sender="owner", title="About it",
                                      about_todo=todo)

    def moved(self, todo: MemberTodo) -> Task:
        return MemberTodo.objects.select_related("moved_to").get(pk=todo.pk).moved_to

    # --- relink_lines: .exclude(about_todo__moved_to__visibility=private) -------------------------------------

    def test_relink_skips_private_tasks_and_unmoved_rows(self) -> None:
        readable, merged = self.todo("aaaaaaaa11111111"), self.todo("bbbbbbbb22222222")
        move_todos()
        open_task, private_task = self.moved(readable), self.moved(merged)
        Task.objects.filter(pk=private_task.pk).update(visibility="private")  # an X-16 merge into a new private task
        unmoved = self.todo("cccccccc33333333")  # made after the move: no task yet
        to_open, to_private, to_unmoved = self.line(readable), self.line(merged), self.line(unmoved)
        rev = {t.pk: t.rev for t in Task.objects.filter(pk__in=[open_task.pk, private_task.pk])}

        linked, touched = relink_lines(Models.real())

        self.assertEqual((linked, touched), (1, [open_task.pk]))
        got = dict(Message.objects.filter(pk__in=[to_open.pk, to_private.pk, to_unmoved.pk])
                   .values_list("pk", "about_task_id"))
        self.assertEqual(got, {to_open.pk: open_task.pk, to_private.pk: None, to_unmoved.pk: None})
        self.assertEqual(Task.objects.get(pk=open_task.pk).rev, rev[open_task.pk] + 1)
        self.assertEqual(Task.objects.get(pk=private_task.pk).rev, rev[private_task.pk])
        self.assertEqual(relink_lines(Models.real()), (0, []))

    def test_relink_links_every_line_of_every_task(self) -> None:
        todos = [self.todo(f"t{n:015d}") for n in range(6)]
        move_todos()
        for todo in todos:
            self.line(todo)
            self.line(todo)
        linked, touched = relink_lines(Models.real())
        self.assertEqual((linked, len(touched)), (12, 6))

    # --- used_since_move: moved_to__client_updated_at > F("updated_at") -------------------------------------------

    def test_edited_count_compares_to_the_microsecond(self) -> None:
        same, later, earlier = (self.todo("aaaaaaaa11111111"), self.todo("bbbbbbbb22222222"),
                                self.todo("cccccccc33333333"))
        move_todos()
        ids = [self.moved(t).pk for t in (same, later, earlier)]
        for todo in (same, later, earlier):  # the move stores the row's own time
            self.assertEqual(self.moved(todo).client_updated_at, MemberTodo.objects.get(pk=todo.pk).updated_at)
        self.assertEqual(used_since_move(Models.real(), ids), [])

        base = MemberTodo.objects.get(pk=later.pk).updated_at
        Task.objects.filter(pk=self.moved(later).pk).update(client_updated_at=base + timedelta(microseconds=1))
        Task.objects.filter(pk=self.moved(earlier).pk).update(
            client_updated_at=MemberTodo.objects.get(pk=earlier.pk).updated_at - timedelta(microseconds=1))
        self.assertEqual(used_since_move(Models.real(), ids), ["1 task(s) edited since the move"])

    def test_edited_count_ignores_tasks_not_asked_about(self) -> None:
        mine, other = self.todo("aaaaaaaa11111111"), self.todo("bbbbbbbb22222222")
        move_todos()
        Task.objects.filter(pk=self.moved(other).pk).update(client_updated_at=timezone.now() + timedelta(days=1))
        self.assertEqual(used_since_move(Models.real(), [self.moved(mine).pk]), [])
        self.assertEqual(used_since_move(Models.real(), [self.moved(other).pk]), ["1 task(s) edited since the move"])

    def test_edited_count_with_a_null_client_time(self) -> None:
        todo = self.todo("aaaaaaaa11111111")
        move_todos()
        task = self.moved(todo)
        Task.objects.filter(pk=task.pk).update(client_updated_at=None)  # NULL > x is unknown: not counted
        self.assertEqual(used_since_move(Models.real(), [task.pk]), [])
