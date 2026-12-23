"""
BE-06 (v1.8): the Home summary calls (specs/v18.md §3.11, §10.1 "Summaries"; member-api H1; core C47 A10).

H1 `GET /api/member/today/` and H2 `GET /api/owner/today/`: golden JSON, privacy (H1 only the member's own data; H2 no
direct chats, no private personal tasks, no file names), plans without a module -> null, a fixed query ceiling with 50
members, 200 tasks and 30 chats, `live_head` = the ticket's `head` read before the other reads, 426 for an old app,
and who may call each route.
"""
from __future__ import annotations

import json
from datetime import datetime, time, timedelta
from typing import Any
from unittest import mock

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_auth.models import Plan, User
from z_chat import services as chat
from z_chat.models import ChatFile, ChatMessage, ConversationMember
from z_devices.models import (Device, DeviceEvent, Holiday, Leave, Member, Message, Task, TaskPerson, WorkLog)
from z_devices.work_time import day_start, work_zone
from z_live import switch
from z_live.models import LiveEvent

from . import versions
from ._testing import make_company, make_device, make_session
from .models import AppVersionRule

MEMBER_TODAY = "/api/member/today/"
OWNER_TODAY = "/api/owner/today/"
CEILING = 15  # specs/v18.md §3.11: assertNumQueries(<= 15) for 50 members, 200 tasks and 30 chats
# H1 only: v2.0 V1 per-top-task `unread` adds one grouped query (DECISIONS L76(2): H1 may go to 16, said in the report).
H1_CEILING = 16
APP_HEADER = "zinwe/1.8.0 (android; 18)"
BIZ_HEADER = "zinwe_business/1.8.0 (android; 18)"


def _now() -> datetime:
    return timezone.now()


def _today_start() -> datetime:
    tz = work_zone()
    return day_start(timezone.localdate(_now(), tz), tz)


def _task(owner: User, member: Member, title: str, *, kind: str = "assigned", status: str = "sent",
          due_at: datetime | None = None, visibility: str = "team", **extra: Any) -> Task:
    from z_devices.task_due import set_due_at

    task = Task(owner=owner, member=member, title=title, kind=kind, status=status, visibility=visibility, **extra)
    set_due_at(task, due_at)
    task.save()
    TaskPerson.objects.create(task=task, member=member, position=0)
    return task


_TIME_KEYS = {"server_time", "since", "started_at", "last_seen_at", "at"}
_SECONDS_KEYS = {"worked_seconds", "break_seconds"}


def _mask(value: Any, top: bool = True) -> Any:
    """The body with the clock taken out (golden comparisons): every timestamp -> "<time>", the running work seconds ->
    "<n>", and the top-level `date` / `live_head` -> "<date>" / "<head>" (each checked by its own test)."""
    if isinstance(value, list):
        return [_mask(v, False) for v in value]
    if not isinstance(value, dict):
        return value
    out = {}
    for k, v in value.items():
        if v is not None and k in _TIME_KEYS:
            out[k] = "<time>"
        elif v is not None and k in _SECONDS_KEYS:
            out[k] = "<n>"
        elif top and k == "date":
            out[k] = "<date>"
        elif top and k == "live_head" and v is not None:
            out[k] = "<head>"
        else:
            out[k] = _mask(v, False)
    return out


def _free_plan_with_everything(owner: User) -> None:
    """Worst case for the query ceiling: the owner has no subscription (one more read for the free plan), and the free
    plan switches on everything the paid plan does (so no part of the answer is skipped)."""
    from z_auth.models import Subscription

    paid = Plan.objects.get(code="businesses")
    Plan.objects.filter(code=Plan.FREE).update(
        modules=paid.modules, max_devices=paid.max_devices, history_days=paid.history_days,
        chat_history_days=paid.chat_history_days, file_max_mb=paid.file_max_mb)
    Subscription.objects.filter(owner=owner).delete()


def _working_pc(device: Device, since_min: int = 60, state: str = "working", worked: int = 3000,
                on_break: int = 600) -> Device:
    now = _now()
    Device.objects.filter(pk=device.pk).update(
        last_seen_at=now, work_state=state, work_since=now - timedelta(minutes=since_min), worked_seconds=worked,
        break_seconds=on_break, work_updated_at=now, hostname=device.hostname)
    device.refresh_from_db()
    return device


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class _Case(TestCase):
    def setUp(self) -> None:
        from django.core.cache import cache

        cache.clear()
        switch.clear_cache()
        versions.clear_cache()
        self.c = make_company("acme")
        self.other = make_company("other")
        self.owner = self.c.owner
        self.karan = self.c.member
        self.priya = Member.objects.create(owner=self.owner, name="Priya Nair", email="priya@acme.in")
        self.pc = Device.objects.get(owner=self.owner, member=self.karan)
        self.api = APIClient()

    def member_get(self, token: str | None = None, **headers: Any) -> Any:
        return self.api.get(MEMBER_TODAY, HTTP_AUTHORIZATION=f"Member {token or self.c.member_token}", **headers)

    def owner_get(self, token: str | None = None, **headers: Any) -> Any:
        return self.api.get(OWNER_TODAY, HTTP_AUTHORIZATION=f"Token {token or self.c.owner_token}", **headers)

    def ok(self, response: Any) -> dict[str, Any]:
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()


# --- H1 ---------------------------------------------------------------------------------------------------------------


class MemberTodayTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        now = _now()
        start = _today_start()
        _working_pc(self.pc)
        WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan, state="working",
                               at=max(start, now - timedelta(minutes=50)))
        WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan, state="on_break", reason="Lunch",
                               at=max(start, now - timedelta(minutes=40)))
        WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan, state="working",
                               at=max(start, now - timedelta(minutes=30)))
        # Yesterday's work never counts.
        WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan, state="on_break",
                               at=start - timedelta(hours=3))

    def test_the_answer_has_the_contract_shape(self) -> None:
        data = self.ok(self.member_get())
        self.assertEqual(list(data), ["date", "server_time", "live_head", "me", "company", "day", "pc", "tasks",
                                      "chats", "files_send", "work"])
        self.assertEqual(data["me"], {"member_id": self.karan.pk, "name": "Karan Acme", "first_name": "Karan",
                                      "picture": None})
        self.assertEqual(data["company"]["owner_name"], "Ananya Acme")
        self.assertEqual(data["company"]["owner_first_name"], "Ananya")
        self.assertEqual(data["files_send"], "none")
        self.assertEqual(data["pc"]["name"], self.pc.hostname)
        self.assertTrue(data["pc"]["online"])
        day = data["day"]
        self.assertEqual(list(day), ["state", "since", "started_at", "worked_seconds", "break_seconds", "breaks",
                                     "working_today", "holiday_today", "leave_today"])
        self.assertEqual((day["state"], day["breaks"]), ("working", 1))
        self.assertGreaterEqual(day["worked_seconds"], 3000 + 3600 - 5)  # settled + the stretch still running
        self.assertEqual(day["break_seconds"], 600)
        self.assertIsNotNone(day["started_at"])
        self.assertEqual(data["date"], timezone.localdate(_now(), work_zone()).isoformat())
        self.assertEqual(data["tasks"], {"open": 0, "due_today": 0, "late": 0, "waiting_ok": 0, "personal_open": 0,
                                         "top": []})
        self.assertEqual(data["chats"], {"unread_chats": 0, "unread_lines": 0, "top": []})
        # v2.0 V1: `work` from the same numbers as `day` (and W1).
        self.assertEqual(data["work"], {"pc_linked": True, "pc_online": True, "state": "working",
                                        "since": day["since"], "worked_seconds": data["work"]["worked_seconds"],
                                        "break_seconds": 600})
        self.assertGreaterEqual(data["work"]["worked_seconds"], 3000 + 3600 - 5)

    def test_golden_body(self) -> None:
        from z_devices import work_rules

        from .services import company_name

        tz = work_zone()
        today = timezone.localdate(_now(), tz)
        tomorrow = today + timedelta(days=1)
        task = _task(self.owner, self.karan, "Update the BluePeak pitch deck cover", status="progress",
                     due_at=timezone.make_aware(datetime.combine(tomorrow, time(15, 30)), tz))
        task.refresh_from_db()
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])
        chat.post(group, "Hero v3 is up. Can you check the spacing?", self.priya, group.people.get(member=self.priya))
        data = self.ok(self.member_get())
        self.assertEqual(_mask(data), {
            "date": "<date>", "server_time": "<time>", "live_head": "<head>",
            "me": {"member_id": self.karan.pk, "name": "Karan Acme", "first_name": "Karan", "picture": None},
            "company": {"name": company_name(self.owner), "owner_name": "Ananya Acme", "owner_first_name": "Ananya"},
            "day": {"state": "working", "since": "<time>", "started_at": "<time>", "worked_seconds": "<n>",
                    "break_seconds": "<n>", "breaks": 1,
                    "working_today": work_rules._merge([])["days"][today.weekday()] == "1",
                    "holiday_today": None, "leave_today": None},
            "pc": {"name": self.pc.hostname, "online": True, "last_seen_at": "<time>"},
            "tasks": {"open": 1, "due_today": 0, "late": 0, "waiting_ok": 0, "personal_open": 0, "top": [{
                "id": task.pk, "rev": task.rev, "kind": "assigned", "visibility": "team",
                "title": "Update the BluePeak pitch deck cover", "due": {"date": tomorrow.isoformat(), "time": "15:30"},
                "priority": "normal", "status": "progress", "from": "owner", "late": False, "unread": 0}]},
            "chats": {"unread_chats": 1, "unread_lines": 1, "top": [{
                "key": f"g{group.pk}", "kind": "group", "id": group.pk, "name": "Design", "unread": 1, "last": {
                    "by": {"kind": "member", "member_id": self.priya.pk, "first_name": "Priya"},
                    "text": "Hero v3 is up. Can you check the spacing?", "at": "<time>", "has_file": False,
                    "kind": "text"}}]},
            "files_send": "none",
            "work": {"pc_linked": True, "pc_online": True, "state": "working", "since": "<time>",
                     "worked_seconds": "<n>", "break_seconds": "<n>"},
        })
        self.assertEqual(data["date"], today.isoformat())

    def test_due_today_follows_the_due_the_client_shows_when_the_pair_is_stale(self) -> None:
        # X-19: an older writer moved `due_at` alone; `due` (due_of) follows `due_at`, and so must `due_today`.
        from z_devices.task_due import compose

        today = timezone.localdate(_now(), work_zone())
        tomorrow = today + timedelta(days=1)
        moved_away = _task(self.owner, self.karan, "Was today", due_at=compose(today, time(18, 0)))
        moved_in = _task(self.owner, self.karan, "Now today", due_at=compose(tomorrow, time(18, 0)))
        Task.objects.filter(pk=moved_away.pk).update(due_at=compose(tomorrow, time(18, 0)))  # pair still says today
        Task.objects.filter(pk=moved_in.pk).update(due_at=compose(today, time(18, 0)))  # pair still says tomorrow
        tasks = self.ok(self.member_get())["tasks"]
        self.assertEqual(tasks["due_today"], 1)
        dues = {t["id"]: t["due"]["date"] for t in tasks["top"]}
        self.assertEqual(dues, {moved_in.pk: today.isoformat(), moved_away.pk: tomorrow.isoformat()})

    def test_holiday_and_leave_today(self) -> None:
        today = timezone.localdate(_now(), work_zone())
        Holiday.objects.create(owner=self.owner, name="Diwali", date=today)
        Leave.objects.create(owner=self.owner, member=self.karan, date=today, half=True, status="approved")
        day = self.ok(self.member_get())["day"]
        self.assertEqual((day["holiday_today"], day["leave_today"], day["working_today"]), ("Diwali", "half", False))

    def test_a_pc_not_heard_from_since_yesterday_has_not_started_today(self) -> None:
        Device.objects.filter(pk=self.pc.pk).update(work_updated_at=_today_start() - timedelta(minutes=5),
                                                    last_seen_at=_today_start() - timedelta(minutes=5))
        data = self.ok(self.member_get())
        self.assertEqual((data["day"]["state"], data["day"]["worked_seconds"], data["day"]["since"]),
                         ("not_started", 0, None))
        self.assertFalse(data["pc"]["online"])

    def test_no_pc_and_a_revoked_pc(self) -> None:
        Device.objects.filter(pk=self.pc.pk).update(is_revoked=True)
        data = self.ok(self.member_get())
        self.assertIsNone(data["pc"])
        self.assertEqual(data["day"]["state"], "not_started")

    def test_tasks_counts_and_top_three_by_due(self) -> None:
        now = _now()
        late = _task(self.owner, self.karan, "Late one", due_at=now - timedelta(hours=30))
        tomorrow = _task(self.owner, self.karan, "Tomorrow", due_at=now + timedelta(days=1), status="progress")
        no_due = _task(self.owner, self.karan, "No due")
        mine = _task(self.owner, self.karan, "My own", kind="personal", status="todo", visibility="private",
                     created_by="member", created_by_member=self.karan, due_at=now + timedelta(days=3))
        _task(self.owner, self.karan, "Waiting", status="review")
        _task(self.owner, self.karan, "Approved", status="approved")
        _task(self.owner, self.priya, "Priya's", due_at=now - timedelta(days=1))  # not Karan's
        _task(self.owner, self.priya, "Priya's own", kind="personal", status="todo", visibility="private",
              created_by="member", created_by_member=self.priya)
        tasks = self.ok(self.member_get())["tasks"]
        self.assertEqual((tasks["open"], tasks["late"], tasks["waiting_ok"], tasks["personal_open"]), (4, 1, 1, 1))
        self.assertEqual([t["id"] for t in tasks["top"]], [late.pk, tomorrow.pk, mine.pk])
        first = tasks["top"][0]
        self.assertEqual(list(first), ["id", "rev", "kind", "visibility", "title", "due", "priority", "status", "from",
                                       "late", "unread"])
        self.assertEqual((first["from"], tasks["top"][2]["from"]), ("owner", "self"))
        self.assertEqual([t["late"] for t in tasks["top"]], [True, False, False])  # v2.0 V1
        self.assertEqual(tasks["top"][1]["status"], "progress")
        self.assertIsNotNone(first["due"]["date"])
        self.assertNotIn(no_due.pk, [t["id"] for t in tasks["top"]])

    def test_due_today_counts_tasks_due_in_todays_work_day(self) -> None:
        today = timezone.localdate(_now(), work_zone())
        task = Task(owner=self.owner, member=self.karan, title="Today", due_date=today, due_time=None)
        from z_devices.task_due import compose

        task.due_at = compose(today, None)
        task.save()
        TaskPerson.objects.create(task=task, member=self.karan, position=0)
        tasks = self.ok(self.member_get())["tasks"]
        self.assertEqual((tasks["open"], tasks["due_today"], tasks["late"]), (1, 1, 0))
        self.assertEqual(tasks["top"][0]["due"], {"date": today.isoformat(), "time": None})

    def test_chats_admin_group_and_direct_newest_two(self) -> None:
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])
        # Karan's own line never counts (and posting marks the chat read for him), so it goes first.
        chat.post(group, "my own line never counts", self.karan, group.people.get(member=self.karan))
        chat.post(group, "Hero v3 is up. Can you check the spacing?", self.priya, group.people.get(member=self.priya))
        chat.post(group, "Second line", self.priya, group.people.get(member=self.priya))
        Message.objects.create(owner=self.owner, member=self.karan, title="Note", body="Please send the deck",
                               read_by_owner=True)
        Message.objects.create(owner=self.owner, member=self.karan, title="Email only", body="x", read_by_owner=True,
                               channel="email")  # never in the PC's chat
        direct, row = chat.start_direct(self.karan, self.priya.pk)
        line = chat.post(direct, "x" * 300, self.priya, direct.people.get(member=self.priya))
        ChatMessage.objects.filter(pk=line.pk).update(created_at=_now() + timedelta(seconds=5))
        chats = self.ok(self.member_get())["chats"]
        self.assertEqual((chats["unread_chats"], chats["unread_lines"]), (3, 4))
        self.assertEqual([(t["kind"], t["id"]) for t in chats["top"]], [("direct", direct.pk), ("admin", None)])
        direct_row, admin = chats["top"]
        self.assertEqual(direct_row["name"], "Priya Nair")
        self.assertEqual(len(direct_row["last"]["text"]), 120)
        self.assertEqual(direct_row["last"]["by"], {"kind": "member", "member_id": self.priya.pk, "first_name": "Priya"})
        self.assertEqual(admin, {"key": "admin", "kind": "admin", "id": None, "name": "Ananya Acme", "unread": 1,
                                 "last": {"by": {"kind": "owner", "member_id": None, "first_name": "Ananya"},
                                          "text": "Please send the deck", "at": admin["last"]["at"],
                                          "has_file": False, "kind": "text"}})
        self.assertEqual(direct_row["key"], f"d{direct.pk}")  # v2.0 V1
        # Reading the direct chat drops it; the group's `last` is its newest unread line.
        direct.people.filter(member=self.karan).update(last_read_at=_now() + timedelta(seconds=10))  # its line is +5 s
        chats = self.ok(self.member_get())["chats"]
        self.assertEqual([t["kind"] for t in chats["top"]], ["admin", "group"])
        self.assertEqual(chats["top"][1]["last"]["text"], "Second line")
        self.assertEqual(chats["top"][1]["unread"], 2)  # the group's system line and Karan's own never count

    def test_a_file_line_shows_its_name_and_a_voice_note_says_so(self) -> None:
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])
        prow = group.people.get(member=self.priya)
        line = chat.post(group, "photo", self.priya, prow)
        ChatFile.objects.create(owner=self.owner, by_member=self.priya, name="Hero-v3.png", size=10, kind="image",
                                chat_line=line, holder="d1")
        top = self.ok(self.member_get())["chats"]["top"][0]
        self.assertEqual((top["last"]["text"], top["last"]["has_file"]), ("Hero-v3.png", True))
        voice = chat.post(group, "voice", self.priya, prow)
        ChatMessage.objects.filter(pk=voice.pk).update(created_at=_now() + timedelta(seconds=2))
        ChatFile.objects.create(owner=self.owner, by_member=self.priya, name="Voice note.webm", size=10, kind="audio",
                                duration_s=12, chat_line=voice, holder="d1")
        top = self.ok(self.member_get())["chats"]["top"][0]
        self.assertEqual(top["last"]["text"], "Voice note")

    def test_only_the_members_own_data(self) -> None:
        group = chat.create_group(self.owner, "Sales", "", [self.priya.pk])  # Karan isn't in it
        chat.post(group, "sales only", None)
        Message.objects.create(owner=self.owner, member=self.priya, title="For Priya", body="private")
        _task(self.owner, self.priya, "Priya's task")
        WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.priya, state="on_break",
                               at=_now() - timedelta(minutes=1))
        data = self.ok(self.member_get())
        text = json.dumps(data)
        for secret in ("sales only", "For Priya", "private", "Priya's task"):
            self.assertNotIn(secret, text)
        self.assertEqual(data["chats"]["unread_chats"], 0)
        self.assertEqual(data["day"]["breaks"], 1)

    def test_left_and_ended_chats(self) -> None:
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])
        chat.post(group, "before I left", self.priya, group.people.get(member=self.priya))
        ConversationMember.objects.filter(conversation=group, member=self.karan).update(left_at=_now())
        line = chat.post(group, "after I left", self.priya, group.people.get(member=self.priya))
        ChatMessage.objects.filter(pk=line.pk).update(created_at=_now() + timedelta(seconds=3))
        chats = self.ok(self.member_get())["chats"]
        self.assertEqual(chats["unread_lines"], 1)
        self.assertEqual(chats["top"][0]["last"]["text"], "before I left")

    def test_plans_without_work_hours_or_team_chat(self) -> None:
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])
        chat.post(group, "hello", self.priya, group.people.get(member=self.priya))
        Message.objects.create(owner=self.owner, member=self.karan, title="Note", body="admin line")
        _task(self.owner, self.karan, "A task")
        Plan.objects.filter(code="businesses").update(modules=["usb_alerts"])
        data = self.ok(self.member_get())
        self.assertIsNone(data["day"])
        self.assertIsNone(data["work"])  # v2.0 V1: no work hours module
        self.assertEqual(data["tasks"], {"open": 0, "due_today": 0, "late": 0, "waiting_ok": 0, "personal_open": 0,
                                         "top": []})
        self.assertEqual([t["kind"] for t in data["chats"]["top"]], ["admin"])  # the admin chat needs no module
        self.assertIsNone(data["live_head"])  # no team chat = nothing to stream (ticket `plan`)

    def test_live_head_is_the_tickets_head_and_null_when_live_is_off(self) -> None:
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk])  # writes outbox rows
        self.assertTrue(LiveEvent.objects.exists())
        data = self.ok(self.member_get())
        ticket = self.api.post("/api/live/ticket/", HTTP_AUTHORIZATION=f"Member {self.c.member_token}").json()
        self.assertEqual(data["live_head"], ticket["head"])
        switch.set_mode(self.owner, "off")
        self.assertIsNone(self.ok(self.member_get())["live_head"])
        with self.settings(ZINWE_LIVE_ENABLED=False):
            self.assertIsNone(self.ok(self.member_get())["live_head"])
        self.assertIsNotNone(group)

    def test_live_head_is_read_before_the_other_reads(self) -> None:
        with CaptureQueriesContext(connection) as ctx:
            self.ok(self.member_get())
        sql = [q["sql"] for q in ctx.captured_queries]
        head = next(i for i, s in enumerate(sql) if "z_live_liveevent" in s)
        for table in ("z_devices_device", "z_devices_task", "z_devices_worklog", "z_chat_", "z_devices_message"):
            first = next((i for i, s in enumerate(sql) if table in s), None)
            self.assertTrue(first is None or first > head, (table, sql))

    def test_an_old_app_gets_426_and_consent_is_required(self) -> None:
        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="9.0")
        versions.clear_cache()
        r = self.member_get(HTTP_X_ZINWE_APP="zinwe/1.8.0 (android; 1)")
        self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"))
        self.assertEqual(self.member_get(HTTP_X_ZINWE_APP="zinwe/9.0.0 (android; 1)").status_code, 200)
        _, token = make_session(self.karan, consent_version="", consent_at=None)
        r = self.member_get(token)
        self.assertEqual((r.status_code, r.json()["code"]), (403, "consent_required"))

    def test_only_a_member_session_gets_in(self) -> None:
        for header in (f"Token {self.c.owner_token}", f"Device {self.c.device_token}", None):
            r = self.api.get(MEMBER_TODAY, **({"HTTP_AUTHORIZATION": header} if header else {}))
            self.assertIn(r.status_code, (401, 403), header)


class MemberTodayCeilingTests(_Case):
    """§3.11: a fixed number of queries, 50 members, 200 tasks and 30 chats."""

    def test_query_ceiling(self) -> None:
        self.measure()

    def test_query_ceiling_on_the_free_plan(self) -> None:
        _free_plan_with_everything(self.owner)
        self.measure()

    def measure(self) -> None:
        now = _now()
        members = [self.priya] + [Member.objects.create(owner=self.owner, name=f"Person {i}", email=f"p{i}@acme.in")
                                  for i in range(48)]
        for i in range(30):
            people = [self.karan.pk, members[i % len(members)].pk]
            group = chat.create_group(self.owner, f"Group {i}", "", people)
            other = members[i % len(members)]
            chat.post(group, f"line {i}", other, group.people.get(member=other))
        for i in range(200):
            _task(self.owner, self.karan if i % 2 else members[i % 40], f"Task {i}",
                  due_at=now + timedelta(hours=i - 100), status="review" if i % 7 == 0 else "sent")
        for i in range(10):
            Message.objects.create(owner=self.owner, member=self.karan, title="n", body=f"note {i}")
        _working_pc(self.pc)
        # Worst case: the session's `last_used_at` is old, so the touch write runs too.
        from .models import MemberSession

        MemberSession.objects.update(last_used_at=now - timedelta(hours=1))
        # Real apps always send `X-Zinwe-App`, and a cold per-process rule cache reads AppVersionRule once more.
        versions.clear_cache()
        with CaptureQueriesContext(connection) as ctx:
            data = self.ok(self.member_get(HTTP_X_ZINWE_APP=APP_HEADER))
        self.assertLessEqual(len(ctx.captured_queries), H1_CEILING,
                             "\n".join(q["sql"] for q in ctx.captured_queries))
        self.assertEqual(data["chats"]["unread_chats"], 31)
        self.assertEqual(len(data["tasks"]["top"]), 3)


# --- H2 ---------------------------------------------------------------------------------------------------------------


class OwnerTodayTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        now = _now()
        self.emily = Member.objects.create(owner=self.owner, name="Emily Carter", email="emily@acme.in")
        self.sam = Member.objects.create(owner=self.owner, name="Sam Out", email="sam@acme.in")
        self.lea = Member.objects.create(owner=self.owner, name="Lea Leave", email="lea@acme.in")
        self.nopc = Member.objects.create(owner=self.owner, name="Neha NoPC", email="neha@acme.in")
        Member.objects.create(owner=self.owner, name="Gone Person", email="gone@acme.in", is_active=False)
        _working_pc(self.pc)  # Karan working
        emily_pc, _ = make_device(self.owner, self.emily, "KC-PM-LAPTOP-01")
        _working_pc(emily_pc, since_min=10, state="on_break")
        self.ask = WorkLog.objects.create(owner=self.owner, device=emily_pc, member=self.emily, state="on_break",
                                          reason="Lunch", note="back by 2", at=now - timedelta(minutes=10),
                                          approval="pending")
        WorkLog.objects.create(owner=self.owner, device=emily_pc, member=self.emily, state="on_break",
                               at=max(_today_start(), now - timedelta(minutes=90)))
        priya_pc, _ = make_device(self.owner, self.priya, "PRIYA-PC")
        Device.objects.filter(pk=priya_pc.pk).update(last_seen_at=now, work_state="not_started",
                                                     work_updated_at=now)
        sam_pc, _ = make_device(self.owner, self.sam, "SAM-PC")
        _working_pc(sam_pc, state="ended")
        lea_pc, _ = make_device(self.owner, self.lea, "LEA-PC")
        Device.objects.filter(pk=lea_pc.pk).update(last_seen_at=now - timedelta(hours=2))
        self.pcs = {"emily": emily_pc, "priya": priya_pc, "sam": sam_pc, "lea": lea_pc}
        Leave.objects.create(owner=self.owner, member=self.lea, date=timezone.localdate(now, work_zone()),
                             status="approved")
        # The second company's PC is never counted; neither is a revoked one.
        Device.objects.filter(pk=Device.objects.get(owner=self.owner, member__isnull=True).pk).update(
            last_seen_at=now)
        revoked, _ = make_device(self.owner, self.sam, "OLD-PC")
        Device.objects.filter(pk=revoked.pk).update(is_revoked=True, last_seen_at=now)

    def test_the_answer_has_the_contract_shape(self) -> None:
        data = self.ok(self.owner_get())
        self.assertEqual(list(data), ["date", "server_time", "live_head", "offline_after_s", "counts", "needs_you",
                                      "alerts", "team", "team_more", "app_adoption"])
        self.assertEqual(data["counts"], {
            "members": 6, "working": 1, "on_break": 1, "not_started": 1, "logged_out": 1, "on_leave": 1,
            "pcs": 6, "pcs_online": 5, "needs_you": 1, "alerts_today": 0, "tasks_to_check": 0, "tasks_late": 0,
            "unread_chats": 0,
        })
        self.assertEqual(data["needs_you"], [{
            "id": self.ask.pk, "kind": "break",
            "member": {"id": self.emily.pk, "name": "Emily Carter", "first_name": "Emily", "picture": None},
            "reason": "Lunch", "note": "back by 2", "at": data["needs_you"][0]["at"], "nth_today": 2,
            "approval": "pending",
        }])
        self.assertEqual(data["alerts"], [])
        states = [(row["member"]["name"], row["state"], row["waiting_ok"]) for row in data["team"]]
        self.assertEqual(states, [
            ("Emily Carter", "on_break", True), ("Karan Acme", "working", False), ("Priya Nair", "not_started", False),
            ("Sam Out", "logged_out", False), ("Lea Leave", "on_leave", False), ("Neha NoPC", "offline", False),
        ])
        emily = data["team"][0]
        self.assertEqual(list(emily), ["member", "device", "state", "since", "waiting_ok", "worked_seconds",
                                       "on_app"])
        self.assertEqual(emily["device"]["name"], "KC-PM-LAPTOP-01")
        self.assertTrue(emily["device"]["online"])
        self.assertIsNone(data["team"][-1]["device"])
        self.assertEqual(data["team_more"], 0)
        self.assertEqual(data["offline_after_s"], 180)

    def test_golden_body(self) -> None:
        def person(m: Member) -> dict[str, Any]:
            return {"id": m.pk, "name": m.name, "first_name": m.name.split(" ")[0], "picture": None}

        def pc(d: Device, online: bool) -> dict[str, Any]:
            return {"id": d.pk, "name": d.hostname, "online": online, "last_seen_at": "<time>"}

        data = self.ok(self.owner_get())
        self.assertEqual(_mask(data), {
            "date": "<date>", "server_time": "<time>", "live_head": "<head>", "offline_after_s": 180,
            "counts": {"members": 6, "working": 1, "on_break": 1, "not_started": 1, "logged_out": 1, "on_leave": 1,
                       "pcs": 6, "pcs_online": 5, "needs_you": 1, "alerts_today": 0, "tasks_to_check": 0,
                       "tasks_late": 0, "unread_chats": 0},
            "needs_you": [{"id": self.ask.pk, "kind": "break", "member": person(self.emily), "reason": "Lunch",
                           "note": "back by 2", "at": "<time>", "nth_today": 2, "approval": "pending"}],
            "alerts": [],
            "team": [
                {"member": person(self.emily), "device": pc(self.pcs["emily"], True), "state": "on_break",
                 "since": "<time>", "waiting_ok": True, "worked_seconds": "<n>", "on_app": False},
                {"member": person(self.karan), "device": pc(self.pc, True), "state": "working",
                 "since": "<time>", "waiting_ok": False, "worked_seconds": "<n>", "on_app": True},
                {"member": person(self.priya), "device": pc(self.pcs["priya"], True), "state": "not_started",
                 "since": None, "waiting_ok": False, "worked_seconds": "<n>", "on_app": False},
                {"member": person(self.sam), "device": pc(self.pcs["sam"], True), "state": "logged_out",
                 "since": "<time>", "waiting_ok": False, "worked_seconds": "<n>", "on_app": False},
                {"member": person(self.lea), "device": pc(self.pcs["lea"], False), "state": "on_leave",
                 "since": None, "waiting_ok": False, "worked_seconds": "<n>", "on_app": False},
                {"member": person(self.nopc), "device": None, "state": "offline", "since": None, "waiting_ok": False,
                 "worked_seconds": "<n>", "on_app": False},
            ],
            "team_more": 0,
            "app_adoption": {"on_app": 1, "members": 6},
        })

    def test_unread_chats_never_count_a_line_about_a_private_personal_task(self) -> None:
        private = _task(self.owner, self.karan, "My own", kind="personal", status="todo", visibility="private",
                        created_by="member", created_by_member=self.karan)
        Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="about my private task",
                               read_by_owner=False, read_by_member=True, about_task=private)
        self.assertEqual(self.ok(self.owner_get())["counts"]["unread_chats"], 0)
        team_task = _task(self.owner, self.karan, "Team one")
        Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="about a team task",
                               read_by_owner=False, read_by_member=True, about_task=team_task)
        self.assertEqual(self.ok(self.owner_get())["counts"]["unread_chats"], 1)

    def test_a_group_counts_while_one_member_line_is_newer_than_the_owners_read_mark(self) -> None:
        from z_chat.models import Conversation

        group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])
        chat.post(group, "unread", self.priya, group.people.get(member=self.priya))
        self.assertEqual(self.ok(self.owner_get())["counts"]["unread_chats"], 1)  # never opened by the owner
        Conversation.objects.filter(pk=group.pk).update(owner_last_read_at=_now() + timedelta(seconds=1))
        self.assertEqual(self.ok(self.owner_get())["counts"]["unread_chats"], 0)
        owners = chat.post(group, "the owner's own line", None)
        ChatMessage.objects.filter(pk=owners.pk).update(created_at=_now() + timedelta(seconds=5))
        self.assertEqual(self.ok(self.owner_get())["counts"]["unread_chats"], 0)  # the owner's line never counts
        gone = chat.post(group, "deleted", self.priya, group.people.get(member=self.priya))
        ChatMessage.objects.filter(pk=gone.pk).update(created_at=_now() + timedelta(seconds=5), deleted_at=_now())
        self.assertEqual(self.ok(self.owner_get())["counts"]["unread_chats"], 0)  # nor a deleted one
        new = chat.post(group, "new", self.priya, group.people.get(member=self.priya))
        ChatMessage.objects.filter(pk=new.pk).update(created_at=_now() + timedelta(seconds=5))
        self.assertEqual(self.ok(self.owner_get())["counts"]["unread_chats"], 1)

    def test_more_than_twenty_asks(self) -> None:
        # Asks are never pruned: only the newest 20 are listed, but the count and `waiting_ok` cover all of them.
        now = _now()
        old = WorkLog.objects.create(owner=self.owner, device=self.pcs["sam"], member=self.sam, state="ended",
                                     at=now - timedelta(days=40), approval="pending")
        for i in range(21):
            WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan, state="on_break",
                                   at=now - timedelta(minutes=20 + i), approval="pending")
        data = self.ok(self.owner_get())
        self.assertEqual(data["counts"]["needs_you"], 23)
        self.assertEqual(len(data["needs_you"]), 20)
        self.assertNotIn(old.pk, [n["id"] for n in data["needs_you"]])
        waiting = {r["member"]["id"]: r["waiting_ok"] for r in data["team"]}
        self.assertEqual((waiting[self.sam.pk], waiting[self.karan.pk], waiting[self.emily.pk]), (True, True, True))
        self.assertEqual({r["member"]["id"] for r in data["team"][:3]}, {self.sam.pk, self.karan.pk, self.emily.pk})

    def test_numbers_equal_the_dashboards(self) -> None:
        data = self.ok(self.owner_get())
        members = {m["id"]: m for m in self.api.get("/api/devices/members/",
                                                    HTTP_AUTHORIZATION=f"Token {self.c.owner_token}").json()}
        karan = next(r for r in data["team"] if r["member"]["id"] == self.karan.pk)
        self.assertAlmostEqual(karan["worked_seconds"], members[self.karan.pk]["device"]["worked_seconds"], delta=2)

    def test_alerts_tasks_and_unread_chats(self) -> None:
        now = _now()
        for i, kind in enumerate(("usb.blocked", "usb.connected", "web.blocked", "software.installed")):
            DeviceEvent.objects.create(device=self.pc, client_id=f"00000000-0000-0000-0000-00000000000{i}", type=kind,
                                       severity="warning", occurred_at=now - timedelta(minutes=10 - i))
        DeviceEvent.objects.create(device=self.pc, client_id="00000000-0000-0000-0000-0000000000a1", type="usb.blocked",
                                   occurred_at=_today_start() - timedelta(minutes=1))  # yesterday
        _task(self.owner, self.karan, "Check me", status="review")
        _task(self.owner, self.karan, "Late", due_at=now - timedelta(hours=1))
        _task(self.owner, self.karan, "Late but done", due_at=now - timedelta(hours=1), status="approved")
        _task(self.owner, self.karan, "Private late", kind="personal", status="todo", visibility="private",
              created_by="member", created_by_member=self.karan, due_at=now - timedelta(hours=2))
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])
        chat.post(group, "hello", self.priya, group.people.get(member=self.priya))
        Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="admin reply",
                               read_by_member=True)
        Message.objects.create(owner=self.owner, member=self.emily, sender="member", body="read already",
                               read_by_member=True, read_by_owner=True)
        direct, _ = chat.start_direct(self.karan, self.priya.pk)
        chat.post(direct, "secret direct line", self.priya, direct.people.get(member=self.priya))
        data = self.ok(self.owner_get())
        counts = data["counts"]
        self.assertEqual((counts["alerts_today"], counts["tasks_to_check"], counts["tasks_late"],
                          counts["unread_chats"]), (4, 1, 1, 2))
        self.assertEqual(len(data["alerts"]), 3)
        newest = data["alerts"][0]
        self.assertEqual(list(newest), ["id", "title", "member_name", "device_name", "at"])
        self.assertTrue(newest["id"].startswith("alert-"))
        self.assertEqual((newest["member_name"], newest["device_name"]), ("Karan Acme", self.pc.hostname))
        text = json.dumps(data)
        for secret in ("secret direct line", "Private late", "hello", "admin reply"):
            self.assertNotIn(secret, text)

    def test_no_file_names(self) -> None:
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])
        line = chat.post(group, "photo", self.priya, group.people.get(member=self.priya))
        ChatFile.objects.create(owner=self.owner, by_member=self.priya, name="Salary-sheet.xlsx", size=10,
                                chat_line=line, holder="d1")
        self.assertNotIn("Salary-sheet", json.dumps(self.ok(self.owner_get())))

    def test_plans_without_work_hours_alerts_or_team_chat(self) -> None:
        Plan.objects.filter(code="businesses").update(modules=["app_usage"])
        data = self.ok(self.owner_get())
        counts = data["counts"]
        for key in ("working", "on_break", "not_started", "logged_out", "on_leave", "needs_you", "alerts_today",
                    "tasks_to_check", "tasks_late"):
            self.assertIsNone(counts[key], key)
        self.assertEqual((counts["members"], counts["pcs"]), (6, 6))
        self.assertIsNone(data["needs_you"])
        self.assertIsNone(data["alerts"])
        self.assertIsNone(data["live_head"])
        row = next(r for r in data["team"] if r["member"]["id"] == self.karan.pk)
        self.assertEqual((row["since"], row["waiting_ok"], row["worked_seconds"]), (None, None, None))
        self.assertNotEqual(row["state"], "on_leave")

    def test_the_team_is_capped(self) -> None:
        with mock.patch("z_apps.today.TEAM_MAX", 4):
            data = self.ok(self.owner_get())
        self.assertEqual((len(data["team"]), data["team_more"], data["counts"]["members"]), (4, 2, 6))
        self.assertEqual(data["team"][0]["member"]["id"], self.emily.pk)  # needs-you first

    def test_an_older_pending_ask_is_still_listed(self) -> None:
        old = WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan, state="ended",
                                     at=_today_start() - timedelta(hours=5), approval="pending")
        data = self.ok(self.owner_get())
        self.assertEqual([n["id"] for n in data["needs_you"]], [self.ask.pk, old.pk])
        self.assertEqual((data["needs_you"][1]["kind"], data["needs_you"][1]["nth_today"]), ("logout", 1))
        self.assertEqual(data["counts"]["needs_you"], 2)

    def test_live_head_is_the_tickets_head(self) -> None:
        chat.create_group(self.owner, "Design", "", [self.karan.pk])
        data = self.ok(self.owner_get())
        ticket = self.api.post("/api/live/ticket/", HTTP_AUTHORIZATION=f"Token {self.c.owner_token}").json()
        self.assertEqual(data["live_head"], ticket["head"])
        switch.set_mode(self.owner, "off")
        self.assertIsNone(self.ok(self.owner_get())["live_head"])

    def test_live_head_is_read_before_the_other_reads(self) -> None:
        with CaptureQueriesContext(connection) as ctx:
            self.ok(self.owner_get())
        sql = [q["sql"] for q in ctx.captured_queries]
        head = next(i for i, s in enumerate(sql) if "z_live_liveevent" in s)
        for table in ("z_devices_member", "z_devices_device", "z_devices_task", "z_devices_worklog", "z_chat_"):
            first = next((i for i, s in enumerate(sql) if table in s), None)
            self.assertTrue(first is None or first > head, (table, sql))

    def test_an_old_business_app_gets_426(self) -> None:
        AppVersionRule.objects.create(app="zinwe_business", platform="android", min_version="9.0")
        versions.clear_cache()
        r = self.owner_get(HTTP_X_ZINWE_APP="zinwe_business/1.8.0 (android; 1)")
        self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"))
        self.assertEqual(self.owner_get(HTTP_X_ZINWE_APP="zinwe_business/9.1 (android; 1)").status_code, 200)

    def test_only_the_owners_token_gets_in(self) -> None:
        staff = User.objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True)
        for header in (f"Member {self.c.member_token}", f"Device {self.c.device_token}",
                       f"Token {Token.objects.create(user=staff).key}", None):
            r = self.api.get(OWNER_TODAY, **({"HTTP_AUTHORIZATION": header} if header else {}))
            self.assertIn(r.status_code, (401, 403), header)
        self.api.force_login(self.owner)  # a session cookie alone is never enough
        self.assertIn(self.api.get(OWNER_TODAY).status_code, (401, 403))

    def test_another_companys_owner_sees_their_own_team_only(self) -> None:
        data = self.ok(self.owner_get(self.other.owner_token))
        self.assertEqual([r["member"]["id"] for r in data["team"]], [self.other.member.pk])
        self.assertEqual(data["counts"]["pcs"], 2)


class OwnerTodayCeilingTests(_Case):
    """§3.11: a fixed number of queries, 50 members, 200 tasks and 30 chats (and more than 20 pending asks, so the
    extra count of all of them runs too)."""

    def test_query_ceiling(self) -> None:
        self.measure()

    def test_query_ceiling_on_the_free_plan(self) -> None:
        _free_plan_with_everything(self.owner)
        self.measure()

    def measure(self) -> None:
        now = _now()
        members = [self.karan, self.priya] + [
            Member.objects.create(owner=self.owner, name=f"Person {i}", email=f"p{i}@acme.in") for i in range(48)]
        for i, m in enumerate(members[1:]):
            pc, _ = make_device(self.owner, m, f"PC-{i}")
            _working_pc(pc, state=("working", "on_break", "ended", "not_started")[i % 4])
            if i % 2 == 0:  # 25 asks: more than the 20 listed
                WorkLog.objects.create(owner=self.owner, device=pc, member=m, state="on_break", at=now,
                                       approval="pending")
            DeviceEvent.objects.create(device=pc, client_id=f"00000000-0000-0000-0000-{i:012d}", type="usb.blocked",
                                       severity="warning", occurred_at=now - timedelta(minutes=i))
            Message.objects.create(owner=self.owner, member=m, sender="member", body="hi", read_by_member=True)
        for i in range(30):
            group = chat.create_group(self.owner, f"Group {i}", "", [members[i].pk, members[i + 1].pk])
            chat.post(group, "line", members[i], group.people.get(member=members[i]))
        for i in range(200):
            _task(self.owner, members[i % 50], f"Task {i}", due_at=now + timedelta(hours=i - 100),
                  status="review" if i % 9 == 0 else "sent")
        versions.clear_cache()  # worst case: a cold rule cache with the Business app's header
        with CaptureQueriesContext(connection) as ctx:
            data = self.ok(self.owner_get(HTTP_X_ZINWE_APP=BIZ_HEADER))
        self.assertLessEqual(len(ctx.captured_queries), CEILING, "\n".join(q["sql"] for q in ctx.captured_queries))
        self.assertEqual(data["counts"]["members"], 50)
        self.assertEqual(len(data["team"]), 50)
        self.assertEqual(data["counts"]["unread_chats"], 49 + 30)
        self.assertEqual((data["counts"]["needs_you"], len(data["needs_you"])), (25, 20))
