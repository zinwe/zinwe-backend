"""
v1.7 migration C (contract tasks 9.1 C, R7; TASK-06, be-tasks D4): the data step after schema migration B (0034).

(1) `due_date` / `due_time` derived from `due_at` in the work zone (00:00 or 23:59 and later = no time).
(2) Every `MemberTodo` row (live or deleted) -> `Task(kind=personal, visibility=owner_can_read, created_by=member,
    created_via=windows)` + its `TaskPerson` + `TaskStep`s, `moved_to` set; a row whose (member, client_id) task exists
    already is merged into it (X-16).
(3) `Message.about_todo` lines -> `about_task` = the moved task (`about_todo` kept).

All three through `move_todos()` with the historical models (9.4 T3), batched and idempotent: the same rules the
post-switch deploy step runs again as `manage.py move_todos` (9.1 items 1-3; NOT `zinwe-run ship`). Since DECISIONS L61
this migration runs its own FROZEN copy of `z_devices.todo_move` (`_todo_move_0035.py` next to it), so later edits of
the app module never change what 0035 does. Emits no live events (no v1.7 client is connected yet).

Reverse: delete the personal tasks the move made, clear `moved_to` (contract 9.1 C). Releases that ran this migration
roll forward only (DECISIONS L8, L23): no code rollback to v1.6 (the K6 guard keys on 0034). The reverse refuses
(`UnmoveRefused`) when the moved tasks were used since the switch (edits, thread lines, activity, files), because
that work would be deleted for good; `ZINWE_UNMOVE_FORCE=1` in the environment deletes it anyway.
"""
import os

from django.db import migrations


def forward(apps, schema_editor):
    from z_devices.migrations._todo_move_0035 import Models, move_todos

    move_todos(Models.historical(apps))


def backward(apps, schema_editor):
    from z_devices.migrations._todo_move_0035 import Models, unmove

    unmove(Models.historical(apps), force=os.environ.get("ZINWE_UNMOVE_FORCE") == "1")


class Migration(migrations.Migration):

    dependencies = [
        ('z_devices', '0034_tasks_v17'),
        # ChatFile.task (D5): the reverse counts files added to moved tasks (L61).
        ('z_chat', '0005_chatfile_task'),
    ]

    operations = [
        migrations.RunPython(forward, backward, elidable=False),
    ]
