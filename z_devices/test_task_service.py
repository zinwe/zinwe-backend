"""
BE-02 D2: the one task service (task_service.py). Contract _v2/contracts/tasks.md 2, 5-7, 9.2-9.3.

The legacy views' own suites (test_tasks, test_team_tasks, test_task_undo, test_member_todos) run unchanged on top of
the service (`legacy=True`); these tests cover what the service adds: personal tasks, `who` shapes, `client_id`
idempotency, `source`, `if_rev`, `mode` on edit (P2), the canonical order, `scope`, `changed_since`, the legacy
filters (no personal task on an old path) and `rev` going up whenever the Task JSON changes (F-16).
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from typing import Any
from unittest import mock

from django.utils import timezone
from rest_framework import status

from z_chat import services as chat

from . import task_due, task_service, work_tasks
from .models import Device, Member, Message, Task, TaskActivity, TaskPerson, TaskStep
from .owner_feed import feed
from .serializers import TaskSerializer, task_context
from .task_service import Actor, TaskConflict, TaskForbidden, TaskNotFound
from .task_undo import UNDO_WINDOW, UndoRefused
from .test_task_undo import clock
from .test_tasks import TASKS_URL, task_url
from .test_team_tasks import TeamTaskCase
from .tests import MEMBERS_URL, MESSAGES_URL
from .work_tasks import TaskRefused, owner_needs_count


class ServiceCase(TeamTaskCase):
    """Owner + Asha (PC, self.token), Karan and Emily (PCs)."""

    def setUp(self) -> None:
        super().setUp()
        self.boss = Actor.for_owner(self.owner)
        self.asha = Actor.for_member(self.member)
        self.karan_a = Actor.for_member(self.karan)
        self.asha_pc = Actor.for_device(Device.objects.get(member=self.member))

    def assigned(self, **kw: Any) -> Task:
        kw.setdefault("who", {"member_ids": [self.member.pk]})
        with self.captureOnCommitCallbacks(execute=True):
            task, created = task_service.create(self.boss, title=kw.pop("title", "Send the GST invoice"), **kw)
        self.assertTrue(created)
        return task

    def personal(self, actor: Actor | None = None, **kw: Any) -> Task:
        kw.setdefault("who", {"me": True})
        with self.captureOnCommitCallbacks(execute=True):
            task, created = task_service.create(actor or self.asha, title=kw.pop("title", "Call the bank"), **kw)
        self.assertTrue(created)
        return task

    def ids(self, actor: Actor, **kw: Any) -> list[int]:
        return [t.pk for t in task_service.list_tasks(actor, **kw)["results"]]


# --- Create --------------------------------------------------------------------------------------------------------


class CreateAssignedTests(ServiceCase):
    def test_owner_create_sets_the_v17_fields(self) -> None:
        line = Message.objects.create(owner=self.owner, member=self.member, body="Can you send the invoice?")
        task = self.assigned(
            who={"member_ids": [self.member.pk, self.karan.pk]}, due={"date": date(2026, 12, 12), "time": time(16, 0)},
            checklist=[{"title": "Draft", "owner_id": self.karan.pk}], mode="any", source={"kind": "admin_line",
            "id": line.pk}, created_via="chat", client_id="web-0001-abcd",
        )
        self.assertEqual((task.kind, task.visibility, task.created_by, task.created_via),
                         ("assigned", "team", "owner", "chat"))
        self.assertEqual((task.source_kind, task.source_id), ("admin_line", line.pk))
        self.assertEqual(task.client_id, "web-0001-abcd")
        self.assertEqual((task.due_date, task.due_time), (date(2026, 12, 12), time(16, 0)))
        self.assertEqual(timezone.localtime(task.due_at).strftime("%Y-%m-%d %H:%M"), "2026-12-12 16:00")
        self.assertEqual(task_service.due_json(task), {"date": "2026-12-12", "time": "16:00"})
        self.assertEqual(task_service.source_json(task), {"kind": "admin_line", "id": line.pk, "url": ""})
        self.assertEqual(task.mode, "any")
        self.assertEqual([p.member_id for p in task.people.all()], [self.member.pk, self.karan.pk])
        self.assertIsNotNone(task.message_id)  # assigned tasks keep their card line

    def test_same_client_id_twice_is_one_task(self) -> None:
        first = self.assigned(client_id="web-0001-abcd")
        again, created = task_service.create(self.boss, title="Other words", who={"member_ids": [self.karan.pk]},
                                             client_id="web-0001-abcd")
        self.assertFalse(created)
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(Task.objects.count(), 1)
        self.assertEqual(Message.objects.filter(kind="task").count(), 1)

    def test_due_without_time_is_any_time_that_day(self) -> None:
        task = self.assigned(due={"date": date(2026, 12, 12), "time": None})
        self.assertIsNone(task.due_time)
        self.assertEqual(timezone.localtime(task.due_at).strftime("%H:%M"), "23:59")
        self.assertEqual(task_service.due_json(task), {"date": "2026-12-12", "time": None})

    def test_group_only_goes_to_its_people(self) -> None:
        group = chat.create_group(self.owner, "Launch", member_ids=[self.karan.pk, self.emily.pk])
        task = self.assigned(who={"group_id": group.pk})
        self.assertEqual(sorted(p.member_id for p in task.people.all()), sorted([self.karan.pk, self.emily.pk]))
        self.assertEqual(task.group_id, group.pk)

    def test_limits_and_refusals(self) -> None:
        self.assigned(title="x" * 200, checklist=[f"Step {i}" for i in range(50)])
        cases = [
            ({"title": "x" * 201}, "title"),
            ({"title": "   "}, "title"),
            ({"checklist": [f"s{i}" for i in range(51)]}, "checklist"),
            ({"who": {"me": True}}, "member_ids"),
            ({"who": {}}, "member_ids"),
            ({"who": {"member_ids": [999999]}}, "member_ids"),
            ({"who": {"group_id": 999999}}, "group_id"),
            ({"client_id": "short"}, "client_id"),
            ({"created_via": "repeat"}, "created_via"),
            ({"created_via": "fax"}, "created_via"),
            ({"source": {"kind": "page"}}, "source"),
            ({"source": {"kind": "admin_line", "id": 999999}}, "source"),
            ({"priority": "urgent"}, "priority"),
        ]
        for extra, field in cases:
            body = {"title": "A task", "who": {"member_ids": [self.member.pk]}, **extra}
            with self.subTest(extra=extra), self.assertRaises(TaskRefused) as ctx:
                task_service.create(self.boss, **body)
            self.assertEqual(ctx.exception.field, field)

    def test_default_created_via_per_caller(self) -> None:
        self.assertEqual(self.assigned().created_via, "dashboard")
        self.assertEqual(self.personal(self.asha_pc).created_via, "windows")

    def test_legacy_post_keeps_its_shape_and_marks_legacy(self) -> None:
        due = timezone.make_aware(datetime(2026, 12, 12, 16, 0, 30))
        body = self.team(due_at=due.isoformat())
        self.assertNotIn("kind", body)  # the v1.6 shape, nothing new on the old path
        task = Task.objects.get(pk=body["id"])
        self.assertEqual(task.created_via, "legacy")
        self.assertEqual(task.due_at, due)  # kept exactly as given
        self.assertEqual((task.due_date, task.due_time), (date(2026, 12, 12), time(16, 0)))


class SourceTests(ServiceCase):
    def test_admin_line_must_be_the_callers(self) -> None:
        mine = Message.objects.create(owner=self.owner, member=self.member, body="hi")
        theirs = Message.objects.create(owner=self.owner, member=self.karan, body="hi")
        self.personal(source={"kind": "admin_line", "id": mine.pk})
        with self.assertRaises(TaskRefused):
            task_service.create(self.asha, title="t", who={"me": True}, source={"kind": "admin_line", "id": theirs.pk})
        other_owner, other_member = self.other_owner()
        foreign = Message.objects.create(owner=other_owner, member=other_member, body="hi")
        with self.assertRaises(TaskRefused):
            task_service.create(self.boss, title="t", who={"member_ids": [self.member.pk]},
                                source={"kind": "admin_line", "id": foreign.pk})

    def test_chat_line_group_yes_direct_never_for_the_owner(self) -> None:
        group = chat.create_group(self.owner, "Launch", member_ids=[self.member.pk, self.karan.pk])
        g_line = chat.post(group, "Who takes the invoice?", None)
        self.assigned(source={"kind": "chat_line", "id": g_line.pk})
        self.personal(self.karan_a, source={"kind": "chat_line", "id": g_line.pk})  # Karan is in the group
        with self.assertRaises(TaskRefused):  # Emily is not
            task_service.create(Actor.for_member(self.emily), title="t", who={"me": True},
                                source={"kind": "chat_line", "id": g_line.pk})
        conv, row = chat.start_direct(self.member, self.karan.pk)
        d_line = chat.post(conv, "Between us", self.member, row)
        self.personal(source={"kind": "chat_line", "id": d_line.pk})
        with self.assertRaises(TaskRefused):
            task_service.create(self.boss, title="t", who={"member_ids": [self.member.pk]},
                                source={"kind": "chat_line", "id": d_line.pk})

    def test_page_source_keeps_the_url(self) -> None:
        task = self.personal(source={"kind": "page", "url": "https://example.com/brief"}, created_via="extension")
        self.assertEqual(task_service.source_json(task),
                         {"kind": "page", "id": None, "url": "https://example.com/brief"})


class CreatePersonalTests(ServiceCase):
    def test_member_makes_a_private_personal_task(self) -> None:
        task = self.personal(due={"date": date(2026, 12, 12), "time": None}, checklist=["Find the form", "Sign"],
                             client_id="todo-0001-aaaa", priority="high")
        self.assertEqual((task.kind, task.visibility, task.status), ("personal", "private", "todo"))
        self.assertEqual((task.created_by, task.created_by_member_id), ("member", self.member.pk))
        self.assertEqual(task.member_id, self.member.pk)
        self.assertIsNone(task.message_id)  # no card line, no chat
        self.assertEqual([p.member_id for p in task.people.all()], [self.member.pk])
        self.assertEqual([s.title for s in task.steps.all()], ["Find the form", "Sign"])
        self.assertIsNotNone(task.client_updated_at)
        self.assertFalse(Message.objects.exists())

    def test_member_client_id_retry_is_the_same_task(self) -> None:
        first = self.personal(client_id="todo-0001-aaaa")
        again, created = task_service.create(self.asha_pc, title="Call the bank", who={"me": True},
                                             client_id="todo-0001-aaaa")
        self.assertFalse(created)
        self.assertEqual(again.pk, first.pk)
        # Another member may use the same id for their own task.
        self.personal(self.karan_a, client_id="todo-0001-aaaa")

    def test_member_can_not_assign_others(self) -> None:
        for who in ({"member_ids": [self.karan.pk]}, {"me": True, "member_ids": [self.karan.pk]}, {"group_id": 1}):
            with self.subTest(who=who), self.assertRaises(TaskForbidden) as ctx:
                task_service.create(self.asha, title="t", who=who)
            self.assertEqual(ctx.exception.code, "assign_not_allowed")
        self.personal(who={"member_ids": [self.member.pk]})  # naming yourself is the same as `me`

    def test_personal_has_no_team_fields(self) -> None:
        for extra, field in (({"mode": "any"}, "mode"), ({"repeat": "day"}, "repeat"),
                             ({"checklist": [{"title": "x", "owner_id": self.member.pk}]}, "checklist"),
                             ({"who": {}}, "who")):
            body = {"title": "t", "who": {"me": True}, **extra}
            with self.subTest(extra=extra), self.assertRaises(TaskRefused) as ctx:
                task_service.create(self.asha, **body)
            self.assertEqual(ctx.exception.field, field)

    def test_device_legacy_create_is_still_refused(self) -> None:
        with self.assertRaises(TaskForbidden):
            task_service.create(self.asha_pc, legacy=True, title="t", who={"me": True})
        self.as_device(self.token)
        response = self.client.post(TASKS_URL, {"title": "t", "member_ids": [self.member.pk]}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


# --- Who sees what ---------------------------------------------------------------------------------------------------


class VisibilityTests(ServiceCase):
    def setUp(self) -> None:
        super().setUp()
        self.job = self.assigned()
        self.secret = self.personal(title="Book the doctor")
        self.readable = self.personal(title="Old to-do")
        Task.objects.filter(pk=self.readable.pk).update(visibility="owner_can_read")
        self.karans = self.personal(self.karan_a, title="Karan's own")

    def test_owner_never_sees_a_private_personal_task(self) -> None:
        got = self.ids(self.boss, status="all")
        self.assertIn(self.job.pk, got)
        self.assertIn(self.readable.pk, got)
        self.assertNotIn(self.secret.pk, got)
        self.assertNotIn(self.karans.pk, got)
        self.assertIsNone(task_service.get_task(self.boss, self.secret.pk))
        with self.assertRaises(TaskNotFound):
            task_service.act(self.boss, self.secret.pk, "approve")

    def test_owner_reads_but_never_changes_an_owner_can_read_task(self) -> None:
        with self.assertRaises(TaskForbidden):
            task_service.act(self.boss, self.readable.pk, "approve")
        with self.assertRaises(TaskForbidden):
            task_service.edit(self.boss, self.readable.pk, {"title": "Mine now"})
        with self.assertRaises(TaskForbidden):
            task_service.delete(self.boss, self.readable.pk)

    def test_member_sees_their_tasks_and_own_personal_only(self) -> None:
        self.assertEqual(set(self.ids(self.asha, status="all")), {self.job.pk, self.secret.pk, self.readable.pk})
        self.assertEqual(set(self.ids(self.karan_a, status="all")), {self.karans.pk})
        self.assertIsNone(task_service.get_task(self.karan_a, self.secret.pk))

    def test_scope_filter(self) -> None:
        self.assertEqual(set(self.ids(self.asha, scope="assigned")), {self.job.pk})
        self.assertEqual(set(self.ids(self.asha, scope="personal")), {self.secret.pk, self.readable.pk})
        with self.assertRaises(TaskRefused):
            self.ids(self.asha, scope="mine")

    def test_legacy_paths_never_show_a_personal_task(self) -> None:
        self.as_device(self.token)
        self.assertEqual([t["id"] for t in self.client.get(TASKS_URL).json()], [self.job.pk])
        for pk in (self.secret.pk, self.readable.pk):
            self.assertEqual(self.client.get(task_url(pk)).status_code, status.HTTP_404_NOT_FOUND)
            response = self.client.post(f"{task_url(pk)}action/", {"action": "done"}, format="json")
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.as_owner()
        self.assertEqual([t["id"] for t in self.client.get(f"{TASKS_URL}?status=all").json()], [self.job.pk])
        self.assertEqual(self.client.get(task_url(self.readable.pk)).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(task_service.list_tasks(self.asha_pc, legacy=True)["results"], [self.job])

    def test_admin_chat_about_task_never_reaches_a_private_one(self) -> None:
        self.as_owner()
        response = self.client.post(f"{MEMBERS_URL}{self.member.pk}/message/",
                                    {"title": "About", "body": "?", "about_task": self.secret.pk}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.json(), {"about_task": ["That task wasn't found."]})
        self.as_device(self.token)
        with self.captureOnCommitCallbacks(execute=True):
            reply = self.client.post(MESSAGES_URL, {"body": "note to self", "about_task": self.secret.pk}, format="json")
        self.assertEqual(reply.status_code, status.HTTP_201_CREATED, reply.content)
        self.assertIsNone(reply.json()["about_task"])  # dropped: the line goes out as an ordinary reply

    def test_personal_done_makes_no_owner_feed_row_or_push(self) -> None:
        since = timezone.now() - timedelta(minutes=1)
        with mock.patch("z_devices.web_push.announce") as announce, self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.asha, self.readable.pk, "done")
            task_service.act(self.asha, self.secret.pk, "done")
        announce.assert_not_called()
        self.assertFalse(any(i["kind"] == "task" for i in feed(self.owner, since)["items"]))
        Task.objects.filter(pk=self.secret.pk).update(status="review")  # even a stray status never counts
        self.assertEqual(owner_needs_count(self.owner), 0)


# --- Order, paging, changed_since -----------------------------------------------------------------------------------


class ListOrderTests(ServiceCase):
    def make_at(self, title: str, minutes_ago: int, **kw: Any) -> Task:
        task = self.assigned(title=title, **kw)
        at = timezone.now() - timedelta(minutes=minutes_ago)
        Task.objects.filter(pk=task.pk).update(created_at=at, updated_at=at, status_changed_at=at)
        return task

    def test_newest_open_first_then_latest_done(self) -> None:
        old = self.make_at("old", 50, priority="high")
        new = self.make_at("new", 10)
        mid = self.make_at("mid", 30)
        done_early = self.make_at("done early", 40)
        done_late = self.make_at("done late", 45)
        now = timezone.now()
        Task.objects.filter(pk=done_early.pk).update(status="approved", status_changed_at=now - timedelta(minutes=20))
        Task.objects.filter(pk=done_late.pk).update(status="cancelled", status_changed_at=now - timedelta(minutes=5))
        Task.objects.filter(pk=old.pk).update(updated_at=now)  # activity doesn't reorder (TD8)
        self.assertEqual(self.ids(self.boss, status="all"), [new.pk, mid.pk, old.pk, done_late.pk, done_early.pk])
        self.assertEqual(self.ids(self.boss), [new.pk, mid.pk, old.pk])
        self.assertEqual(self.ids(self.boss, status="done"), [done_late.pk, done_early.pk])
        self.assertEqual(self.ids(self.boss, status="all", order="updated")[0], old.pk)

    def test_member_counts_their_own_done_part_as_done(self) -> None:
        team = self.make_at("team", 5, who={"member_ids": [self.member.pk, self.karan.pk]})
        solo = self.make_at("solo", 30)
        TaskPerson.objects.filter(task=team, member=self.member).update(done_at=timezone.now())
        self.assertEqual(self.ids(self.asha, status="all"), [solo.pk, team.pk])
        self.assertEqual(self.ids(self.karan_a, status="open"), [team.pk])  # Karan still has his part
        self.assertEqual(self.ids(self.boss, status="open"), [team.pk, solo.pk])

    def test_order_due_puts_no_due_last(self) -> None:
        none = self.make_at("none", 1)
        later = self.make_at("later", 2, due={"date": date(2027, 1, 5), "time": None})
        sooner = self.make_at("sooner", 3, due={"date": date(2027, 1, 2), "time": time(9, 0)})
        self.assertEqual(self.ids(self.boss, order="due"), [sooner.pk, later.pk, none.pk])
        with self.assertRaises(TaskRefused):
            self.ids(self.boss, order="priority")

    def test_cursor_pages(self) -> None:
        made = [self.make_at(f"t{i}", 10 - i) for i in range(5)]
        newest_first = [t.pk for t in reversed(made)]
        page = task_service.list_tasks(self.boss, limit=2)
        self.assertEqual([t.pk for t in page["results"]], newest_first[:2])
        seen = [t.pk for t in page["results"]]
        while page["next_cursor"]:
            page = task_service.list_tasks(self.boss, limit=2, cursor=page["next_cursor"])
            seen += [t.pk for t in page["results"]]
        self.assertEqual(seen, newest_first)
        self.assertIsInstance(page["server_time"], datetime)
        with self.assertRaises(TaskRefused):
            task_service.list_tasks(self.boss, cursor="nonsense!")
        self.assertEqual(len(task_service.list_tasks(self.boss, limit=10_000)["results"]), 5)

    def test_changed_since_returns_changes_and_tombstones(self) -> None:
        stale = self.make_at("stale", 60)
        gone = self.personal(title="Gone soon")
        mark = task_service.list_tasks(self.asha)["server_time"]
        fresh = self.assigned(title="fresh")
        task_service.delete(self.asha, gone.pk)
        got = self.ids(self.asha, status="all", changed_since=mark)
        self.assertIn(fresh.pk, got)
        self.assertIn(gone.pk, got)  # the tombstone
        self.assertNotIn(stale.pk, got)
        self.assertNotIn(gone.pk, self.ids(self.asha, status="all"))  # a plain load leaves it out
        # Saved in the same instant as the mark: still returned (>=, contract 9.4 T5).
        Task.objects.filter(pk=stale.pk).update(updated_at=mark)
        self.assertIn(stale.pk, self.ids(self.asha, status="all", changed_since=mark))


# --- Edit ------------------------------------------------------------------------------------------------------------


class EditTests(ServiceCase):
    def test_mode_is_applied_p2(self) -> None:
        team = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]})
        self.assertEqual(task_service.edit(self.boss, team.pk, {"mode": "any"}).mode, "any")
        solo = self.assigned()
        self.assertEqual(task_service.edit(self.boss, solo.pk, {"mode": "any"}).mode, "all")  # one person: always all

    def test_legacy_patch_still_ignores_mode(self) -> None:
        team = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]})
        self.as_owner()
        body = self.client.patch(task_url(team.pk), {"mode": "any", "title": "New words"}, format="json").json()
        self.assertEqual((body["mode"], body["title"]), ("all", "New words"))

    def test_legacy_patch_edited_note_keeps_its_order(self) -> None:
        task = self.assigned()
        self.as_owner()
        due = timezone.make_aware(datetime(2026, 12, 12, 16, 0))
        body = self.client.patch(task_url(task.pk), {"priority": "high", "due_at": due.isoformat(), "title": "T2"},
                                 format="json").json()
        self.assertEqual(body["activity"][-1]["note"], "title, due_at, priority")
        self.assertEqual((Task.objects.get(pk=task.pk).due_date, Task.objects.get(pk=task.pk).due_time),
                         (date(2026, 12, 12), time(16, 0)))

    def test_if_rev(self) -> None:
        task = self.assigned()
        with self.assertRaises(TaskConflict) as ctx:
            task_service.edit(self.boss, task.pk, {"title": "x"}, if_rev=task.rev + 5)
        self.assertEqual(ctx.exception.code, "conflict")
        self.assertEqual(Task.objects.get(pk=task.pk).title, "Send the GST invoice")
        edited = task_service.edit(self.boss, task.pk, {"title": "x"}, if_rev=task.rev)
        self.assertEqual((edited.title, edited.rev), ("x", task.rev + 1))

    def test_due_edit_writes_all_three(self) -> None:
        task = self.assigned()
        edited = task_service.edit(self.boss, task.pk, {"due": {"date": date(2027, 2, 1), "time": time(10, 30)}})
        self.assertEqual((edited.due_date, edited.due_time), (date(2027, 2, 1), time(10, 30)))
        self.assertEqual(timezone.localtime(edited.due_at).strftime("%Y-%m-%d %H:%M"), "2027-02-01 10:30")
        cleared = task_service.edit(self.boss, task.pk, {"due": None})
        self.assertEqual((cleared.due_at, cleared.due_date, cleared.due_time), (None, None, None))

    def test_who_may_edit(self) -> None:
        job = self.assigned()
        with self.assertRaises(TaskForbidden):
            task_service.edit(self.asha, job.pk, {"title": "mine"})
        own = self.personal()
        with self.assertRaises(TaskNotFound):  # private: not found for the owner at all
            task_service.edit(self.boss, own.pk, {"title": "x"})
        with self.assertRaises(TaskNotFound):
            task_service.edit(self.karan_a, own.pk, {"title": "x"})

    def test_member_edits_their_personal_task(self) -> None:
        own = self.personal(checklist=["a", "b"])
        before = own.client_updated_at
        with clock(timezone.now() + timedelta(seconds=5)):
            edited = task_service.edit(self.asha, own.pk, {
                "title": "Call the bank today", "due": {"date": date(2027, 1, 1), "time": None},
                "checklist": [{"title": "a", "done": True}, {"title": "b"}, {"title": "c"}],
            })
        self.assertEqual(edited.title, "Call the bank today")
        self.assertEqual(edited.status, "progress")  # a ticked step; never done by an edit
        self.assertEqual([s.title for s in edited.steps.all()], ["a", "b", "c"])
        self.assertGreater(edited.client_updated_at, before)
        with self.assertRaises(TaskRefused):
            task_service.edit(self.asha, own.pk, {"repeat": "day"})


# --- Actions ---------------------------------------------------------------------------------------------------------


class PersonalActionTests(ServiceCase):
    def test_tick_progress_then_last_tick_is_an_undoable_done(self) -> None:
        own = self.personal(checklist=["a", "b"])
        a, b = list(own.steps.all())
        t = task_service.act(self.asha, own.pk, "tick", step_id=a.pk)
        self.assertEqual(t.status, "progress")
        t = task_service.act(self.asha, own.pk, "tick", step_id=b.pk)
        self.assertEqual(t.status, "done")
        row = TaskActivity.objects.get(task=own, action="done")
        self.assertEqual(row.undo_until, row.at + UNDO_WINDOW)
        t = task_service.act(self.asha, own.pk, "undo")
        self.assertEqual(t.status, "progress")
        self.assertFalse(TaskStep.objects.get(pk=b.pk).done)
        self.assertTrue(TaskStep.objects.get(pk=a.pk).done)

    def test_done_then_reopen_inside_the_window_then_locked(self) -> None:
        own = self.personal()
        t = task_service.act(self.asha_pc, own.pk, "done")  # from the PC: same member, same undo
        self.assertEqual(t.status, "done")
        t = task_service.act(self.asha, own.pk, "reopen")
        self.assertEqual(t.status, "todo")
        task_service.act(self.asha, own.pk, "done")
        with clock(timezone.now() + UNDO_WINDOW + timedelta(seconds=1)):
            with self.assertRaises(TaskRefused):
                task_service.act(self.asha, own.pk, "reopen")
            with self.assertRaises(UndoRefused) as ctx:
                task_service.act(self.asha, own.pk, "undo")
        self.assertEqual(ctx.exception.code, "undo_locked")
        self.assertEqual(Task.objects.get(pk=own.pk).status, "done")

    def test_untick_after_done_only_inside_the_window(self) -> None:
        own = self.personal(checklist=["a"])
        (a,) = list(own.steps.all())
        task_service.act(self.asha, own.pk, "tick", step_id=a.pk)
        with clock(timezone.now() + UNDO_WINDOW + timedelta(seconds=1)):
            with self.assertRaises(TaskRefused):
                task_service.act(self.asha, own.pk, "untick", step_id=a.pk)
        t = task_service.act(self.asha, own.pk, "untick", step_id=a.pk)
        self.assertEqual(t.status, "todo")

    def test_repeat_and_unknown_actions(self) -> None:
        own = self.personal(checklist=["a"])
        (a,) = list(own.steps.all())
        task_service.act(self.asha, own.pk, "tick", step_id=a.pk)
        rev = Task.objects.get(pk=own.pk).rev
        task_service.act(self.asha, own.pk, "tick", step_id=a.pk)  # outbox repeat: nothing changes
        task_service.act(self.asha, own.pk, "done")
        self.assertEqual(Task.objects.get(pk=own.pk).rev, rev)
        for action in ("start", "approve", "help"):
            with self.subTest(action=action), self.assertRaises(TaskRefused):
                task_service.act(self.asha, own.pk, action)
        with self.assertRaises(TaskRefused):
            task_service.act(self.asha, own.pk, "note")
        self.assertEqual(task_service.act(self.asha, own.pk, "note", note="Called, no answer").activity.last().action,
                         "note")

    def test_owner_and_others_can_not_act(self) -> None:
        own = self.personal()
        with self.assertRaises(TaskNotFound):
            task_service.act(self.karan_a, own.pk, "done")
        with self.assertRaises(TaskNotFound):
            task_service.act(self.boss, own.pk, "done")


class MemberActorOnAssignedTests(ServiceCase):
    def test_member_session_works_an_assigned_task_like_its_pc(self) -> None:
        job = self.assigned()
        t = task_service.act(self.asha, job.pk, "done")
        self.assertEqual(t.status, "review")
        self.assertEqual(TaskActivity.objects.get(task=job, action="done").member_id, self.member.pk)
        t = task_service.act(self.asha_pc, job.pk, "undo")  # the same person from the PC
        self.assertNotEqual(t.status, "review")
        with self.assertRaises(TaskRefused):
            task_service.act(self.asha, job.pk, "approve")
        with self.assertRaises(TaskNotFound):
            task_service.act(self.karan_a, job.pk, "done")

    def test_unlinked_pc_sees_nothing(self) -> None:
        job = self.assigned()
        device = Device.objects.get(member=self.member)
        device.member = None
        nobody = Actor.for_device(device)
        self.assertEqual(task_service.list_tasks(nobody)["results"], [])
        self.assertEqual(task_service.list_tasks(nobody, legacy=True)["results"], [])
        self.assertIsNone(task_service.get_task(nobody, job.pk, legacy=True))
        with self.assertRaises(TaskForbidden):
            task_service.create(nobody, title="t", who={"me": True})


class DeleteTests(ServiceCase):
    def test_member_deletes_own_personal_task(self) -> None:
        own = self.personal(checklist=["a"], due={"date": date(2027, 1, 1), "time": None})
        task_service.delete(self.asha, own.pk)
        row = Task.objects.get(pk=own.pk)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual((row.title, row.note, row.due_at, row.due_date), ("", "", None, None))
        self.assertFalse(TaskStep.objects.filter(task=row).exists())
        with self.assertRaises(TaskNotFound):
            task_service.delete(self.asha, own.pk)

    def test_assigned_is_cancelled_not_deleted(self) -> None:
        job = self.assigned()
        with self.assertRaises(TaskForbidden) as ctx:
            task_service.delete(self.boss, job.pk)
        self.assertEqual(ctx.exception.detail, "Cancel it instead.")
        with self.assertRaises(TaskForbidden):
            task_service.delete(self.asha, job.pk)


# --- Due helpers -----------------------------------------------------------------------------------------------------


class DueTests(ServiceCase):
    def test_derive_reads_midnight_and_2359_as_no_time(self) -> None:
        tz = timezone.get_current_timezone()
        for hm, expected in (((0, 0), None), ((23, 59), None), ((16, 5), time(16, 5))):
            at = timezone.make_aware(datetime(2026, 12, 12, *hm), tz)
            self.assertEqual(task_due.derive(at), (date(2026, 12, 12), expected))

    def test_older_writer_changed_due_at_wins_x19(self) -> None:
        task = self.assigned(due={"date": date(2026, 12, 12), "time": time(16, 0)})
        moved = timezone.make_aware(datetime(2026, 12, 20, 11, 15))
        Task.objects.filter(pk=task.pk).update(due_at=moved)  # a v1.6 process in the deploy window
        task.refresh_from_db()
        self.assertEqual(task_service.due_json(task), {"date": "2026-12-20", "time": "11:15"})

    def test_legacy_move_due_writes_the_pair(self) -> None:
        task = self.assigned()
        moved = timezone.make_aware(datetime(2026, 12, 20, 0, 0))
        self.owner_act(task.pk, "move_due", due_at=moved.isoformat())
        task.refresh_from_db()
        self.assertEqual((task.due_date, task.due_time), (date(2026, 12, 20), None))


# --- rev (F-16) -----------------------------------------------------------------------------------------------------


class RevTests(ServiceCase):
    """Every action that changes the Task JSON moves `rev` up (chat lines excepted, contract 4.1)."""

    IGNORE = {"rev", "updated_at", "chat", "talk_count"}

    def snap(self, task_id: int) -> tuple[int, list[Any]]:
        out = []
        for device in (None, *Device.objects.filter(member__isnull=False)):
            if device is None:
                task = task_service.get_task(self.boss, task_id)
            else:
                task = task_service.get_task(Actor.for_device(device), task_id, legacy=True)
            if task is None:
                out.append(None)
                continue
            data = TaskSerializer(task, context=task_context(None, device, [task])).data
            if data.get("my_undo"):
                data["my_undo"] = {**data["my_undo"], "seconds_left": None}
            out.append({k: v for k, v in data.items() if k not in self.IGNORE})
        return Task.objects.get(pk=task_id).rev, out

    def run_step(self, task_id: int, fn: Any) -> None:
        rev0, json0 = self.snap(task_id)
        with self.captureOnCommitCallbacks(execute=True):
            fn()
        rev1, json1 = self.snap(task_id)
        if json1 != json0:
            self.assertGreater(rev1, rev0, fn)
        self.assertGreaterEqual(rev1, rev0)

    def test_every_action_moves_rev_when_the_json_changes(self) -> None:
        team = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]},
                             checklist=[{"title": "a", "owner_id": self.member.pk}, {"title": "b"}])
        pid = team.pk
        a, b = [s.pk for s in team.steps.all()]
        asha, karan = self.asha_pc, Actor.for_device(Device.objects.get(member=self.karan))
        steps = [
            lambda: task_service.act(asha, pid, "seen", legacy=True),
            lambda: task_service.act(karan, pid, "accept", legacy=True),
            lambda: task_service.act(asha, pid, "start", legacy=True),
            lambda: task_service.act(asha, pid, "note", legacy=True, note="On it"),
            lambda: task_service.act(asha, pid, "tick", legacy=True, step_id=a),
            lambda: task_service.act(asha, pid, "untick", legacy=True, step_id=a),
            lambda: task_service.act(karan, pid, "help", legacy=True, note="Which bank?"),
            lambda: task_service.act(self.boss, pid, "reply", legacy=True, note="HDFC"),
            lambda: task_service.act(karan, pid, "cantdo", legacy=True, note="Away"),
            lambda: task_service.act(self.boss, pid, "reassign", legacy=True, member_id=self.emily.pk,
                                     from_member_id=self.karan.pk),
            lambda: task_service.act(self.boss, pid, "nudge", legacy=True),
            lambda: task_service.act(self.boss, pid, "move_due", legacy=True, due_at=timezone.now() + timedelta(days=2)),
            lambda: task_service.edit(self.boss, pid, {"title": "New title", "mode": "any"}),
            lambda: task_service.act(asha, pid, "tick", legacy=True, step_id=a),
            lambda: task_service.act(asha, pid, "tick", legacy=True, step_id=b),
            lambda: task_service.act(asha, pid, "undo", legacy=True),
            lambda: task_service.act(asha, pid, "tick", legacy=True, step_id=b),
            lambda: task_service.act(self.boss, pid, "approve", legacy=True),
            lambda: task_service.act(self.boss, pid, "undo", legacy=True),
            lambda: task_service.act(self.boss, pid, "cancel", legacy=True),
            lambda: task_service.act(self.boss, pid, "restore", legacy=True),
            lambda: task_service.act(self.boss, pid, "reopen", legacy=True),
        ]
        for step in steps:
            self.run_step(pid, step)

    def test_any_mode_take_and_personal_actions(self) -> None:
        anyone = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]}, mode="any")
        self.run_step(anyone.pk, lambda: task_service.act(self.asha, anyone.pk, "start"))
        self.run_step(anyone.pk, lambda: task_service.act(self.asha, anyone.pk, "finish"))
        own = self.personal(checklist=["a"])
        (a,) = [s.pk for s in own.steps.all()]
        rev = Task.objects.get(pk=own.pk).rev
        for fn in (lambda: task_service.act(self.asha, own.pk, "tick", step_id=a),
                   lambda: task_service.act(self.asha, own.pk, "undo"),
                   lambda: task_service.act(self.asha, own.pk, "done"),
                   lambda: task_service.act(self.asha, own.pk, "reopen"),
                   lambda: task_service.edit(self.asha, own.pk, {"title": "Renamed"})):
            fn()
            now_rev = Task.objects.get(pk=own.pk).rev
            self.assertGreater(now_rev, rev)
            rev = now_rev

    def test_repeat_copy_without_due_bumps_its_rev(self) -> None:
        job = self.assigned(repeat="day")
        self.owner_act(job.pk, "approve")
        copy = Task.objects.get(repeat_of=job)
        self.assertIsNotNone(copy.next_on)
        self.assertEqual(copy.created_via, "repeat")
        self.assertGreater(copy.rev, 1)


# --- Review fixes (wave 2, lane be-tasks-d1d2) -------------------------------------------------------------------


LONG = "Plan " + "the quarterly vendor review " * 7  # > 120 characters once spaces are squeezed


class CardTitleTests(ServiceCase):
    """A 200-character task title never overflows its chat card's Message.title (120): PostgreSQL would refuse it."""

    def long_title(self, n: int = 200) -> str:
        return " ".join(LONG.split())[:n]

    def assert_card_fits(self, task: Task) -> Message:
        msg = Message.objects.get(pk=task.message_id)
        msg.full_clean()  # what PostgreSQL enforces and SQLite does not
        self.assertLessEqual(len(msg.title), 120)
        return msg

    def test_create_edit_and_repeat_copy_cut_the_card_title(self) -> None:
        title = self.long_title()
        task = self.assigned(title=title, repeat="day", due={"date": date(2027, 1, 4), "time": time(10, 0)})
        self.assertEqual(len(Task.objects.get(pk=task.pk).title), 200)  # the task keeps every character
        msg = self.assert_card_fits(task)
        self.assertTrue(msg.title.endswith("…"))
        self.assertTrue(title.startswith(msg.title[:-1]))
        edited = task_service.edit(self.boss, task.pk, {"title": self.long_title(180) + "!"})
        self.assertEqual(len(edited.title), 181)
        self.assert_card_fits(edited)
        task_service.act(self.asha, task.pk, "done")
        task_service.act(self.boss, task.pk, "approve")
        copy = Task.objects.get(repeat_of=task)
        self.assertEqual(copy.title, edited.title)
        self.assert_card_fits(copy)

    def test_short_titles_are_copied_as_they_are(self) -> None:
        exactly = "x" * 120
        task = self.assigned(title=exactly)
        self.assertEqual(Message.objects.get(pk=task.message_id).title, exactly)
        self.assertEqual(len(work_tasks.card_title("y" * 121)), 120)


class PersonalLockTests(ServiceCase):
    def test_a_locked_done_task_takes_no_tick_untick_or_step_note(self) -> None:
        own = self.personal(checklist=["a", "b"])
        a, b = list(own.steps.all())
        task_service.act(self.asha, own.pk, "done")  # done with step b still open
        later = timezone.now() + UNDO_WINDOW + timedelta(seconds=1)
        with clock(later):
            for action, extra in (("tick", {"step_id": b.pk}), ("note", {"step_id": b.pk, "note": "why"}),
                                  ("note", {"step_id": a.pk, "step_done": True, "note": "x"})):
                with self.subTest(action=action, extra=extra), self.assertRaises(TaskRefused) as ctx:
                    task_service.act(self.asha, own.pk, action, **extra)
                self.assertEqual(ctx.exception.message, "This task is done and locked.")
            # Asking for what a step already is stays a quiet no-op (an outbox may resend after the lock).
            self.assertEqual(task_service.act(self.asha, own.pk, "untick", step_id=b.pk).status, "done")
            with self.assertRaises(UndoRefused) as undo:
                task_service.act(self.asha, own.pk, "undo")
        self.assertEqual(undo.exception.detail, "This task is done and locked.")  # nobody to ask: no owner reopen
        self.assertEqual([s.done for s in TaskStep.objects.filter(task=own).order_by("position")], [False, False])
        self.assertEqual(Task.objects.get(pk=own.pk).status, "done")

    def test_inside_the_window_a_done_task_may_still_be_ticked(self) -> None:
        own = self.personal(checklist=["a", "b"])
        _, b = list(own.steps.all())
        task_service.act(self.asha, own.pk, "done")
        self.assertEqual(task_service.act(self.asha, own.pk, "tick", step_id=b.pk).status, "done")
        self.assertTrue(TaskStep.objects.get(pk=b.pk).done)


class DueHealTests(ServiceCase):
    """X-19: a pair left stale by an older writer is saved again (re-derived from due_at) on the next v1.7 write."""

    def moved_by_old_writer(self, task: Task) -> datetime:
        moved = timezone.make_aware(datetime(2026, 12, 20, 11, 15))
        Task.objects.filter(pk=task.pk).update(due_at=moved)  # a v1.6 process: due_at alone
        return moved

    def pair(self, task: Task) -> tuple[Any, Any]:
        row = Task.objects.get(pk=task.pk)
        return row.due_date, row.due_time

    def test_owner_edit_saves_the_re_derived_pair(self) -> None:
        task = self.assigned(due={"date": date(2026, 12, 12), "time": time(16, 0)})
        moved = self.moved_by_old_writer(task)
        task_service.edit(self.boss, task.pk, {"title": "Other words"})
        self.assertEqual(self.pair(task), (date(2026, 12, 20), time(11, 15)))
        self.assertEqual(Task.objects.get(pk=task.pk).due_at, moved)  # due_at itself never changes

    def test_member_action_and_personal_writes_heal_too(self) -> None:
        job = self.assigned(due={"date": date(2026, 12, 12), "time": None})
        self.moved_by_old_writer(job)
        task_service.act(self.asha, job.pk, "start")
        self.assertEqual(self.pair(job), (date(2026, 12, 20), time(11, 15)))
        own = self.personal(due={"date": date(2026, 12, 12), "time": None})
        self.moved_by_old_writer(own)
        task_service.act(self.asha, own.pk, "note", note="on it")
        self.assertEqual(self.pair(own), (date(2026, 12, 20), time(11, 15)))
        own2 = self.personal(title="Second", due={"date": date(2026, 12, 12), "time": None})
        self.moved_by_old_writer(own2)
        task_service.edit(self.asha, own2.pk, {"note": "more"})
        self.assertEqual(self.pair(own2), (date(2026, 12, 20), time(11, 15)))

    def test_cleared_due_at_clears_the_pair_and_a_partial_save_leaves_it(self) -> None:
        task = self.assigned(due={"date": date(2026, 12, 12), "time": time(16, 0)})
        Task.objects.filter(pk=task.pk).update(due_at=None)
        row = Task.objects.get(pk=task.pk)
        row.save(update_fields=["note"])  # a save that doesn't write due_at leaves the pair alone
        self.assertEqual(self.pair(task), (date(2026, 12, 12), time(16, 0)))
        row.save()
        self.assertEqual(self.pair(task), (None, None))

    def test_heal_is_a_no_op_on_a_consistent_or_already_derived_pair(self) -> None:
        task = self.assigned(due={"date": date(2026, 12, 12), "time": time(16, 0)})
        self.assertFalse(task_due.heal(Task.objects.get(pk=task.pk)))
        midnight = timezone.make_aware(datetime(2026, 12, 20, 0, 0))
        probe = Task(owner=self.owner)
        task_due.set_due_at(probe, midnight)  # legacy writer: 00:00 never composes back, still "healed"
        self.assertFalse(task_due.heal(probe))
        self.assertEqual((probe.due_at, probe.due_date, probe.due_time), (midnight, date(2026, 12, 20), None))


class EditFixTests(ServiceCase):
    def test_personal_checklist_edit_moves_status_through_move(self) -> None:
        own = self.personal(checklist=["a"])
        before = Task.objects.get(pk=own.pk).status_changed_at
        with clock(timezone.now() + timedelta(seconds=30)):
            edited = task_service.edit(self.asha, own.pk, {"checklist": [{"title": "a", "done": True}]})
        self.assertEqual(edited.status, "progress")
        self.assertGreater(edited.status_changed_at, before)
        self.assertEqual(edited.status_changed_by, "member")

    def test_personal_edit_errors_name_the_right_field(self) -> None:
        own = self.personal()
        for body, field in (({"mode": ""}, "mode"), ({"mode": "any"}, "mode"), ({"repeat": "day"}, "repeat")):
            with self.subTest(body=body), self.assertRaises(TaskRefused) as ctx:
                task_service.edit(self.asha, own.pk, body)
            self.assertEqual(ctx.exception.field, field)

    def test_checklist_shape_is_checked(self) -> None:
        for checklist in ("a, b", [{"x": 1}], [{"title": 5}], [{"title": "a", "owner_id": "3"}],
                          [{"title": "a", "id": True}], [{"title": "a", "done": "yes"}], [7]):
            with self.subTest(checklist=checklist), self.assertRaises(TaskRefused) as ctx:
                task_service.create(self.boss, title="t", who={"member_ids": [self.member.pk]}, checklist=checklist)
            self.assertEqual(ctx.exception.field, "checklist")
        task = self.assigned(checklist=["plain", {"title": "dict", "owner_id": self.member.pk, "done": False}])
        self.assertEqual([s.title for s in task.steps.all()], ["plain", "dict"])


class ModeSwitchTests(ServiceCase):
    """P2 mode edit: all -> any is refused once work began that a take would erase."""

    def team(self) -> Task:
        return self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]},
                             checklist=[{"title": "a"}, {"title": "b"}])

    def test_two_people_working_blocks_the_switch_to_any(self) -> None:
        task = self.team()
        task_service.act(self.asha, task.pk, "start")
        task_service.act(self.karan_a, task.pk, "start")
        with self.assertRaises(TaskRefused) as ctx:
            task_service.edit(self.boss, task.pk, {"mode": "any"})
        self.assertEqual(ctx.exception.field, "mode")
        self.assertEqual(Task.objects.get(pk=task.pk).mode, "all")
        self.assertEqual(TaskPerson.objects.filter(task=task).count(), 2)

    def test_ticks_by_two_people_count_as_work(self) -> None:
        task = self.team()
        a, b = list(task.steps.all())
        task_service.act(self.asha, task.pk, "tick", step_id=a.pk)
        TaskPerson.objects.filter(task=task).update(started_at=None)  # only the ticks say who worked
        TaskStep.objects.filter(pk=b.pk).update(done=True, done_by=self.karan)
        with self.assertRaises(TaskRefused):
            task_service.edit(self.boss, task.pk, {"mode": "any"})

    def test_a_finished_part_blocks_it_one_starter_does_not(self) -> None:
        task = self.team()
        task_service.act(self.asha, task.pk, "start")
        self.assertEqual(task_service.edit(self.boss, task.pk, {"mode": "any"}).mode, "any")
        task_service.edit(self.boss, task.pk, {"mode": "all"})  # back to all is always allowed
        task_service.act(self.karan_a, task.pk, "done")
        with self.assertRaises(TaskRefused):
            task_service.edit(self.boss, task.pk, {"mode": "any"})


class SyncAndRetryFixTests(ServiceCase):
    def test_tombstone_of_a_done_task_comes_with_the_default_status(self) -> None:
        own = self.personal()
        task_service.act(self.asha, own.pk, "done")
        mark = task_service.list_tasks(self.asha)["server_time"]
        task_service.delete(self.asha, own.pk)
        self.assertIn(own.pk, self.ids(self.asha, changed_since=mark))  # status=open by default
        self.assertIn(own.pk, self.ids(self.asha, status="done", changed_since=mark))
        self.assertNotIn(own.pk, self.ids(self.asha))

    def test_retry_after_delete_answers_the_tombstone(self) -> None:
        own = self.personal(client_id="todo-0009-zzzz")
        task_service.delete(self.asha, own.pk)
        again, created = task_service.create(self.asha, title="Call the bank", who={"me": True},
                                             client_id="todo-0009-zzzz")
        self.assertFalse(created)
        self.assertEqual(again.pk, own.pk)
        self.assertIsNotNone(again.deleted_at)
        self.assertIn("people", getattr(again, "_prefetched_objects_cache", {}))  # loaded with its details

    def test_member_session_records_the_via_it_is_given(self) -> None:
        phone = Actor.for_member(self.member, via="android")
        self.assertEqual(self.personal(phone).created_via, "android")
        self.assertEqual(self.personal(title="Web").created_via, "legacy")  # no via given: unchanged (lead question)


class LegacyViewErrorTests(ServiceCase):
    """The service's 404 / 403 on the legacy views are answers, never a 500."""

    def test_action_and_patch_map_not_found_and_forbidden(self) -> None:
        task = self.assigned()
        with mock.patch.object(task_service, "act", side_effect=TaskNotFound()):
            response = self.member_act(task.pk, "seen")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        with mock.patch.object(task_service, "act", side_effect=TaskForbidden("Nope.")):
            response = self.owner_act(task.pk, "nudge")
        self.assertEqual((response.status_code, response.json()), (status.HTTP_403_FORBIDDEN, {"detail": "Nope."}))
        self.as_owner()
        with mock.patch.object(task_service, "edit", side_effect=TaskNotFound()):
            response = self.client.patch(task_url(task.pk), {"title": "x"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class AboutTaskP3Tests(ServiceCase):
    def test_copy_to_chat_reaches_every_person_on_the_task(self) -> None:
        team = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]})
        self.as_owner()
        for member in (self.member, self.karan):
            with self.subTest(member=member.name), self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(f"{MEMBERS_URL}{member.pk}/message/",
                                            {"title": "About", "body": "see this", "about_task": team.pk},
                                            format="json")
            self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        response = self.client.post(f"{MEMBERS_URL}{self.emily.pk}/message/",
                                    {"title": "About", "body": "x", "about_task": team.pk}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)  # not on the task


class SourceNoteBD9Tests(ServiceCase):
    """v1.9 BD9 (specs/v19.md §3.4): `source: {"kind": "note", "id"}` = Make task from a note. The caller must be in
    the note's audience (z_notes.access), the note live and not a Secret card; else 400 on `source`."""

    def note(self, **kw: Any) -> Any:
        from z_notes.models import Note

        values = {"owner": self.owner, "kind": "text", "title": "Site plan", "created_by_kind": "owner",
                  "created_via": "dashboard"}
        values.update(kw)
        return Note.objects.create(**values)

    def test_a_note_in_the_audience_is_the_source(self) -> None:
        mine = self.note()
        task = self.assigned(source={"kind": "note", "id": mine.pk})
        self.assertEqual((task.source_kind, task.source_id), ("note", mine.pk))
        self.assertEqual(task_service.source_json(task), {"kind": "note", "id": mine.pk, "url": ""})
        team = self.note(share_mode="team")
        own = self.personal(self.asha_pc, source={"kind": "note", "id": team.pk})
        self.assertEqual(own.source_kind, "note")

    def test_outside_the_audience_deleted_secret_or_another_company_is_400(self) -> None:
        from z_apps._testing import make_company

        other = make_company("elsewhere")
        from z_notes.models import Note

        private_owner = self.note()
        deleted = self.note(share_mode="team", deleted_at=timezone.now())
        secret = self.note(kind="secret", share_mode="team")
        foreign = Note.objects.create(owner=other.owner, kind="text", title="x", created_by_kind="owner",
                                      created_via="dashboard", share_mode="team")
        for actor, note_id in ((self.asha, private_owner.pk), (self.asha, deleted.pk), (self.asha, secret.pk),
                               (self.boss, secret.pk), (self.boss, foreign.pk), (self.asha, foreign.pk),
                               (self.asha, "7"), (self.asha, True), (self.asha, None)):
            with self.subTest(actor=actor, note=note_id), self.assertRaises(TaskRefused) as ctx:
                task_service.create(actor, title="From a note", who={"me": True} if not actor.is_owner else
                                    {"member_ids": [self.member.pk]}, source={"kind": "note", "id": note_id})
            self.assertEqual(ctx.exception.field, "source")

    def test_a_named_share_and_a_pc_without_a_member(self) -> None:
        from z_notes.models import NoteShare

        named = self.note(share_mode="people")
        NoteShare.objects.create(note=named, member=self.member)
        self.assertEqual(self.personal(self.asha, source={"kind": "note", "id": named.pk}).source_id, named.pk)
        with self.assertRaises(TaskRefused):
            self.personal(self.karan_a, source={"kind": "note", "id": named.pk})
        bare = Device.objects.filter(owner=self.owner, member__isnull=True).first()
        if bare is None:
            bare = Device.objects.create(owner=self.owner, hostname="BARE-PC")
        self.assertFalse(task_service._can_see_note(Actor.for_device(bare), named.pk))
