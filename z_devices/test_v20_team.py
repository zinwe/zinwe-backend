"""
v2.0 Business app owner reads (specs/v20.md V3, V4) and two lane rows:
- V3 `GET /api/devices/approvals/` (+ the core §5.5 `only_if_pending` decision it relies on);
- V4 `GET /api/devices/members/<id>/day/` and `GET /api/devices/activity/`;
- DECISIONS L83(3): an owner undo still works on the old v1.4 route `POST /api/devices/tasks/<id>/action/`;
- DECISIONS L85(4): a Drive file registered for a task that went private before the attach -> 400 `wrong_target`.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from z_apps._testing import make_company, make_device
from z_auth.models import Plan
from z_chat.models import ChatFile
from z_live import switch
from z_live.models import LiveEvent

from . import services, task_service, work_tasks
from .models import Device, DeviceEvent, Member, Task, TaskActivity, WorkLog
from .team_day import decode_cursor, encode_cursor
from .work_time import work_zone

APPROVALS = "/api/devices/approvals/"
ACTIVITY = "/api/devices/activity/"


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class _Case(TestCase):
    def setUp(self) -> None:
        from django.core.cache import cache

        cache.clear()
        switch.clear_cache()
        self.c = make_company("acme")
        self.other = make_company("other")
        self.owner, self.karan = self.c.owner, self.c.member
        self.pc = Device.objects.get(owner=self.owner, member=self.karan)
        self.bare = Device.objects.get(owner=self.owner, member__isnull=True)
        self.priya = Member.objects.create(owner=self.owner, name="Priya Nair", email="priya@acme.in")
        self.priya_pc, _ = make_device(self.owner, self.priya, "DESIGN-PC-01")
        self.api = APIClient()

    def get(self, path: str, token: str | None = None, **params: Any) -> Any:
        return self.api.get(path, params, HTTP_AUTHORIZATION=f"Token {token or self.c.owner_token}")

    def ok(self, r: Any) -> dict[str, Any]:
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def log(self, device: Device, state: str, minutes_ago: float, **extra: Any) -> WorkLog:
        return WorkLog.objects.create(owner=device.owner, device=device, member=device.member, state=state,
                                      at=timezone.now() - timedelta(minutes=minutes_ago), **extra)


# --- V3 ---------------------------------------------------------------------------------------------------------------


class ApprovalsTests(_Case):
    def test_lists_order_and_same_request(self) -> None:
        older = self.log(self.priya_pc, "on_break", 30, reason="Tea", approval="pending")
        newer = self.log(self.pc, "on_break", 10, reason="Lunch", note="back by 2", approval="pending")
        twin = self.log(self.pc, "on_break", 8, approval="")  # logged without asking while `newer` waited (F-02)
        anon = self.log(self.bare, "ended", 5, approval="pending")
        answered = self.log(self.priya_pc, "ended", 60, approval="approved", decided_at=timezone.now())
        self.log(self.pc, "working", 3)  # not a request
        data = self.ok(self.get(APPROVALS))
        self.assertEqual(list(data), ["server_time", "pending", "answered_today"])
        self.assertEqual([r["id"] for r in data["pending"]], [anon.pk, newer.pk, older.pk])
        row = data["pending"][1]
        self.assertEqual(row, {
            "id": newer.pk, "type": "break",
            "member": {"id": self.karan.pk, "name": self.karan.name, "picture_url": None},
            "pc": {"id": self.pc.pk, "name": self.pc.hostname}, "at": row["at"], "reason": "Lunch",
            "note": "back by 2", "state": "pending", "decided_at": None, "decision_note": "",
            "same_request_ids": [twin.pk]})
        self.assertEqual(data["pending"][0]["member"], {"id": None, "name": self.bare.hostname, "picture_url": None})
        self.assertEqual(data["pending"][0]["type"], "logout")
        self.assertEqual([(r["id"], r["state"]) for r in data["answered_today"]], [(answered.pk, "approved")])

    def test_the_plan_history_window(self) -> None:
        Plan.objects.filter(code="businesses").update(history_days=7)
        self.log(self.pc, "on_break", 60 * 24 * 10, approval="pending")
        kept = self.log(self.pc, "on_break", 60, approval="pending")
        self.assertEqual([r["id"] for r in self.ok(self.get(APPROVALS))["pending"]], [kept.pk])

    def test_decide_with_only_if_pending_and_the_events(self) -> None:
        ask = self.log(self.pc, "on_break", 10, approval="pending")
        twin = self.log(self.pc, "on_break", 8, approval="")
        LiveEvent.objects.all().delete()
        path = f"/api/devices/work-log/{ask.pk}/decision/"
        r = self.api.post(path, {"decision": "approved", "only_if_pending": True}, format="json",
                          HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        self.assertEqual(r.status_code, 200, r.content)
        twin.refresh_from_db()
        self.assertEqual(twin.approval, "approved")  # settled together, as `same_request_ids` said
        types = sorted((e.type, e.recipient) for e in LiveEvent.objects.filter(type__in=["feed.changed",
                                                                                          "work.changed"]))
        self.assertEqual(types, [("feed.changed", f"o{self.owner.pk}"), ("work.changed", f"m{self.karan.pk}")])
        r = self.api.post(path, {"decision": "denied", "only_if_pending": True}, format="json",
                          HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        self.assertEqual((r.status_code, r.json()["code"], r.json()["approval"]), (409, "already_decided", "approved"))
        self.assertEqual(self.ok(self.get(APPROVALS))["pending"], [])

    def test_a_rollback_drops_both_events(self) -> None:
        ask = self.log(self.pc, "on_break", 10, approval="pending")
        LiveEvent.objects.all().delete()
        try:
            with transaction.atomic():
                services.decide_break(self.owner, ask, "approved")
                self.assertEqual(LiveEvent.objects.filter(type__in=["feed.changed", "work.changed"]).count(), 2)
                raise RuntimeError("roll back")
        except RuntimeError:
            pass
        self.assertFalse(LiveEvent.objects.filter(type__in=["feed.changed", "work.changed"]).exists())

    def test_only_the_owners_team_and_only_the_owner_token(self) -> None:
        theirs = WorkLog.objects.create(owner=self.other.owner, device=Device.objects.get(member=self.other.member),
                                        member=self.other.member, state="on_break", approval="pending",
                                        at=timezone.now())
        self.assertEqual(self.ok(self.get(APPROVALS))["pending"], [])
        r = self.api.post(f"/api/devices/work-log/{theirs.pk}/decision/", {"decision": "approved"}, format="json",
                          HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        self.assertEqual(r.status_code, 404)
        r = self.api.get(APPROVALS, HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
        self.assertIn(r.status_code, (401, 403))
        r = self.api.get(APPROVALS, HTTP_AUTHORIZATION=f"Device {self.c.device_token}")
        self.assertIn(r.status_code, (401, 403))


# --- V4 · activity ------------------------------------------------------------------------------------------------------


class ActivityTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        now = timezone.now()
        self.w1 = self.log(self.pc, "working", 50)
        self.w2 = self.log(self.pc, "on_break", 40, reason="Lunch", approval="approved",
                           decided_at=now - timedelta(minutes=35))
        self.w3 = self.log(self.pc, "working", 30, previous_state="on_break")
        self.task = work_tasks.create_task(self.owner, self.karan, "BluePeak banner set")
        work_tasks.act_as_member(self.karan, self.task, "done")
        self.personal = Task.objects.create(owner=self.owner, member=self.karan, title="My secret plan",
                                            kind="personal", visibility="owner_can_read", status="todo",
                                            created_by="member", created_by_member=self.karan)
        TaskActivity.objects.create(task=self.personal, by="member", member=self.karan, action="done")
        self.alert = DeviceEvent.objects.create(device=self.pc, client_id=uuid.uuid4(), type="usb.blocked",
                                                severity="warning", data={}, occurred_at=now - timedelta(minutes=20))

    def test_each_kind_newest_first(self) -> None:
        data = self.ok(self.get(ACTIVITY))
        self.assertEqual(list(data), ["results", "next_before", "server_time"])
        kinds = [r["kind"] for r in data["results"]]
        self.assertEqual(set(kinds), {"work", "approval", "task", "alert"})
        ats = [r["at"] for r in data["results"]]
        self.assertEqual(ats, sorted(ats, reverse=True))
        by_id = {r["id"]: r for r in data["results"]}
        self.assertEqual(by_id[f"work-{self.w2.pk}"]["title"], "Karan took a break")
        self.assertEqual(by_id[f"work-{self.w2.pk}"]["body"], "Lunch")
        self.assertEqual(by_id[f"work-{self.w3.pk}"]["title"], "Karan is back from a break")
        self.assertEqual(by_id[f"approval-{self.w2.pk}"]["title"], "You approved Karan's break")
        self.assertEqual(by_id[f"alert-{self.alert.pk}"]["severity"], "warning")
        self.assertEqual(by_id[f"alert-{self.alert.pk}"]["link"], "/app/alerts")
        done = [r for r in data["results"] if r["kind"] == "task" and r["title"] == "Karan Acme finished a task"]
        self.assertEqual([r["body"] for r in done], ["BluePeak banner set"])
        self.assertIsNone(data["next_before"])
        self.assertNotIn("My secret plan", str(data))  # personal tasks are never in the feed

    def test_an_undone_done_is_left_out(self) -> None:
        TaskActivity.objects.filter(task=self.task, action="done").update(undone_at=timezone.now())
        titles = [r["title"] for r in self.ok(self.get(ACTIVITY, kinds="task"))["results"]]
        self.assertNotIn("Karan Acme finished a task", titles)

    def test_member_and_kinds_filters(self) -> None:
        self.log(self.priya_pc, "working", 5)
        data = self.ok(self.get(ACTIVITY, member=self.priya.pk))
        self.assertEqual([r["member"]["id"] for r in data["results"]], [self.priya.pk])
        data = self.ok(self.get(ACTIVITY, kinds="alert,approval"))
        self.assertEqual({r["kind"] for r in data["results"]}, {"alert", "approval"})
        self.assertEqual(self.get(ACTIVITY, kinds="chat").status_code, 400)
        self.assertEqual(self.get(ACTIVITY, member=self.other.member.pk).status_code, 404)
        self.assertEqual(self.get(ACTIVITY, before="garbage").status_code, 400)

    def test_keyset_paging_is_stable_under_inserts(self) -> None:
        first = self.ok(self.get(ACTIVITY, limit=2))
        self.assertEqual(len(first["results"]), 2)
        self.assertIsNotNone(first["next_before"])
        self.log(self.pc, "ended", 0)  # a new row at the top never shifts the next page
        seen = [r["id"] for r in first["results"]]
        cursor = first["next_before"]
        while cursor:
            page = self.ok(self.get(ACTIVITY, limit=2, before=cursor))
            seen += [r["id"] for r in page["results"]]
            cursor = page["next_before"]
        everything = [r["id"] for r in self.ok(self.get(ACTIVITY, limit=100))["results"]][1:]  # minus the new row
        self.assertEqual(seen, everything)
        self.assertEqual(len(seen), len(set(seen)))

    def test_the_history_cut(self) -> None:
        Plan.objects.filter(code="businesses").update(history_days=1)
        old = self.log(self.pc, "working", 60 * 24 * 3)
        ids = [r["id"] for r in self.ok(self.get(ACTIVITY, limit=100))["results"]]
        self.assertNotIn(f"work-{old.pk}", ids)

    def test_cursor_round_trip(self) -> None:
        at = timezone.now()
        self.assertEqual(decode_cursor(encode_cursor(at, "task", 12)), (at, "task", 12))


# --- V4 · one member's day ----------------------------------------------------------------------------------------------


class MemberDayTests(_Case):
    def path(self, member: Member) -> str:
        return f"/api/devices/members/{member.pk}/day/"

    def test_shape_numbers_and_bar(self) -> None:
        now = timezone.now()
        Device.objects.filter(pk=self.pc.pk).update(last_seen_at=now, work_state="working", work_updated_at=now,
                                                    work_since=now - timedelta(minutes=30), worked_seconds=600)
        start = self.log(self.pc, "working", 50)
        self.log(self.pc, "on_break", 40)
        self.log(self.pc, "working", 30, previous_state="on_break")
        if timezone.localdate(start.at, work_zone(self.owner)) != timezone.localdate(now, work_zone(self.owner)):
            self.skipTest("too close to midnight in the work zone")
        data = self.ok(self.get(self.path(self.karan)))
        self.assertEqual(list(data), ["date", "server_time", "member", "state", "since", "pc", "numbers", "bar",
                                      "timeline", "timeline_truncated", "timeline_before"])
        self.assertEqual(data["state"], "working")
        self.assertEqual(data["pc"]["id"], self.pc.pk)
        totals = services.work_day_totals(self.owner, timezone.localdate(now, work_zone(self.owner)), self.karan.pk)
        mine = totals["totals"]
        self.assertEqual((data["numbers"]["break_seconds"], data["numbers"]["breaks"]),
                         (sum(t["break_seconds"] for t in mine), sum(t["breaks"] for t in mine)))
        self.assertEqual(list(data["numbers"]), ["worked_seconds", "break_seconds", "breaks", "tasks_done",
                                                 "tasks_open", "alerts"])
        self.assertEqual([b["state"] for b in data["bar"]], ["working", "on_break", "working"])
        self.assertIsNone(data["bar"][-1]["to"])
        self.assertEqual([t["kind"] for t in data["timeline"]], ["work", "work", "work"])  # oldest first
        ats = [t["at"] for t in data["timeline"]]
        self.assertEqual(ats, sorted(ats))

    def test_date_rules_and_privacy(self) -> None:
        Plan.objects.filter(code="businesses").update(history_days=7)
        old = (timezone.localdate() - timedelta(days=30)).isoformat()
        r = self.get(self.path(self.karan), date=old)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json(), {"date": ["That day is older than your plan keeps."]})
        self.assertEqual(self.get(self.path(self.other.member)).status_code, 404)
        r = self.api.get(self.path(self.karan), HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
        self.assertIn(r.status_code, (401, 403))

    def test_tasks_numbers(self) -> None:
        task = work_tasks.create_task(self.owner, self.karan, "One")
        work_tasks.create_task(self.owner, self.karan, "Two")
        work_tasks.act_as_member(self.karan, task, "done")
        numbers = self.ok(self.get(self.path(self.karan)))["numbers"]
        self.assertEqual((numbers["tasks_done"], numbers["tasks_open"]), (1, 1))


# --- L83(3), L85(4) ---------------------------------------------------------------------------------------------------


class LegacyOwnerUndoTests(_Case):
    def test_an_owner_undo_on_the_old_v14_route(self) -> None:
        task = work_tasks.create_task(self.owner, self.karan, "Check the deck")
        work_tasks.act_as_member(self.karan, task, "done")
        task.refresh_from_db()
        self.assertEqual(task.status, "review")
        path = f"/api/devices/tasks/{task.pk}/action/"
        auth = {"HTTP_AUTHORIZATION": f"Token {self.c.owner_token}"}
        r = self.api.post(path, {"action": "approve"}, format="json", **auth)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Task.objects.get(pk=task.pk).status, "approved")
        r = self.api.post(path, {"action": "undo"}, format="json", **auth)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Task.objects.get(pk=task.pk).status, "review")
        self.assertIsNotNone(TaskActivity.objects.get(task=task, action="approved").undone_at)
        # The old route answers the legacy Task JSON with the undo line (agents 1.4-1.6 read `activity`).
        self.assertEqual([a["action"] for a in r.json()["activity"]][-1], "undone")


class TaskAttachWentPrivateTests(_Case):
    def drive_file(self, task: Task) -> ChatFile:
        return ChatFile.objects.create(owner=self.owner, by_member=self.karan, name="plan.pdf", size=10,
                                       kind="document", holder="", store="drive", drive_state="ready",
                                       target_kind="task", target_id=task.pk)

    def test_a_task_that_went_private_refuses_a_drive_upload(self) -> None:
        task = Task.objects.create(owner=self.owner, member=self.karan, title="Mine", kind="personal",
                                   visibility="owner_can_read", status="todo", created_by="member",
                                   created_by_member=self.karan)
        f = self.drive_file(task)
        Task.objects.filter(pk=task.pk).update(visibility="private")
        actor = task_service.Actor.for_device(self.pc)
        from z_chat import files

        with self.assertRaises(files.FileBindError) as caught:
            task_service.attach(actor, task.pk, str(f.pk))
        self.assertEqual((caught.exception.code, caught.exception.status), ("wrong_target", 400))
        f.refresh_from_db()
        self.assertIsNone(f.attached_at)
        # While the owner can still read it, the same upload lands.
        Task.objects.filter(pk=task.pk).update(visibility="owner_can_read")
        task_service.attach(actor, task.pk, str(f.pk))
        f.refresh_from_db()
        self.assertEqual(f.task_id, task.pk)
