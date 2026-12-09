"""
BE-02 D1: migration B (z_devices 0034) and D (z_chat 0005), schema only. Contract _v2/contracts/tasks.md 4 and 9.1.

The rolling-deploy rule (v1.4, models.py): every new column is nullable or has a db_default, so the v1.6 release (which
doesn't know them) can still insert. These tests insert with only the v1.6 columns, as that release's SQL would.
"""
from __future__ import annotations

from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.utils import timezone

from z_auth.models import User

from .models import Member, MemberTodo, Message, Task, TaskPlacement


class MigrationBTests(TestCase):
    def setUp(self) -> None:
        self.owner = User.objects.create_user("owner@acme.in", "pw-12345678")
        self.member = Member.objects.create(owner=self.owner, name="Asha Rao", email="asha@acme.in")

    def _insert(self, table: str, values: dict) -> int:
        cols = ", ".join(values)
        marks = ", ".join(["%s"] * len(values))
        with connection.cursor() as cur:
            cur.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(values.values()))
            cur.execute(f"SELECT MAX(id) FROM {table}")
            return cur.fetchone()[0]

    def test_v16_task_insert_gets_the_v17_defaults(self) -> None:
        now = timezone.now()
        pk = self._insert("z_devices_task", {
            "owner_id": self.owner.pk, "member_id": self.member.pk, "title": "Reconcile October GST", "note": "",
            "priority": "normal", "status": "sent", "help_note": "", "status_changed_at": now,
            "status_changed_by": "owner", "created_at": now, "updated_at": now,
        })
        task = Task.objects.get(pk=pk)
        self.assertEqual(task.kind, "assigned")
        self.assertEqual(task.visibility, "team")
        self.assertEqual(task.created_by, "owner")
        self.assertEqual(task.created_via, "legacy")
        self.assertEqual(task.source_kind, "")
        self.assertEqual(task.source_url, "")
        self.assertEqual(task.rev, 1)
        for name in ("created_by_member_id", "source_id", "client_id", "client_updated_at", "due_date", "due_time",
                     "deleted_at"):
            self.assertIsNone(getattr(task, name), name)

    def test_v16_message_and_todo_inserts_still_work(self) -> None:
        now = timezone.now()
        mid = self._insert("z_devices_message", {
            "owner_id": self.owner.pk, "member_id": self.member.pk, "sender": "owner", "channel": "chat",
            "title": "", "body": "hi", "severity": "info", "read_by_owner": True, "read_by_member": False,
            "created_at": now,
        })
        self.assertIsNone(Message.objects.get(pk=mid).edited_at)
        tid = self._insert("z_devices_membertodo", {
            "owner_id": self.owner.pk, "member_id": self.member.pk, "client_id": "abcdef0123456789", "title": "Call",
            "steps": "[]", "status": "open", "updated_at": now, "created_at": now,
        })
        self.assertIsNone(MemberTodo.objects.get(pk=tid).moved_to_id)

    def test_title_takes_200(self) -> None:
        task = Task.objects.create(owner=self.owner, member=self.member, title="x" * 200)
        self.assertEqual(len(Task.objects.get(pk=task.pk).title), 200)

    def test_client_id_unique_per_member_when_set(self) -> None:
        Task.objects.create(owner=self.owner, member=self.member, title="a")
        Task.objects.create(owner=self.owner, member=self.member, title="b")  # two nulls are fine
        Task.objects.create(owner=self.owner, member=self.member, title="c", client_id="abcdef0123456789")
        other = Member.objects.create(owner=self.owner, name="Karan", email="karan@acme.in")
        Task.objects.create(owner=self.owner, member=other, title="d", client_id="abcdef0123456789")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Task.objects.create(owner=self.owner, member=self.member, title="e", client_id="abcdef0123456789")

    def test_one_placement_per_viewer_owner_included(self) -> None:
        task = Task.objects.create(owner=self.owner, member=self.member, title="a")
        day = timezone.localdate()
        TaskPlacement.objects.create(task=task, viewer_member=None, lane="today", rank="m", day=day)
        TaskPlacement.objects.create(task=task, viewer_member=self.member, lane="next", rank="m", day=day)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TaskPlacement.objects.create(task=task, viewer_member=None, lane="next", rank="n", day=day)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TaskPlacement.objects.create(task=task, viewer_member=self.member, lane="today", rank="n", day=day)

    def test_chat_file_task_link(self) -> None:
        from z_chat.models import ChatFile

        task = Task.objects.create(owner=self.owner, member=self.member, title="a")
        f = ChatFile.objects.create(owner=self.owner, name="invoice.pdf", size=10)
        self.assertIsNone(f.task_id)
        self.assertEqual(ChatFile.objects.get(pk=f.pk).task_added_by, "")
        f.task, f.task_added_by = task, "owner"
        f.save()
        self.assertEqual(list(task.files.all()), [f])
        task.delete()
        self.assertIsNone(ChatFile.objects.get(pk=f.pk).task_id)  # SET_NULL: the record outlives the task
