"""
Wave 17 review fixes on the v2.0 member and Home reads (be-v20a):

- finding 1: the V2 rules H2 already follows, pinned against H2: a pending approval older than an hour is listed, the
  owner's `prefs.approvals = false` does not hide it, and no personal task is ever counted or named;
- finding 2: H1 `tasks.top[].unread` (one grouped query), `chats.top[].key` and `last.kind`;
- finding 4: `on_app` / `app_adoption`: only a live Android session counts (not web, not the extension, not revoked,
  not idle), and app-off members are left out of `app_adoption.members`;
- finding 5: `me.work_tab.alerts` says whether alerts can reach the member at all;
- finding 11: C11 uses the chat bucket (`device_chat`); P5 labels an extension session as such;
- finding 15: a PC re-enrolled to someone else never shows the old member's alerts (W1, push);
- finding 16: a query ceiling on W1 with 20 alerts.
"""
from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from z_auth.models import Feedback, Plan
from z_chat import services as chat
from z_devices import services as device_services
from z_devices import work_tasks
from z_devices.models import (Device, DeviceEvent, Member, NotificationPrefs, Task, TaskChatRead, TaskPerson, WorkAsk,
                               WorkLog)
from z_live import switch

from . import versions
from ._testing import make_company, make_device, make_session
from .models import IDLE_DAYS, MemberAppAccess, MemberSession
from .test_v20_member import WORK_ASK
from .test_v20_member import _Case as _WorkCase

MEMBER_TODAY = "/api/member/today/"
OWNER_TODAY = "/api/owner/today/"
WORK_TODAY = "/api/member/work/today/"
PHONE = "zinwe/2.0.0 (android; 20)"


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class _Case(TestCase):
    def setUp(self) -> None:
        from django.core.cache import cache

        cache.clear()
        switch.clear_cache()
        versions.clear_cache()
        self.c = make_company("acme")
        self.owner, self.karan = self.c.owner, self.c.member
        self.pc = Device.objects.get(owner=self.owner, member=self.karan)
        self.priya = Member.objects.create(owner=self.owner, name="Priya Nair", email="priya@acme.in")
        self.api = APIClient()

    def member(self, path: str, token: str | None = None, method: str = "get", body: Any = None) -> Any:
        return getattr(self.api, method)(path, body, format="json", HTTP_X_ZINWE_APP=PHONE,
                                         HTTP_AUTHORIZATION=f"Member {token or self.c.member_token}")

    def owner_get(self, path: str = OWNER_TODAY) -> dict[str, Any]:
        r = self.api.get(path, HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def ok(self, r: Any) -> dict[str, Any]:
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def task(self, member: Member, title: str, **fields: Any) -> Task:
        task = Task.objects.create(owner=self.owner, member=member, title=title, **fields)
        TaskPerson.objects.create(task=task, member=member, position=0)
        return task


# --- finding 1: V2 tests against H2 ----------------------------------------------------------------------------------


class OwnerTodayV2RulesTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.ask = WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan, state="on_break",
                                          reason="Doctor", at=timezone.now() - timedelta(hours=3), approval="pending")

    def test_an_approval_older_than_an_hour_is_listed(self) -> None:
        data = self.owner_get()
        self.assertEqual([n["id"] for n in data["needs_you"]], [self.ask.pk])
        self.assertEqual(data["counts"]["needs_you"], 1)

    def test_the_approvals_notification_switch_does_not_hide_it(self) -> None:
        NotificationPrefs.objects.update_or_create(owner=self.owner, defaults={"approvals": False})
        data = self.owner_get()
        self.assertEqual([n["id"] for n in data["needs_you"]], [self.ask.pk])
        self.assertTrue(next(r for r in data["team"] if r["member"]["id"] == self.karan.pk)["waiting_ok"])

    def test_personal_tasks_never_appear(self) -> None:
        now = timezone.now()
        for visibility in ("private", "owner_can_read"):
            self.task(self.karan, f"Secret plan {visibility}", kind="personal", status="review",
                      visibility=visibility, created_by="member", created_by_member=self.karan,
                      due_at=now - timedelta(days=1))
        data = self.owner_get()
        self.assertEqual((data["counts"]["tasks_to_check"], data["counts"]["tasks_late"]), (0, 0))
        self.assertNotIn("Secret plan", json.dumps(data))
        # An assigned task in the same state counts.
        self.task(self.karan, "Banner", kind="assigned", status="review")
        self.assertEqual(self.owner_get()["counts"]["tasks_to_check"], 1)


# --- finding 4: on_app / app_adoption --------------------------------------------------------------------------------


class OnAppTests(_Case):
    def test_only_a_live_android_session_counts_and_app_off_members_are_left_out(self) -> None:
        now = timezone.now()
        people = {}
        for name in ("Web", "Chrome", "Revoked", "Idle", "Phone", "Off"):
            people[name] = Member.objects.create(owner=self.owner, name=f"{name} Person", email=f"{name}@acme.in")
        make_session(people["Web"], platform="web", app="zinwe_web")
        make_session(people["Chrome"], platform="chrome", app="zinwe_extension")
        s, _ = make_session(people["Revoked"])
        MemberSession.objects.filter(pk=s.pk).update(revoked_at=now, revoke_reason="signed_out")
        old = now - timedelta(days=IDLE_DAYS, minutes=1)
        make_session(people["Idle"], created_at=old, last_used_at=old)
        make_session(people["Phone"])
        make_session(people["Off"])
        MemberAppAccess.objects.create(member=people["Off"], enabled=False)

        data = self.owner_get()
        on_app = {r["member"]["name"]: r["on_app"] for r in data["team"]}
        self.assertEqual(on_app, {
            "Karan Acme": True, "Priya Nair": False, "Web Person": False, "Chrome Person": False,
            "Revoked Person": False, "Idle Person": False, "Phone Person": True, "Off Person": False,
        })
        # 8 active members, one with app access off -> 7; on the app: Karan + Phone.
        self.assertEqual(data["app_adoption"], {"on_app": 2, "members": 7})


# --- finding 2: H1 per-task unread, chat key, last.kind --------------------------------------------------------------


class MemberTodayV1FieldsTests(_Case):
    def test_top_task_unread_follows_the_task_thread(self) -> None:
        task = work_tasks.create_task(self.owner, self.karan, "Banner set")
        quiet = work_tasks.create_task(self.owner, self.karan, "No lines")
        work_tasks.post_task_chat(task, "mine", self.karan)  # their own line never counts (and marks it read)
        work_tasks.post_task_chat(task, "first", None)
        work_tasks.post_task_chat(task, "second", None)
        top = {t["id"]: t for t in self.ok(self.member(MEMBER_TODAY))["tasks"]["top"]}
        self.assertEqual((top[task.pk]["unread"], top[quiet.pk]["unread"]), (2, 0))
        # The same number the task list (T1) shows.
        listed = {t["id"]: t for t in self.ok(self.member("/api/tasks/?scope=all&status=open"))["results"]}
        self.assertEqual(listed[task.pk]["chat"]["unread"], 2)
        TaskChatRead.objects.filter(task=task, member=self.karan).update(
            last_read_at=timezone.now() + timedelta(seconds=1))
        top = {t["id"]: t for t in self.ok(self.member(MEMBER_TODAY))["tasks"]["top"]}
        self.assertEqual(top[task.pk]["unread"], 0)

    def test_chat_key_and_last_kind(self) -> None:
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])
        chat.post(group, "hello", self.priya, group.people.get(member=self.priya))
        work_tasks.create_task(self.owner, self.karan, "Card line")  # the admin chat gets a task card line
        chats = self.ok(self.member(MEMBER_TODAY))["chats"]["top"]
        by_key = {c["key"]: c for c in chats}
        self.assertEqual(set(by_key), {"admin", f"g{group.pk}"})
        self.assertEqual(by_key[f"g{group.pk}"]["last"]["kind"], "text")
        self.assertEqual(by_key["admin"]["last"]["kind"], "task")


# --- finding 5: work_tab.alerts --------------------------------------------------------------------------------------


class WorkTabAlertsTests(_Case):
    def test_alerts_flag_follows_the_alert_modules_not_work_hours(self) -> None:
        Plan.objects.filter(code="businesses").update(modules=["usb_alerts", "team_chat"])
        tab = self.ok(self.member("/api/member/me/"))["work_tab"]
        self.assertEqual(tab, {"enabled": False, "alerts": True, "ask": False})
        DeviceEvent.objects.create(device=self.pc, client_id=uuid.uuid4(), type="usb.connected", severity="critical",
                                   data={"label": "SanDisk"}, occurred_at=timezone.now())
        self.assertEqual(len(self.ok(self.member(WORK_TODAY))["alerts"]), 1)  # what the flag promises is there


# --- finding 11: C11 throttle, P5 extension label --------------------------------------------------------------------


class ReportAndFeedbackTests(_Case):
    def test_chat_report_uses_the_chat_bucket(self) -> None:
        from .views_work import ChatReportView

        self.assertEqual(ChatReportView.throttle_scope, "device_chat")

    def test_feedback_from_the_extension_says_so(self) -> None:
        _s, token = make_session(self.karan, platform="chrome", app="zinwe_extension")
        r = self.api.post("/api/member/feedback/", {"rating": 5}, format="json", HTTP_AUTHORIZATION=f"Member {token}",
                          HTTP_X_ZINWE_APP="zinwe_extension/2.0.0 (chrome; 20)")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(Feedback.objects.get(pk=r.json()["id"]).page, "Zinwe extension")


# --- finding 15: a PC re-enrolled to someone else ----------------------------------------------------------------------


class ReEnrolledPcAlertsTests(_Case):
    def critical(self, minutes_ago: float = 0) -> DeviceEvent:
        return DeviceEvent.objects.create(device=self.pc, client_id=uuid.uuid4(), type="usb.blocked",
                                          severity="critical", data={"label": "Karan's drive"},
                                          occurred_at=timezone.now() - timedelta(minutes=minutes_ago))

    def reenrol(self, member: Member) -> Device:
        device, _token, created = device_services.enroll_device(
            {"member_id": member.member_code, "email": member.email, "machine_id": self.pc.machine_id,
             "hostname": self.pc.hostname, "platform": "windows"}, None)
        self.assertFalse(created)  # the same row, now someone else's
        return device

    def test_the_new_member_never_sees_the_old_members_alerts(self) -> None:
        old = self.critical(minutes_ago=60)
        self.assertEqual([a["id"] for a in self.ok(self.member(WORK_TODAY))["alerts"]], [old.pk])
        device = self.reenrol(self.priya)
        self.assertIsNotNone(device.member_since)
        _s, priya_token = make_session(self.priya)
        self.assertEqual(self.ok(self.member(WORK_TODAY, token=priya_token))["alerts"], [])
        new = self.critical()
        self.assertEqual([a["id"] for a in self.ok(self.member(WORK_TODAY, token=priya_token))["alerts"]], [new.pk])
        # The phone push of the old event (an agent uploading its queue late) never goes to the new member.
        from .member_feed import alert_items

        self.assertEqual([item.id for _mid, item in alert_items(self.owner.pk, [old.pk, new.pk])],
                         [f"alert-{new.pk}"])
        # H2 no longer names the new member on the old alert.
        alerts = {a["id"]: a for a in self.owner_get()["alerts"]}
        self.assertIsNone(alerts[f"alert-{old.pk}"]["member_name"])
        self.assertEqual(alerts[f"alert-{new.pk}"]["member_name"], "Priya Nair")

    def test_the_same_member_reinstalling_keeps_their_history(self) -> None:
        old = self.critical(minutes_ago=60)
        # A row from before v2.0 has no stamp and stays unbounded when its own member reinstalls.
        self.assertIsNone(self.reenrol(self.karan).member_since)
        self.assertEqual([a["id"] for a in self.ok(self.member(WORK_TODAY))["alerts"]], [old.pk])
        # A stamped row keeps its stamp on a reinstall by the same member.
        stamp = timezone.now() - timedelta(days=2)
        Device.objects.filter(pk=self.pc.pk).update(member_since=stamp)
        self.assertEqual(self.reenrol(self.karan).member_since, stamp)
        self.assertEqual([a["id"] for a in self.ok(self.member(WORK_TODAY))["alerts"]], [old.pk])

    def test_a_new_pc_is_stamped_at_enrolment(self) -> None:
        device, _token, created = device_services.enroll_device(
            {"member_id": self.priya.member_code, "email": self.priya.email, "machine_id": "NEW-MACHINE-1",
             "hostname": "PRIYA-NEW", "platform": "windows"}, None)
        self.assertTrue(created)
        self.assertIsNotNone(device.member_since)


# --- finding 16: W1 query ceiling ------------------------------------------------------------------------------------


# W1 has no budget in the spec; measured at 20 statements (one of them the first-read WorkSchedule insert), the same
# with 0 or 20 alerts and 0 or 20 log rows: nothing is read per row.
W1_CEILING = 20


class WorkTodayCeilingTests(_Case):
    def test_w1_with_20_alerts_and_a_full_day(self) -> None:
        now = timezone.now()
        other_pc, _ = make_device(self.owner, self.karan, "KARAN-LAPTOP")
        for i in range(30):
            DeviceEvent.objects.create(device=self.pc if i % 2 else other_pc, client_id=uuid.uuid4(),
                                       type="usb.blocked", severity="critical", data={"label": f"drive {i}"},
                                       occurred_at=now - timedelta(minutes=i))
        for i in range(20):
            WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan,
                                   state="on_break" if i % 2 else "working", at=now - timedelta(minutes=40 - i))
        Device.objects.filter(pk=self.pc.pk).update(last_seen_at=now, work_state="working", work_since=now,
                                                    work_updated_at=now)
        with CaptureQueriesContext(connection) as ctx:
            data = self.ok(self.member(WORK_TODAY))
        self.assertEqual(len(data["alerts"]), 20)
        self.assertLessEqual(len(ctx.captured_queries), W1_CEILING,
                             "\n".join(q["sql"] for q in ctx.captured_queries))


# --- findings 10, 19: an ask counts only for the state it asked for; a moved day frees it ----------------------------


class WorkAskStateTests(_WorkCase):
    def ask(self, kind: str = "break") -> WorkAsk:
        r = self.member("post", WORK_ASK, {"kind": kind})
        self.assertEqual(r.status_code, 202, r.content)
        return WorkAsk.objects.get(pk=r.json()["ask"]["id"])

    def test_a_row_in_the_wrong_state_never_marks_the_ask_done(self) -> None:
        self.beat(work_events=[self.event("working", 120)])
        row = self.ask("break")
        self.beat("working", work_events=[self.event("ended", 30, work_ask_id=row.pk)])  # a log-out, not a break
        row.refresh_from_db()
        self.assertEqual((row.state, row.work_log_id), ("pending", None))
        self.beat("on_break", work_events=[self.event("on_break", 1, work_ask_id=row.pk)])
        row.refresh_from_db()
        self.assertEqual((row.state, row.work_log.state), ("applied", "on_break"))

    def test_a_logout_ask_needs_an_ended_row_and_an_expired_one_still_counts(self) -> None:
        self.beat(work_events=[self.event("working", 120)])
        row = self.ask("logout")
        WorkAsk.objects.filter(pk=row.pk).update(created_at=timezone.now() - timedelta(minutes=11))
        self.beat("on_break", work_events=[self.event("on_break", 20, work_ask_id=row.pk)])
        row.refresh_from_db()
        self.assertNotEqual(row.state, "applied")
        self.beat("ended", work_events=[self.event("ended", 1, work_ask_id=row.pk)])
        row.refresh_from_db()
        self.assertEqual((row.state, row.work_log.state), ("applied", "ended"))  # lead Q7: the record matches

    def test_a_day_that_moved_frees_the_ask_and_the_old_pc_never_takes_it(self) -> None:
        self.beat(work_events=[self.event("working", 120)])
        first = self.ask("break")
        laptop, laptop_token = make_device(self.owner, self.karan, "KARAN-LAPTOP")
        now = timezone.now()
        Device.objects.filter(pk=laptop.pk).update(last_seen_at=now, work_state="working", work_since=now,
                                                   work_updated_at=now)
        Device.objects.filter(pk=self.pc.pk).update(work_moved_to=laptop, work_moved_at=now)
        self.assertNotIn("work_ask", self.beat())  # the old PC no longer acts for the day
        second = self.ask("break")  # not `ask_waiting`
        first.refresh_from_db()
        self.assertEqual((first.state, second.device_id), ("expired", laptop.pk))
        self.assertEqual(self.beat(token=laptop_token)["work_ask"]["id"], second.pk)
