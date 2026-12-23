"""
v2.0 member routes (specs/v20.md V5, V6, V7; member-api W1, W2, P4, P5, C11; T-WORK, T-ASK, T-SHAPE, T-THR) and the
`work.changed` hint (core §3.7).

The "fake agent" is the real heartbeat route called with the member PC's `Device` token: it reads `work_ask` from the
answer and sends `work_ask_id` with its next `work_events` entry, as an agent >= 2.0 does (win N7).
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from z_auth.models import Feedback, Plan
from z_chat import services as chat
from z_devices import services as device_services
from z_devices import work_rules
from z_devices.models import Device, DeviceEvent, Leave, Member, WorkAsk, WorkLog
from z_live import switch
from z_live.models import LiveEvent

from ._testing import make_company, make_device, make_session

WORK_TODAY = "/api/member/work/today/"
WORK_ASK = "/api/member/work/ask/"
HOURS = "/api/member/me/hours/"
FEEDBACK = "/api/member/feedback/"
HEARTBEAT = "/api/devices/heartbeat/"
PHONE = "zinwe/2.0.0 (android; 20)"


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
        self.api = APIClient()

    def member(self, method: str, path: str, body: Any = None, token: str | None = None) -> Any:
        return getattr(self.api, method)(path, body, format="json", HTTP_X_ZINWE_APP=PHONE,
                                         HTTP_AUTHORIZATION=f"Member {token or self.c.member_token}")

    def beat(self, state: str = "working", token: str | None = None, **extra: Any) -> dict[str, Any]:
        r = self.api.post(HEARTBEAT, {"work_state": state, "agent_version": "2.0.0", **extra}, format="json",
                          HTTP_AUTHORIZATION=f"Device {token or self.c.device_token}")
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def event(self, state: str, seconds_ago: int = 0, **extra: Any) -> dict[str, Any]:
        return {"at": (timezone.now() - timedelta(seconds=seconds_ago)).isoformat(), "state": state, **extra}

    def work_rows(self, member: Member | None = None) -> list[LiveEvent]:
        m = member or self.karan
        return list(LiveEvent.objects.filter(type="work.changed", recipient=f"m{m.pk}").order_by("id"))

    def no_work_time(self) -> None:
        Plan.objects.filter(code="businesses").update(modules=["usb_alerts", "team_chat"])


# --- W1 ---------------------------------------------------------------------------------------------------------------


class WorkTodayTests(_Case):
    def test_shape_with_a_working_pc(self) -> None:
        self.beat("working", work_events=[self.event("working", 600), self.event("on_break", 300, reason="Lunch"),
                                          self.event("working", 60)])
        r = self.member("get", WORK_TODAY)
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        self.assertEqual(list(data), ["date", "server_time", "offline_after_s", "pc", "day", "log", "asks", "health",
                                      "alerts"])
        self.assertEqual(data["offline_after_s"], 180)
        self.assertEqual({k: data["pc"][k] for k in ("id", "name", "online", "update_needed", "consent")},
                         {"id": self.pc.pk, "name": self.pc.hostname, "online": True, "update_needed": False,
                          "consent": "pending"})
        day = data["day"]
        self.assertEqual(list(day), ["state", "since", "worked_seconds", "break_seconds", "breaks", "working_today",
                                     "holiday_today", "leave_today"])
        self.assertEqual((day["state"], day["breaks"]), ("working", 1))
        self.assertEqual([row["state"] for row in data["log"]], ["working", "on_break", "working"])
        self.assertEqual(list(data["log"][1]), ["id", "state", "at", "reason", "note", "approval", "decision_note"])
        self.assertEqual((data["log"][1]["reason"], data["log"][1]["approval"]), ("Lunch", "pending"))
        self.assertEqual(data["asks"], [])
        self.assertIn({"kind": "consent_pending", "title": "Your PC is waiting for your OK on the notice"},
                      data["health"])
        self.assertEqual(data["alerts"], [])

    def test_no_pc_and_a_revoked_pc_is_never_shown(self) -> None:
        Device.objects.filter(pk=self.pc.pk).update(is_revoked=True)
        data = self.member("get", WORK_TODAY).json()
        self.assertIsNone(data["pc"])
        self.assertEqual(data["day"]["state"], "not_started")
        self.assertEqual(data["health"], [])

    def test_online_flips_after_offline_after_s(self) -> None:
        self.beat()
        Device.objects.filter(pk=self.pc.pk).update(last_seen_at=timezone.now() - timedelta(seconds=181))
        self.assertFalse(self.member("get", WORK_TODAY).json()["pc"]["online"])

    def test_plan_without_work_hours(self) -> None:
        self.beat(work_events=[self.event("working", 60)])
        self.no_work_time()
        data = self.member("get", WORK_TODAY).json()
        self.assertIsNone(data["day"])
        self.assertEqual(data["log"], [])
        me = self.member("get", "/api/member/me/").json()
        # Alerts still flow (usb_alerts is on the plan): W1 answers and the push links to /work/alerts (finding 5).
        self.assertEqual(me["work_tab"], {"enabled": False, "alerts": True, "ask": False})
        Plan.objects.filter(code="businesses").update(modules=["team_chat"])  # no alert module: nothing can flow
        me = self.member("get", "/api/member/me/").json()
        self.assertEqual(me["work_tab"], {"enabled": False, "alerts": False, "ask": False})

    def test_the_log_shows_only_this_member_and_no_pc_details(self) -> None:
        priya = Member.objects.create(owner=self.owner, name="Priya Nair", email="priya@acme.in")
        other_pc, _ = make_device(self.owner, priya, "PRIYA-PC")
        WorkLog.objects.create(owner=self.owner, device=other_pc, member=priya, state="working", at=timezone.now())
        self.beat(work_events=[self.event("working", 30)])
        data = self.member("get", WORK_TODAY).json()
        self.assertEqual(len(data["log"]), 1)
        text = str(data)
        for leak in ("PRIYA-PC", "device_id", "moved_from", "left_off_at", "hostname"):
            self.assertNotIn(leak, text)

    def test_health_update_needed(self) -> None:
        self.beat()
        with self.settings(ZINWE_AGENT_MIN_VERSION="9.0"):
            data = self.member("get", WORK_TODAY).json()
        self.assertTrue(data["pc"]["update_needed"])
        self.assertIn("update_needed", [h["kind"] for h in data["health"]])

    def _event(self, device: Device, severity: str, days_ago: float = 0) -> DeviceEvent:
        return DeviceEvent.objects.create(device=device, client_id=uuid.uuid4(), type="usb.blocked",
                                          severity=severity, data={"label": "SanDisk"},
                                          occurred_at=timezone.now() - timedelta(days=days_ago))

    def test_alerts_are_critical_only_last_7_days_own_pcs(self) -> None:
        critical = self._event(self.pc, "critical")
        self._event(self.pc, "warning")
        self._event(self.pc, "critical", days_ago=8)  # too old
        bare = Device.objects.get(owner=self.owner, member__isnull=True)
        self._event(bare, "critical")  # not Karan's PC
        alerts = self.member("get", WORK_TODAY).json()["alerts"]
        self.assertEqual([a["id"] for a in alerts], [critical.pk])
        self.assertEqual(list(alerts[0]), ["id", "title", "severity", "at"])
        self.assertEqual(alerts[0]["severity"], "critical")
        self.assertIn(self.pc.hostname, alerts[0]["title"])

    def test_consent_declined_and_revoked_pcs_show_no_alerts(self) -> None:
        self._event(self.pc, "critical")
        Device.objects.filter(pk=self.pc.pk).update(consent_declined_at=timezone.now())
        self.assertEqual(self.member("get", WORK_TODAY).json()["alerts"], [])
        Device.objects.filter(pk=self.pc.pk).update(consent_declined_at=None, is_revoked=True)
        self.assertEqual(self.member("get", WORK_TODAY).json()["alerts"], [])

    def test_me_turns_the_work_tab_on(self) -> None:
        me = self.member("get", "/api/member/me/").json()
        self.assertEqual(me["work_tab"], {"enabled": True, "alerts": True, "ask": True})


# --- W2 + the fake agent ------------------------------------------------------------------------------------------------


class WorkAskTests(_Case):
    def test_pc_offline_then_not_working(self) -> None:
        r = self.member("post", WORK_ASK, {"kind": "break"})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "no_pc_online"))
        self.assertIn("Ananya", r.json()["detail"])
        self.beat("not_started")
        r = self.member("post", WORK_ASK, {"kind": "break"})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "not_working"))
        self.assertFalse(WorkAsk.objects.exists())

    def test_logout_is_allowed_on_a_break_but_a_break_is_not(self) -> None:
        self.beat("on_break", work_events=[self.event("working", 60), self.event("on_break", 30)])
        self.assertEqual(self.member("post", WORK_ASK, {"kind": "break"}).json()["code"], "not_working")
        self.assertEqual(self.member("post", WORK_ASK, {"kind": "logout"}).status_code, 202)

    def test_the_whole_round_trip_with_a_fake_agent(self) -> None:
        self.beat(work_events=[self.event("working", 120)])
        LiveEvent.objects.all().delete()
        r = self.member("post", WORK_ASK, {"kind": "break", "reason": "Lunch", "note": "back by 2"})
        self.assertEqual(r.status_code, 202, r.content)
        ask = r.json()["ask"]
        self.assertEqual({k: ask[k] for k in ("kind", "reason", "note", "state")},
                         {"kind": "break", "reason": "Lunch", "note": "back by 2", "state": "pending"})
        row = WorkAsk.objects.get()
        self.assertEqual((row.device_id, row.session_id), (self.pc.pk, uuid.UUID(str(row.session_id))))
        self.assertEqual([e.data for e in self.work_rows()], [{"reasons": ["ask"]}])
        # One pending ask per member.
        r = self.member("post", WORK_ASK, {"kind": "logout"})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "ask_waiting"))
        # The PC hears it on every heartbeat while it is pending (a lost answer costs nothing).
        answer = self.beat()
        self.assertEqual(answer["work_ask"], {"id": row.pk, "kind": "break", "reason": "Lunch", "note": "back by 2"})
        self.assertEqual(self.beat()["work_ask"]["id"], row.pk)
        # The agent switches and sends `work_ask_id` with the change it logged.
        answer = self.beat("on_break", work_events=[self.event("on_break", 1, reason="Lunch", note="back by 2",
                                                               work_ask_id=row.pk)])
        self.assertNotIn("work_ask", answer)
        row.refresh_from_db()
        log = WorkLog.objects.get(state="on_break")
        self.assertEqual((row.state, row.work_log_id), ("applied", log.pk))
        self.assertIsNotNone(row.applied_at)
        self.assertEqual((log.reason, log.approval), ("Lunch", "pending"))  # the owner approves it as today
        data = self.member("get", WORK_TODAY).json()
        self.assertEqual([(a["id"], a["state"]) for a in data["asks"]], [(row.pk, "applied")])
        self.assertEqual(data["day"]["state"], "on_break")

    def test_a_pending_ask_expires_after_10_minutes(self) -> None:
        self.beat(work_events=[self.event("working", 60)])
        self.member("post", WORK_ASK, {"kind": "break"})
        WorkAsk.objects.update(created_at=timezone.now() - timedelta(minutes=11))
        self.assertNotIn("work_ask", self.beat())  # an old ask is never handed out
        data = self.member("get", WORK_TODAY).json()
        self.assertEqual([a["state"] for a in data["asks"]], ["expired"])
        self.assertEqual(self.member("post", WORK_ASK, {"kind": "break"}).status_code, 202)  # no longer waiting

    def test_an_old_agent_heartbeat_without_the_key_still_works(self) -> None:
        self.beat(work_events=[self.event("working", 60)])
        self.member("post", WORK_ASK, {"kind": "break"})
        r = self.api.post(HEARTBEAT, {"work_state": "working"}, format="json",
                          HTTP_AUTHORIZATION=f"Device {self.c.device_token}")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(WorkAsk.objects.get().state, "pending")

    def test_another_members_ask_id_is_ignored(self) -> None:
        self.beat(work_events=[self.event("working", 60)])
        self.beat(token=self.other.device_token, work_events=[self.event("working", 60)])
        self.member("post", WORK_ASK, {"kind": "break"}, token=self.other.member_token)
        theirs = WorkAsk.objects.get()
        self.beat("on_break", work_events=[self.event("on_break", 1, work_ask_id=theirs.pk)])
        theirs.refresh_from_db()
        self.assertEqual((theirs.state, theirs.work_log_id), ("pending", None))

    def test_bad_body_and_plan_without_work_hours(self) -> None:
        self.assertEqual(self.member("post", WORK_ASK, {"kind": "lunch"}).status_code, 400)
        self.no_work_time()
        r = self.member("post", WORK_ASK, {"kind": "break"})
        self.assertEqual((r.status_code, r.json()["code"]), (403, "plan_feature"))


# --- work.changed (V5) --------------------------------------------------------------------------------------------------


class WorkChangedTests(_Case):
    def test_a_heartbeat_that_adds_a_row_emits_one_and_a_plain_one_none(self) -> None:
        self.beat("on_break", work_events=[self.event("working", 60), self.event("on_break", 30)])
        self.assertEqual([e.data for e in self.work_rows()], [{"reasons": ["state"]}])
        self.beat("on_break")  # nothing new
        self.beat("on_break", work_events=[])
        self.assertEqual(len(self.work_rows()), 1)

    def test_the_older_state_diff_path_emits_too(self) -> None:
        self.beat("working")
        self.assertEqual([e.data for e in self.work_rows()], [{"reasons": ["state"]}])
        self.beat("working")
        self.assertEqual(len(self.work_rows()), 1)

    def test_a_break_decision_emits_inside_its_transaction(self) -> None:
        log = WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan, state="on_break",
                                     approval="pending", at=timezone.now())
        with transaction.atomic():
            sid = transaction.savepoint()
            device_services.decide_break(self.owner, log, "approved")
            self.assertEqual([e.data for e in self.work_rows()], [{"reasons": ["decision"]}])
            transaction.savepoint_rollback(sid)
        self.assertEqual(self.work_rows(), [])  # a rollback drops it
        device_services.decide_break(self.owner, log, "approved")
        self.assertEqual([e.data for e in self.work_rows()], [{"reasons": ["decision"]}])
        feed = LiveEvent.objects.filter(type="feed.changed", recipient=f"o{self.owner.pk}")
        self.assertEqual([e.data for e in feed], [{"kinds": ["approval"]}])

    def test_a_leave_answer_emits(self) -> None:
        leave = Leave.objects.create(owner=self.owner, member=self.karan, date=timezone.localdate(), half=False)
        work_rules.decide_leave(leave, "approve")
        self.assertEqual([e.data for e in self.work_rows()], [{"reasons": ["leave"]}])

    def test_a_pc_without_a_member_emits_nothing(self) -> None:
        self.beat(token=self.c.bare_device_token, work_events=[self.event("working", 30)])
        self.assertFalse(LiveEvent.objects.filter(type="work.changed").exists())


# --- P4, P5, C11 ------------------------------------------------------------------------------------------------------


class ProfileRoutesTests(_Case):
    def test_hours_are_the_pcs_rules(self) -> None:
        r = self.member("get", HOURS)
        self.assertEqual(r.status_code, 200, r.content)
        data = r.json()
        self.assertEqual(list(data), [*work_rules.WIRE_FIELDS, "working_today", "holiday_today", "leave_today"])
        wire = work_rules.work_rules_for_device(self.pc)
        self.assertEqual(data, {k: wire[k] for k in data})
        self.no_work_time()
        self.assertEqual(self.member("get", HOURS).json()["code"], "plan_feature")

    def test_feedback_goes_to_the_zinwe_team(self) -> None:
        r = self.member("post", FEEDBACK, {"rating": 9, "message": "Nice app"})
        self.assertEqual(r.status_code, 201, r.content)
        row = Feedback.objects.get(pk=r.json()["id"])
        self.assertEqual((row.owner, row.member, row.device, row.rating, row.page, row.source),
                         (self.owner, self.karan, None, 9, "Zinwe app", "member"))
        self.assertEqual(self.member("post", FEEDBACK, {"rating": 11}).status_code, 400)
        _, web = make_session(self.karan, platform="web")
        r = self.member("post", FEEDBACK, {"rating": 5}, token=web)
        self.assertEqual(Feedback.objects.get(pk=r.json()["id"]).page, "Zinwe web")

    def test_feedback_is_throttled_per_member(self) -> None:
        codes = [self.member("post", FEEDBACK, {"rating": 5}).status_code for _ in range(11)]
        self.assertEqual(codes[-1], 429)
        self.assertEqual(set(codes[:10]), {201})
        # Another member has their own bucket.
        self.assertEqual(self.member("post", FEEDBACK, {"rating": 5}, token=self.other.member_token).status_code, 201)

    def test_chat_report(self) -> None:
        priya = Member.objects.create(owner=self.owner, name="Priya Nair", email="priya@acme.in")
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk, priya.pk])
        line = chat.post(group, "rude words", priya, group.people.get(member=priya))
        mine = chat.post(group, "my own", self.karan, group.people.get(member=self.karan))
        path = f"/api/member/chat/{group.pk}/report/"
        r = self.member("post", path, {"message_id": line.pk, "note": "Not OK"})
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json(), {"id": r.json()["id"], "ok": True})
        self.assertEqual(self.member("post", path, {"message_id": mine.pk}).status_code, 400)
        self.assertEqual(self.member("post", path, {}).status_code, 400)  # nothing said
        self.assertEqual(self.member("post", path, {"note": "x"}, token=self.other.member_token).status_code, 404)
