"""
Wave 17 review fixes on the v2.0 owner reads and task routes (be-v20a):

- finding 6: L85(4) over HTTP: `POST /api/tasks/<id>/attachments/` answers 400 `{code: wrong_target}`;
- finding 8: one answered item per decision (V3 `answered_today`, V4 activity), keyed by the lowest id;
- finding 9: V4 member day says when its timeline was cut (`timeline_truncated`);
- finding 12: the old Device task-chat route ignores `via` (V8: the Windows routes take none);
- finding 15: a PC re-enrolled to someone else: V4 never gives the new member the old member's alerts;
- finding 16: query ceilings on V3 approvals, V4 activity and V4 member day;
- finding 21: V3 lists nothing to approve on a plan without work hours.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any
from unittest import mock

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from z_apps._testing import make_company, make_device, make_session
from z_auth.models import Plan
from z_chat.models import ChatFile
from z_live import switch

from . import services, work_tasks
from .models import Device, DeviceEvent, Member, Message, Task, TaskActivity, WorkLog

APPROVALS = "/api/devices/approvals/"
ACTIVITY = "/api/devices/activity/"
APPROVALS_CEILING = 6  # measured 5 (auth, plan, the two lists, same-request rows)
ACTIVITY_CEILING = 7  # measured 6 (auth, plan, one query per kind)
MEMBER_DAY_CEILING = 16  # measured 15 (+ the activity feed inside it)


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class _Case(TestCase):
    def setUp(self) -> None:
        from django.core.cache import cache

        cache.clear()
        switch.clear_cache()
        self.c = make_company("acme")
        self.owner, self.karan = self.c.owner, self.c.member
        self.pc = Device.objects.get(owner=self.owner, member=self.karan)
        self.priya = Member.objects.create(owner=self.owner, name="Priya Nair", email="priya@acme.in")
        self.priya_pc, _ = make_device(self.owner, self.priya, "DESIGN-PC-01")
        self.api = APIClient()

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        r = self.api.get(path, params, HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def log(self, device: Device, state: str, minutes_ago: float, **extra: Any) -> WorkLog:
        return WorkLog.objects.create(owner=device.owner, device=device, member=device.member, state=state,
                                      at=timezone.now() - timedelta(minutes=minutes_ago), **extra)

    def alert(self, device: Device, minutes_ago: float = 0, severity: str = "critical") -> DeviceEvent:
        return DeviceEvent.objects.create(device=device, client_id=uuid.uuid4(), type="usb.connected",
                                          severity=severity, data={"label": "SanDisk"},
                                          occurred_at=timezone.now() - timedelta(minutes=minutes_ago))


# --- finding 8 ------------------------------------------------------------------------------------------------------


class OneItemPerDecisionTests(_Case):
    def test_answered_today_and_activity_show_one_item_per_decision(self) -> None:
        twin = self.log(self.pc, "on_break", 12, approval="")  # logged without asking while the ask waited (F-02)
        ask = self.log(self.pc, "on_break", 10, reason="Lunch", approval="pending")
        services.decide_break(self.owner, ask, "approved")
        twin.refresh_from_db()
        self.assertEqual(twin.approval, "approved")  # decide_break settles both rows
        answered = self.get(APPROVALS)["answered_today"]
        self.assertEqual([r["id"] for r in answered], [twin.pk])  # the lowest id stands for the decision
        self.assertEqual(answered[0]["same_request_ids"], [ask.pk])
        items = [i for i in self.get(ACTIVITY, kinds="approval")["results"]]
        self.assertEqual([i["id"] for i in items], [f"approval-{twin.pk}"])
        self.assertEqual(items[0]["title"], "You approved Karan's break")
        # A separate decision on another request is its own item.
        other = self.log(self.priya_pc, "ended", 5, approval="pending")
        services.decide_break(self.owner, other, "denied")
        self.assertEqual(len(self.get(APPROVALS)["answered_today"]), 2)

    def test_a_decision_group_never_splits_across_pages(self) -> None:
        twin = self.log(self.pc, "on_break", 12, approval="")
        ask = self.log(self.pc, "on_break", 10, approval="pending")
        services.decide_break(self.owner, ask, "approved")
        first = self.get(ACTIVITY, kinds="approval", limit=1)
        self.assertEqual([i["id"] for i in first["results"]], [f"approval-{twin.pk}"])
        self.assertIsNone(first["next_before"])


# --- finding 9 ------------------------------------------------------------------------------------------------------


class TimelineTruncatedTests(_Case):
    def test_a_busy_day_says_its_timeline_was_cut(self) -> None:
        day = f"/api/devices/members/{self.karan.pk}/day/"
        self.log(self.pc, "working", 30)
        data = self.get(day)
        self.assertEqual((data["timeline_truncated"], data["timeline_before"]), (False, None))
        for i in range(105):
            self.alert(self.pc, minutes_ago=i / 10, severity="info")
        data = self.get(day)
        self.assertEqual(len(data["timeline"]), 100)
        self.assertTrue(data["timeline_truncated"])
        # The rest of the day pages from the activity feed, from where the timeline starts.
        rest = self.get(ACTIVITY, member=self.karan.pk, before=data["timeline_before"], limit=100)["results"]
        self.assertEqual(len(rest), 6)  # 105 alerts + 1 work row - 100
        self.assertEqual(rest[-1]["kind"], "work")


# --- finding 12 -----------------------------------------------------------------------------------------------------


class LegacyTaskChatViaTests(_Case):
    def test_the_old_device_route_ignores_via(self) -> None:
        task = work_tasks.create_task(self.owner, self.karan, "Banner")
        r = self.api.post(f"/api/devices/tasks/{task.pk}/chat/", {"body": "done", "via": "telegram"}, format="json",
                          HTTP_AUTHORIZATION=f"Device {self.c.device_token}")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["via"], "")
        self.assertEqual(Message.objects.get(about_task=task, body="done").via, "")
        # The owner on the same route still gets the V8 check.
        r = self.api.post(f"/api/devices/tasks/{task.pk}/chat/", {"body": "x", "via": "telegram"}, format="json",
                          HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        self.assertEqual(r.status_code, 400)


# --- finding 6 ------------------------------------------------------------------------------------------------------


class AttachWentPrivateHttpTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.task = Task.objects.create(owner=self.owner, member=self.karan, title="Mine", kind="personal",
                                        visibility="owner_can_read", status="todo", created_by="member",
                                        created_by_member=self.karan)
        from .models import TaskPerson

        TaskPerson.objects.create(task=self.task, member=self.karan, position=0)
        self.file = ChatFile.objects.create(owner=self.owner, by_member=self.karan, name="plan.pdf", size=10,
                                            kind="document", holder="", store="drive", drive_state="ready",
                                            target_kind="task", target_id=self.task.pk)
        Task.objects.filter(pk=self.task.pk).update(visibility="private")
        self.path = f"/api/tasks/{self.task.pk}/attachments/"

    def post(self, auth: str) -> Any:
        return self.api.post(self.path, {"file_id": str(self.file.pk)}, format="json", HTTP_AUTHORIZATION=auth,
                             HTTP_X_ZINWE_APP="zinwe/2.0.0 (android; 20)")

    def assert_wrong_target(self, r: Any) -> None:
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual(r.json()["code"], "wrong_target")
        self.file.refresh_from_db()
        self.assertIsNone(self.file.attached_at)

    def test_the_pc_gets_400_wrong_target(self) -> None:
        self.assert_wrong_target(self.post(f"Device {self.c.device_token}"))

    def test_the_member_app_gets_400_wrong_target(self) -> None:
        with mock.patch("z_drive.status.is_connected", return_value=True):
            self.assert_wrong_target(self.post(f"Member {self.c.member_token}"))

    def test_the_owner_never_reaches_a_private_task(self) -> None:
        self.assertEqual(self.post(f"Token {self.c.owner_token}").status_code, 404)


# --- finding 15 -----------------------------------------------------------------------------------------------------


class ReEnrolledPcOwnerReadsTests(_Case):
    def test_the_new_member_is_never_given_the_old_members_alerts(self) -> None:
        old = self.alert(self.pc, minutes_ago=30)
        services.enroll_device({"member_id": self.priya.member_code, "email": self.priya.email,
                                "machine_id": self.pc.machine_id, "hostname": self.pc.hostname,
                                "platform": "windows"}, None)
        new = self.alert(self.pc)
        feed = {i["id"]: i for i in self.get(ACTIVITY, kinds="alert")["results"]}
        self.assertEqual(feed[f"alert-{old.pk}"]["member"]["id"], None)  # the PC's name only, never Priya's
        self.assertEqual(feed[f"alert-{new.pk}"]["member"]["id"], self.priya.pk)
        mine = [i["id"] for i in self.get(ACTIVITY, kinds="alert", member=self.priya.pk)["results"]]
        self.assertEqual(mine, [f"alert-{new.pk}"])
        day = self.get(f"/api/devices/members/{self.priya.pk}/day/")
        self.assertEqual(day["numbers"]["alerts"], 1)


# --- finding 21 -----------------------------------------------------------------------------------------------------


class ApprovalsWithoutWorkHoursTests(_Case):
    def test_nothing_to_approve_without_work_hours(self) -> None:
        self.log(self.pc, "on_break", 10, approval="pending")
        done = self.log(self.pc, "ended", 5, approval="pending")
        services.decide_break(self.owner, done, "approved")
        Plan.objects.filter(code="businesses").update(modules=["usb_alerts", "team_chat"])
        data = self.get(APPROVALS)
        self.assertEqual((data["pending"], data["answered_today"]), ([], []))
        # The decision route agrees: it is locked on this plan.
        r = self.api.post(f"/api/devices/work-log/{done.pk}/decision/", {"decision": "approved"}, format="json",
                          HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        self.assertEqual(r.status_code, 403)


# --- finding 16 -----------------------------------------------------------------------------------------------------


class OwnerReadCeilingTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        people = [Member.objects.create(owner=self.owner, name=f"Person {i}", email=f"p{i}@acme.in")
                  for i in range(10)]
        self.pcs = [make_device(self.owner, m, f"PC-{i}")[0] for i, m in enumerate(people)]
        now = timezone.now()
        for i in range(100):
            self.log(self.pcs[i % 10], "on_break", 1 + i * 7, approval="pending")
        for i in range(50):
            pc = self.pcs[i % 10]
            WorkLog.objects.create(owner=self.owner, device=pc, member=pc.member, state="ended",
                                   at=now - timedelta(minutes=2 + i * 7), approval="approved",
                                   decided_at=now - timedelta(seconds=i))

    def measure(self, path: str, **params: Any) -> tuple[int, dict[str, Any]]:
        with CaptureQueriesContext(connection) as ctx:
            data = self.get(path, **params)
        return len(ctx.captured_queries), data

    def test_approvals_with_100_pending_and_50_answered(self) -> None:
        n, data = self.measure(APPROVALS)
        self.assertEqual((len(data["pending"]), len(data["answered_today"])), (100, 50))
        self.assertLessEqual(n, APPROVALS_CEILING)

    def test_activity_at_the_limit_across_all_four_kinds(self) -> None:
        for i in range(30):
            work_tasks.create_task(self.owner, self.pcs[i % 10].member, f"Task {i}")
            self.alert(self.pcs[i % 10], minutes_ago=i)
        n, data = self.measure(ACTIVITY, limit=100)
        self.assertEqual(len(data["results"]), 100)
        self.assertEqual({i["kind"] for i in data["results"]}, {"work", "approval", "task", "alert"})
        self.assertLessEqual(n, ACTIVITY_CEILING)

    def test_member_day_with_a_full_timeline(self) -> None:
        member = self.pcs[0].member
        for i in range(40):
            work_tasks.create_task(self.owner, member, f"Task {i}")
            self.alert(self.pcs[0], minutes_ago=i)
        n, data = self.measure(f"/api/devices/members/{member.pk}/day/")
        self.assertEqual(len(data["timeline"]), 100)
        self.assertLessEqual(n, MEMBER_DAY_CEILING)
