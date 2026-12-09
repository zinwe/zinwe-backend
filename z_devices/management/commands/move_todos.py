"""
`manage.py move_todos` (TASK-06, contract tasks 9.1 items 1-3, F13): the post-switch deploy step "Move to-dos".

Deploy runs `migrate` (migration C moves every to-do) BEFORE the switch, while the v1.6 API still serves; in that
window the old process can create or edit `MemberTodo` rows and post `about_todo` lines. Run right after the switch
(`zinwe-server.sh deploy`, after `systemctl restart zinwe-relay@`, before the health check; the K6 infra patch adds the
step, the lead applies it), this moves what the window added, re-applies what it edited, links the lines and
re-derives due pairs an old process moved. Idempotent: a third run changes nothing. A failure must NOT roll the
release back (the data is moved; the old release can't read personal tasks): the step shows red and the lead re-runs
`zinwe-server.sh move-todos <flavour>`, which runs this command.

Live events: D7 emits `task.upsert` (reason `moved`) for `MoveResult.changed_ids` once z_live is on the branch.
"""
from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Move to-dos the old process wrote during a deploy into personal tasks (idempotent; run after the switch)."

    def add_arguments(self, parser: Any) -> None:
        parser.add_argument("--batch", type=int, default=500, help="Rows per batch (default 500).")

    def handle(self, *args: Any, **options: Any) -> None:
        from z_devices.todo_move import move_todos

        result = move_todos(batch=max(1, int(options["batch"])))
        self.stdout.write(result.summary())
