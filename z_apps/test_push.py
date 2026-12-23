"""
BE-04 K7: phone push (contract `core.md` §5, §10.1 "Push" and "Push additions"; DECISIONS L40).

Registration and re-binding (X-04), settings (owners through NotificationPrefs), the FCM bodies (golden shapes, the
owner's data-only approval), who gets what and who is skipped, quiet hours, pacing, dead tokens, the revoke paths'
push rows, `only_if_pending`, due reminders, and the FCM sender seam.

Pushes go to `fcm.STUB` (`ZINWE_FCM_SENDER = "stub"`), sent in the request (`ZINWE_PHONE_PUSH_INLINE`, on in the test
run) once the transaction's on-commit hooks run.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import Any
from unittest import mock

from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_auth.models import User
from z_chat import services as chat
from z_devices import web_push, work_tasks
from z_devices.models import (Device, DeviceEvent, Holiday, Leave, Member, Message, NotificationPrefs, Task,
                              WorkLog, WorkSchedule)
from z_devices.services import deactivate_member, send_message
from z_devices.work_time import work_zone
from z_live import events

from . import fcm, member_feed, push, revoke, services, versions
from ._testing import make_company, make_session
from .models import AppVersionRule, MemberAppAccess, MemberSession, PushDevice, PushPrefs, PushSent

DEVICE = "/api/push/device/"
SETTINGS = "/api/push/settings/"
PHONE = "zinwe/1.7.0 (android; 42)"
BIZ = "zinwe_business/1.7.0 (android; 17)"


def local(day: int, hour: int, minute: int = 0) -> datetime:
    """December 2026 in the work zone (Wed 9 Dec is a working day by the default Mon–Sat 10:00–19:00)."""
    return timezone.make_aware(datetime(2026, 12, day, hour, minute), work_zone(None))


@override_settings(ZINWE_FCM_SENDER="stub")
class _Case(TestCase):
    def setUp(self) -> None:
        from django.core.cache import cache

        cache.clear()  # DRF throttles
        fcm.STUB.clear()
        push.clear_pacing()
        versions.clear_cache()
        self.c = make_company("acme")
        self.owner, self.karan = self.c.owner, self.c.member
        self.priya = Member.objects.create(owner=self.owner, name="Priya Shah", email="priya@acme.in")
        self.karan_session = MemberSession.objects.get(member=self.karan)
        _, self.priya_token = make_session(self.priya)
        self.priya_session = MemberSession.objects.get(member=self.priya)

    # --- helpers ------------------------------------------------------------------------------------------------

    def api(self, auth: str, app: str | None = PHONE) -> APIClient:
        client = APIClient()
        extra = {"HTTP_AUTHORIZATION": auth}
        if app:
            extra["HTTP_X_ZINWE_APP"] = app
        client.credentials(**extra)
        return client

    def member_phone(self, token: str, install: str, fcm_token: str) -> Any:
        r = self.api(f"Member {token}").put(DEVICE, {"app": "zinwe", "install_id": install, "fcm_token": fcm_token,
                                                     "app_version": "1.7.0", "locale": "en-IN"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return r

    def owner_phone(self, install: str = "biz-1", fcm_token: str = "tok-owner") -> Any:
        r = self.api(f"Token {self.c.owner_token}", BIZ).put(
            DEVICE, {"app": "zinwe_business", "install_id": install, "fcm_token": fcm_token}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        return r

    def phones(self) -> None:
        self.member_phone(self.c.member_token, "karan-phone", "tok-karan")
        self.member_phone(self.priya_token, "priya-phone", "tok-priya")

    def sent(self) -> list[dict[str, Any]]:
        return list(fcm.STUB.sent)

    def tokens(self) -> list[str]:
        return [m["token"] for m in fcm.STUB.sent]

    def committed(self, fn: Any, *args: Any, **kw: Any) -> Any:
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                return fn(*args, **kw)


# --- registration (core §5.1) ------------------------------------------------------------------------------------------


class RegisterTests(_Case):
    def test_a_member_phone_is_bound_to_its_session(self) -> None:
        body = self.member_phone(self.c.member_token, "karan-phone", "tok-karan").json()
        row = PushDevice.objects.get()
        self.assertEqual(body["id"], row.pk)
        self.assertEqual((row.app, row.subject, row.member, row.session, row.user, row.owner, row.platform,
                          row.app_version, row.locale),
                         ("zinwe", f"m{self.karan.pk}", self.karan, self.karan_session, None, self.owner, "android",
                          "1.7.0", "en-IN"))
        self.assertEqual(body["settings"], {"enabled": True,
                                            "kinds": {"chat": True, "task": True, "approval": True, "alert": True},
                                            "quiet": {"mode": "work_hours", "start": "20:00", "end": "08:00",
                                                      "ring": ["task_high"]},
                                            "preview": True})

    def test_an_owner_phone_is_bound_to_the_owner(self) -> None:
        self.owner_phone()
        row = PushDevice.objects.get()
        self.assertEqual((row.app, row.subject, row.member, row.session, row.user),
                         ("zinwe_business", f"o{self.owner.pk}", None, None, self.owner))

    def test_the_app_must_match_the_token_kind(self) -> None:
        r = self.api(f"Member {self.c.member_token}").put(
            DEVICE, {"app": "zinwe_business", "install_id": "x", "fcm_token": "t"}, format="json")
        self.assertEqual((r.status_code, list(r.json())), (400, ["app"]))
        r = self.api(f"Token {self.c.owner_token}", BIZ).put(
            DEVICE, {"app": "zinwe", "install_id": "x", "fcm_token": "t"}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertFalse(PushDevice.objects.exists())

    def test_every_upsert_rebinds_the_row_to_the_caller(self) -> None:  # X-04
        self.member_phone(self.c.member_token, "shared-phone", "tok-1")
        self.member_phone(self.priya_token, "shared-phone", "tok-2")
        row = PushDevice.objects.get()
        self.assertEqual((row.member, row.session, row.subject, row.fcm_token),
                         (self.priya, self.priya_session, f"m{self.priya.pk}", "tok-2"))
        line = self.committed(send_message, self.owner, self.karan, title="", severity="info", body="for Karan only")
        self.committed(events.admin_line_new, line)
        self.assertEqual(self.sent(), [])  # the first person gets nothing more

    def test_a_token_saved_elsewhere_moves_here(self) -> None:
        self.member_phone(self.c.member_token, "old-install", "tok-k")
        self.member_phone(self.c.member_token, "new-install", "tok-k")
        self.assertEqual(list(PushDevice.objects.values_list("install_id", flat=True)), ["new-install"])

    def test_delete_removes_only_the_callers_row(self) -> None:
        self.phones()
        r = self.api(f"Member {self.c.member_token}").delete(
            DEVICE, {"app": "zinwe", "install_id": "priya-phone"}, format="json")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(PushDevice.objects.count(), 2)
        r = self.api(f"Member {self.c.member_token}").delete(
            DEVICE, {"app": "zinwe", "install_id": "karan-phone"}, format="json")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(list(PushDevice.objects.values_list("install_id", flat=True)), ["priya-phone"])

    def test_delete_works_without_consent_and_below_the_minimum_version(self) -> None:
        self.member_phone(self.c.member_token, "karan-phone", "tok-karan")
        MemberSession.objects.filter(member=self.karan).update(consent_version="old")
        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="9.0")
        versions.clear_cache()
        api = self.api(f"Member {self.c.member_token}", "zinwe/1.0 (android; 1)")
        self.assertEqual(api.put(DEVICE, {"app": "zinwe", "install_id": "k", "fcm_token": "t"},
                                 format="json").status_code, 426)
        self.assertEqual(api.delete(DEVICE, {"app": "zinwe", "install_id": "karan-phone"}, format="json").status_code,
                         204)
        self.assertFalse(PushDevice.objects.exists())
        current = self.api(f"Member {self.c.member_token}", "zinwe/9.0 (android; 9)")
        r = current.put(DEVICE, {"app": "zinwe", "install_id": "k", "fcm_token": "t"}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "consent_required"))

    def test_a_pc_token_is_refused(self) -> None:
        r = self.api(f"Device {self.c.device_token}").put(
            DEVICE, {"app": "zinwe", "install_id": "x", "fcm_token": "t"}, format="json")
        self.assertIn(r.status_code, (401, 403))

    def test_an_owner_keeps_at_most_ten_phones(self) -> None:
        for i in range(12):
            self.owner_phone(f"biz-{i}", f"tok-{i}")
        self.assertEqual(PushDevice.objects.filter(user=self.owner).count(), 10)


# --- settings (core §5.1) ----------------------------------------------------------------------------------------------


class SettingsTests(_Case):
    def test_member_defaults_and_changes(self) -> None:
        api = self.api(f"Member {self.c.member_token}")
        r = api.patch(SETTINGS, {"kinds": {"chat": False, "alert": False},
                                 "quiet": {"mode": "custom", "start": "22:00", "end": "07:00"}, "preview": False},
                      format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json(), {"enabled": True,
                                    "kinds": {"chat": False, "task": True, "approval": True, "alert": False},
                                    "quiet": {"mode": "custom", "start": "22:00", "end": "07:00",
                                              "ring": ["task_high"]}, "preview": False})
        self.assertEqual(api.get(SETTINGS).json(), r.json())
        row = PushPrefs.objects.get()
        self.assertEqual((row.member, row.owner), (self.karan, None))
        # Priya's are her own.
        self.assertTrue(self.api(f"Member {self.priya_token}").get(SETTINGS).json()["kinds"]["chat"])

    def test_bad_settings(self) -> None:
        api = self.api(f"Member {self.c.member_token}")
        for body in ({"kinds": {"sms": True}}, {"quiet": {"mode": "always"}}, {"quiet": {"start": "25:00"}},
                     {"kinds": {"chat": "maybe"}}):
            self.assertEqual(api.patch(SETTINGS, body, format="json").status_code, 400, body)
        self.assertFalse(PushPrefs.objects.exists())

    def test_owner_kinds_are_the_browser_switches(self) -> None:
        api = self.api(f"Token {self.c.owner_token}", BIZ)
        self.assertEqual(api.get(SETTINGS).json(), {
            "enabled": True, "kinds": {"chat": True, "task": True, "approval": True, "alert": True},
            "quiet": {"mode": "off", "start": "20:00", "end": "08:00", "ring": ["alert"]}, "preview": True})
        r = api.patch(SETTINGS, {"kinds": {"chat": False, "alert": False}, "quiet": {"mode": "work_hours"}},
                      format="json")
        self.assertEqual((r.json()["kinds"]["chat"], r.json()["kinds"]["alert"], r.json()["quiet"]["mode"]),
                         (False, False, "work_hours"))
        prefs = NotificationPrefs.objects.get(owner=self.owner)
        self.assertEqual((prefs.chat, prefs.alerts), (False, NotificationPrefs.AlertLevel.OFF))
        api.patch(SETTINGS, {"kinds": {"alert": True}}, format="json")
        prefs.refresh_from_db()
        self.assertEqual(prefs.alerts, NotificationPrefs.AlertLevel.WARNING)
        NotificationPrefs.objects.filter(owner=self.owner).update(alerts=NotificationPrefs.AlertLevel.CRITICAL)
        api.patch(SETTINGS, {"kinds": {"alert": True}}, format="json")
        prefs.refresh_from_db()
        self.assertEqual(prefs.alerts, NotificationPrefs.AlertLevel.CRITICAL)  # a chosen level is kept

    @override_settings(ZINWE_FCM_SENDER="", ZINWE_FCM_PROJECT_ID="", ZINWE_FCM_SERVICE_ACCOUNT_FILE="")
    def test_enabled_false_until_firebase_is_configured(self) -> None:
        self.assertFalse(self.api(f"Member {self.c.member_token}").get(SETTINGS).json()["enabled"])
        self.assertFalse(self.api(f"Member {self.c.member_token}").get("/api/member/me/").json()["push"]["enabled"])
        self.phones()
        line = self.committed(send_message, self.owner, self.karan, title="", severity="info", body="hi")
        self.committed(events.admin_line_new, line)
        self.assertEqual(self.sent(), [])

    def test_me_says_push_is_on(self) -> None:
        self.assertTrue(self.api(f"Member {self.c.member_token}").get("/api/member/me/").json()["push"]["enabled"])


# --- FCM bodies (core §5.4, §5.5) --------------------------------------------------------------------------------------


class MessageShapeTests(TestCase):
    def test_a_chat_push(self) -> None:
        item = push.Item("chat", "chat-12-10241", "Karan · Design team", "Can you check the logo?", "/chat/g/12",
                         "chat-g12")
        self.assertEqual(push.fcm_message("tok", "m34", item, quiet=False, preview=True, cursor="10241"), {
            "token": "tok",
            "android": {"priority": "high", "ttl": "14400s", "collapse_key": "chat-g12",
                        "notification": {"channel_id": "chat", "tag": "chat-g12", "title": "Karan · Design team",
                                         "body": "Can you check the logo?"}},
            "data": {"v": "1", "kind": "chat", "id": "chat-12-10241", "link": "/chat/g/12", "cursor": "10241",
                     "subject": "m34"},
        })

    def test_quiet_preview_off_and_rings(self) -> None:
        item = push.Item("task", "taskev-1-2", "New task from Ananya", "Ship it", "/tasks/1", "task-1")
        quiet = push.fcm_message("tok", "m1", item, quiet=True, preview=False)
        self.assertEqual(quiet["android"]["priority"], "normal")
        self.assertEqual((quiet["android"]["notification"]["channel_id"], quiet["android"]["notification"]["body"]),
                         ("quiet", "Task updated"))
        ringing = push.fcm_message("tok", "m1", push.Item(**{**item.__dict__, "rings": True}), quiet=True, preview=True)
        self.assertEqual((ringing["android"]["priority"], ringing["android"]["notification"]["channel_id"]),
                         ("high", "task"))

    def test_the_owner_approval_is_data_only(self) -> None:
        item = push.Item("approval", "approval-981", "Karan wants to take a break", "Lunch · back by 2",
                         "/app/activity?member=34", "approval-981",
                         approval={"type": "break", "id": 981, "actions": ["approve", "decline"]})
        msg = push.fcm_message("tok", "o12", item, quiet=False, preview=True, cursor="10241")
        self.assertEqual(msg, {
            "token": "tok",
            "android": {"priority": "high", "ttl": "14400s", "collapse_key": "approval-981"},
            "data": {"v": "1", "kind": "approval", "id": "approval-981", "link": "/app/activity?member=34",
                     "cursor": "10241", "subject": "o12", "channel": "approval", "title": "Karan wants to take a break",
                     "body": "Lunch · back by 2",
                     "approval": "{\"type\":\"break\",\"id\":981,\"actions\":[\"approve\",\"decline\"]}"},
        })
        self.assertNotIn("notification", msg["android"])
        self.assertTrue(all(isinstance(v, str) for v in msg["data"].values()))  # FCM data values are strings
        quiet = push.fcm_message("tok", "o12", item, quiet=True, preview=False)
        self.assertEqual((quiet["data"]["channel"], quiet["data"]["body"]), ("quiet", "New request"))


# --- member pushes (core §5.2) -----------------------------------------------------------------------------------------


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class MemberPushTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.phones()
        self.group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])

    def test_a_group_line_reaches_everyone_but_the_sender(self) -> None:
        line = chat.post(self.group, "Can you check the logo?", self.karan, self.group.people.get(member=self.karan))
        self.committed(events.chat_line_new, line)
        self.assertEqual(self.tokens(), ["tok-priya"])
        msg = self.sent()[0]
        self.assertEqual(msg["android"]["notification"]["title"], "Karan Acme · Design")
        self.assertEqual(msg["android"]["notification"]["body"], "Can you check the logo?")
        self.assertEqual((msg["data"]["id"], msg["data"]["link"], msg["android"]["collapse_key"]),
                         (f"chat-{self.group.pk}-{line.pk}", f"/chat/g/{self.group.pk}", f"chat-g{self.group.pk}"))

    def test_an_owner_line_reaches_every_member_and_a_muted_chat_is_skipped(self) -> None:
        self.group.people.filter(member=self.priya).update(muted=True)
        line = chat.post(self.group, "hello team", None)
        self.committed(events.chat_line_new, line)
        self.assertEqual(self.tokens(), ["tok-karan"])

    def test_a_rollback_sends_nothing(self) -> None:
        line = chat.post(self.group, "hello team", None)
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                events.chat_line_new(line)
                transaction.set_rollback(True)
        self.assertEqual(self.sent(), [])

    def test_pushes_do_not_depend_on_the_live_switch(self) -> None:
        line = chat.post(self.group, "hello team", None)
        with self.settings(ZINWE_LIVE_ENABLED=False):
            self.committed(events.chat_line_new, line)
        self.assertEqual(sorted(self.tokens()), ["tok-karan", "tok-priya"])

    def test_pacing_one_push_per_conversation_per_ten_seconds(self) -> None:
        for body in ("one", "two"):
            self.committed(events.chat_line_new, chat.post(self.group, body, None))
        self.assertEqual(sorted(self.tokens()), ["tok-karan", "tok-priya"])
        other = chat.create_group(self.owner, "Ops", "", [self.karan.pk])
        self.committed(events.chat_line_new, chat.post(other, "three", None))
        self.assertEqual(len(self.sent()), 3)
        with mock.patch("z_apps.push.time.monotonic", return_value=10 ** 9):
            self.committed(events.chat_line_new, chat.post(self.group, "later", None))
        self.assertEqual(len(self.sent()), 5)

    def test_an_owner_admin_line_reaches_the_member_and_a_reply_does_not(self) -> None:
        line = self.committed(send_message, self.owner, self.karan, title="", severity="info", body="Please call me")
        self.committed(events.admin_line_new, line)
        self.assertEqual(self.tokens(), ["tok-karan"])
        self.assertEqual((self.sent()[0]["data"]["link"], self.sent()[0]["android"]["notification"]["title"]),
                         ("/chat/admin", "Ananya"))
        fcm.STUB.clear()
        reply = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="ok")
        self.committed(events.admin_line_new, reply)
        email = Message.objects.create(owner=self.owner, member=self.karan, body="mail", channel="email")
        self.committed(events.admin_line_new, email)
        self.assertEqual(self.sent(), [])

    def test_owner_task_changes_reach_the_people_on_it(self) -> None:
        task = work_tasks.create_team_task(self.owner, [self.karan, self.priya], "Ship v2")
        self.committed(events.task_upsert, task, "created", {"kind": "owner", "member_id": None, "name": "Ananya"})
        self.assertEqual(sorted(self.tokens()), ["tok-karan", "tok-priya"])
        self.assertEqual(self.sent()[0]["android"]["notification"]["title"], "New task from Ananya")
        self.assertEqual(self.sent()[0]["data"]["link"], f"/tasks/{task.pk}")
        push.clear_pacing()
        fcm.STUB.clear()
        for reason, actor in (("action:done", {"kind": "member", "member_id": self.karan.pk}),
                              ("undone", {"kind": "owner"}), ("edited", {"kind": "owner"}),
                              ("due_moved", {"kind": "owner"}), ("file_added", {"kind": "owner"})):
            self.committed(events.task_upsert, task, reason, actor)
        self.assertEqual(self.sent(), [])  # a member's own change, an undo, an edit: nothing
        self.committed(events.task_upsert, task, "action:reopen", {"kind": "owner"})
        self.assertEqual(self.sent()[0]["android"]["notification"]["title"], "Ananya reopened a task")

    def test_task_thread_lines_reach_the_others_on_the_task_once(self) -> None:
        task = work_tasks.create_team_task(self.owner, [self.karan, self.priya], "Ship v2")
        line = work_tasks.post_task_chat(task, "on it", self.priya)
        self.committed(events.task_chat_line, line)
        self.committed(events.admin_line_new, line)  # L7: both events, one phone push
        self.assertEqual(self.tokens(), ["tok-karan"])
        self.assertEqual(self.sent()[0]["data"]["id"], f"taskline-{line.pk}")
        self.assertEqual(self.sent()[0]["android"]["notification"]["title"], "Priya Shah · Ship v2")

    def test_who_is_skipped(self) -> None:
        line = chat.post(self.group, "hello team", None)

        def everyone() -> list[str]:
            fcm.STUB.clear()
            push.clear_pacing()
            self.committed(events.chat_line_new, line)
            return sorted(self.tokens())

        self.assertEqual(everyone(), ["tok-karan", "tok-priya"])
        PushPrefs.objects.create(member=self.priya, kinds={"chat": False})
        self.assertEqual(everyone(), ["tok-karan"])
        PushPrefs.objects.all().delete()
        MemberSession.objects.filter(pk=self.priya_session.pk).update(consent_version="old")
        self.assertEqual(everyone(), ["tok-karan"])  # the current member notice not accepted on that phone
        MemberSession.objects.filter(pk=self.priya_session.pk).update(consent_version=self.karan_session.consent_version)
        MemberAppAccess.objects.create(member=self.priya, enabled=False)
        self.assertEqual(everyone(), ["tok-karan"])
        MemberAppAccess.objects.all().delete()
        MemberSession.objects.filter(pk=self.priya_session.pk).update(last_used_at=timezone.now() - timedelta(days=61))
        self.assertEqual(everyone(), ["tok-karan"])  # idle session
        MemberSession.objects.filter(pk=self.priya_session.pk).update(last_used_at=timezone.now())
        Member.objects.filter(pk=self.priya.pk).update(is_active=False)
        self.assertEqual(everyone(), ["tok-karan"])
        Member.objects.filter(pk=self.priya.pk).update(is_active=True)
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        self.assertEqual(everyone(), [])  # company account not active
        User.objects.filter(pk=self.owner.pk).update(is_active=True)
        with mock.patch("z_auth.entitlements.Entitlements.has", return_value=False):
            self.assertEqual(everyone(), [])  # plan without the module
        self.assertEqual(everyone(), ["tok-karan", "tok-priya"])

    def test_a_dead_token_deletes_the_row_and_other_errors_keep_it(self) -> None:
        line = chat.post(self.group, "hello team", self.karan, self.group.people.get(member=self.karan))
        fcm.STUB.fail_next.append(fcm.SendResult(False, gone=True, status=404, error="UNREGISTERED"))
        self.committed(events.chat_line_new, line)
        self.assertFalse(PushDevice.objects.filter(fcm_token="tok-priya").exists())
        self.member_phone(self.priya_token, "priya-phone", "tok-priya")
        push.clear_pacing()
        fcm.STUB.fail_next.append(fcm.SendResult(False, status=500, error="INTERNAL"))
        with self.assertLogs("zinwe.apps.push", "WARNING") as logs:
            self.committed(events.chat_line_new, line)
        self.assertTrue(PushDevice.objects.filter(fcm_token="tok-priya").exists())
        self.assertNotIn("tok-priya", "\n".join(logs.output))
        self.assertNotIn("hello team", "\n".join(logs.output))
        push.clear_pacing()
        self.committed(events.chat_line_new, line)
        self.assertIsNotNone(PushDevice.objects.get(fcm_token="tok-priya").last_success_at)

    def test_a_staff_moved_member_gets_nothing_from_the_old_company(self) -> None:  # L53
        other = make_company("other")
        Member.objects.filter(pk=self.priya.pk).update(owner=other.owner)
        line = chat.post(self.group, "hello team", None)
        self.committed(events.chat_line_new, line)
        self.assertEqual(self.tokens(), ["tok-karan"])


# --- owner pushes (one call site: web_push.announce) --------------------------------------------------------------------


class OwnerPushTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.owner_phone()
        self.member_phone(self.c.member_token, "karan-phone", "tok-karan")
        self.pc = Device.objects.filter(member=self.karan).first()

    def announce(self, kind: str, ids: list[int]) -> None:
        self.committed(web_push.announce, self.owner.pk, kind, ids)

    def test_a_member_reply_is_the_same_item_as_web_push(self) -> None:
        reply = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="Done")
        self.announce("chat", [reply.pk])
        msg = self.sent()[0]
        self.assertEqual(msg["token"], "tok-owner")
        self.assertEqual((msg["data"]["id"], msg["data"]["link"], msg["data"]["subject"]),
                         (f"chat-{reply.pk}", f"/app/chat?member={self.karan.pk}", f"o{self.owner.pk}"))
        self.assertEqual(msg["android"]["collapse_key"], f"chat-admin-{self.karan.pk}")

    def test_a_break_ask_is_data_only_with_actions(self) -> None:
        log = WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan, state="on_break",
                                     reason="Lunch", approval="pending", at=timezone.now())
        self.announce("approval", [log.pk])
        msg = self.sent()[0]
        self.assertNotIn("notification", msg["android"])
        self.assertEqual(json.loads(msg["data"]["approval"]), {"type": "break", "id": log.pk,
                                                               "actions": ["approve", "decline"]})
        self.assertEqual(msg["data"]["kind"], "approval")

    def test_critical_alerts_reach_the_owner_and_the_member_whose_pc_it_is(self) -> None:
        critical = DeviceEvent.objects.create(device=self.pc, client_id=uuid.uuid4(), type="usb.blocked", severity="critical",
                                              occurred_at=timezone.now(), data={})
        warning = DeviceEvent.objects.create(device=self.pc, client_id=uuid.uuid4(), type="usb.blocked", severity="warning",
                                             occurred_at=timezone.now(), data={})
        self.announce("alert", [critical.pk, warning.pk])
        to_owner = [m for m in self.sent() if m["token"] == "tok-owner"]
        to_karan = [m for m in self.sent() if m["token"] == "tok-karan"]
        self.assertEqual({m["data"]["id"] for m in to_owner}, {f"alert-{critical.pk}", f"alert-{warning.pk}"})
        self.assertEqual([m["data"]["id"] for m in to_karan], [f"alert-{critical.pk}"])  # critical only (L40)
        self.assertEqual(to_karan[0]["data"]["link"], "/work/alerts")
        # Priya's PC raised nothing: she gets nothing.
        self.assertFalse(any(m["data"]["subject"] == f"m{self.priya.pk}" for m in self.sent()))

    def test_non_critical_owner_alerts_at_most_once_per_half_hour(self) -> None:
        def warn(n: int) -> int:
            return DeviceEvent.objects.create(device=self.pc, client_id=uuid.uuid5(uuid.NAMESPACE_OID, f"w{n}"), type="usb.blocked",
                                              severity="warning", occurred_at=timezone.now(), data={}).pk

        self.announce("alert", [warn(1)])
        self.announce("alert", [warn(2)])
        self.assertEqual([m["data"]["id"] for m in self.sent() if m["token"] == "tok-owner"],
                         [f"alert-{DeviceEvent.objects.get(client_id=uuid.uuid5(uuid.NAMESPACE_OID, 'w1')).pk}"])
        PushSent.objects.filter(key=f"alert-o{self.owner.pk}").update(sent_at=timezone.now() - timedelta(minutes=31))
        self.announce("alert", [warn(3)])
        self.assertEqual(len([m for m in self.sent() if m["token"] == "tok-owner"]), 2)

    def test_an_inactive_account_gets_nothing(self) -> None:
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        reply = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="Done")
        self.announce("chat", [reply.pk])
        self.assertEqual(self.sent(), [])

    def test_owner_quiet_hours_and_the_critical_bypass(self) -> None:
        PushPrefs.objects.create(owner=self.owner, quiet_mode="custom", quiet_start="00:00", quiet_end="23:59")
        reply = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="Done")
        critical = DeviceEvent.objects.create(device=self.pc, client_id=uuid.uuid4(), type="usb.blocked", severity="critical",
                                              occurred_at=timezone.now(), data={})
        with mock.patch("z_apps.push.is_quiet", return_value=True):
            self.announce("chat", [reply.pk])
            self.announce("alert", [critical.pk])
        owner_msgs = {m["data"]["kind"]: m for m in self.sent() if m["token"] == "tok-owner"}
        self.assertEqual(owner_msgs["chat"]["android"]["notification"]["channel_id"], "quiet")
        self.assertEqual(owner_msgs["alert"]["android"]["notification"]["channel_id"], "alert")

    def test_web_push_off_still_sends_phone_pushes(self) -> None:
        reply = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="Done")
        self.assertFalse(web_push.enabled())
        self.announce("chat", [reply.pk])
        self.assertEqual(len(self.sent()), 1)


# --- break / log-out answers (core §5.2, §5.5) --------------------------------------------------------------------------


class ApprovalTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.member_phone(self.c.member_token, "karan-phone", "tok-karan")
        self.pc = Device.objects.filter(member=self.karan).first()
        self.log = WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan, state="on_break",
                                          reason="Lunch", approval="pending", at=timezone.now())
        self.url = f"/api/devices/work-log/{self.log.pk}/decision/"
        self.biz = self.api(f"Token {self.c.owner_token}", BIZ)

    def decide(self, **body: Any) -> Any:
        with self.captureOnCommitCallbacks(execute=True):
            return self.biz.post(self.url, body, format="json")

    def test_the_member_hears_the_answer(self) -> None:
        self.assertEqual(self.decide(decision="approved").status_code, 200)
        msg = [m for m in self.sent() if m["data"]["kind"] == "approval"]
        self.assertEqual(len(msg), 1)
        self.assertEqual((msg[0]["token"], msg[0]["data"]["link"], msg[0]["android"]["notification"]["title"]),
                         ("tok-karan", "/work", "Your break was approved"))

    def test_only_if_pending(self) -> None:
        self.assertEqual(self.decide(decision="approved", only_if_pending=True).status_code, 200)
        late = self.decide(decision="denied", only_if_pending=True)
        self.assertEqual(late.status_code, 409)
        self.assertEqual((late.json()["code"], late.json()["approval"]), ("already_decided", "approved"))
        self.log.refresh_from_db()
        self.assertEqual(self.log.approval, "approved")
        # Without the flag: today's behaviour, deciding again overwrites.
        self.assertEqual(self.decide(decision="denied").status_code, 200)
        self.log.refresh_from_db()
        self.assertEqual(self.log.approval, "denied")


# --- quiet hours (core §5.3) ---------------------------------------------------------------------------------------------


class QuietTests(_Case):
    def prefs(self, mode: str, start: str = "20:00", end: str = "08:00") -> push.Prefs:
        return push.Prefs({k: True for k in push.KINDS}, mode, start, end, True)

    def test_member_work_hours(self) -> None:
        p = self.prefs("work_hours")
        self.assertFalse(push.is_quiet(p, self.owner, self.karan, local(9, 11)))     # Wed 11:00
        self.assertTrue(push.is_quiet(p, self.owner, self.karan, local(9, 21)))      # after work
        self.assertTrue(push.is_quiet(p, self.owner, self.karan, local(9, 9, 59)))   # before work
        self.assertTrue(push.is_quiet(p, self.owner, self.karan, local(13, 11)))     # Sunday
        Holiday.objects.create(owner=self.owner, name="Founders day", date=local(10, 0).date())
        self.assertTrue(push.is_quiet(p, self.owner, self.karan, local(10, 11)))     # holiday
        Leave.objects.create(owner=self.owner, member=self.karan, date=local(11, 0).date(), status="approved")
        self.assertTrue(push.is_quiet(p, self.owner, self.karan, local(11, 11)))     # their approved leave
        self.assertFalse(push.is_quiet(p, self.owner, self.priya, local(11, 11)))    # not Priya's
        WorkSchedule.objects.update_or_create(owner=self.owner, scope_kind="company", scope_key="",
                                              defaults={"start": "08:00", "end": "22:00"})
        self.assertFalse(push.is_quiet(p, self.owner, self.karan, local(9, 21)))     # the company's own hours

    def test_custom_across_midnight_and_off(self) -> None:
        p = self.prefs("custom", "22:00", "07:00")
        self.assertTrue(push.is_quiet(p, self.owner, self.karan, local(9, 23)))
        self.assertTrue(push.is_quiet(p, self.owner, self.karan, local(9, 6, 59)))
        self.assertFalse(push.is_quiet(p, self.owner, self.karan, local(9, 7)))
        self.assertFalse(push.is_quiet(self.prefs("off"), self.owner, self.karan, local(13, 3)))

    def test_quiet_delivers_silently_and_a_high_priority_task_rings(self) -> None:
        self.member_phone(self.c.member_token, "karan-phone", "tok-karan")
        normal = work_tasks.create_task(self.owner, self.karan, "Tidy up")
        urgent = work_tasks.create_task(self.owner, self.karan, "Server down", priority="high")
        with mock.patch("z_apps.push.is_quiet", return_value=True):
            self.committed(events.task_upsert, normal, "created", {"kind": "owner"})
            self.committed(events.task_upsert, urgent, "created", {"kind": "owner"})
        channels = [m["android"]["notification"]["channel_id"] for m in self.sent()]
        self.assertEqual(channels, ["quiet", "task"])  # never held back; only "Needs you" rings (L40)


# --- revoke paths (core §4.4 push column) --------------------------------------------------------------------------------


class RevokePushRowTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.phones()
        self.owner_phone()

    def rows(self) -> set[str]:
        return set(PushDevice.objects.values_list("install_id", flat=True))

    def test_member_sign_out_and_owner_turning_the_app_off(self) -> None:
        self.assertEqual(self.api(f"Member {self.c.member_token}").post("/api/member/auth/logout/").status_code, 204)
        self.assertEqual(self.rows(), {"priya-phone", "biz-1"})  # path 1: that session's
        services.set_app_access(self.priya, False, by=self.owner)
        self.assertEqual(self.rows(), {"biz-1"})                  # path 4: all of that member's

    def test_sign_out_everywhere_and_deactivate(self) -> None:
        services.sign_out_all(self.karan.pk, MemberSession.RevokeReason.SIGNED_OUT_ALL)
        self.assertEqual(self.rows(), {"priya-phone", "biz-1"})  # path 2
        deactivate_member(self.priya)
        self.assertEqual(self.rows(), {"biz-1"})                  # path 5

    def test_owner_tokens_and_the_staff_block(self) -> None:
        revoke.owner_tokens(self.owner, "blocked", delete_push=False)
        self.assertIn("biz-1", self.rows())                      # the switch still keeps them …
        User.objects.filter(pk=self.owner.pk).update(is_active=False)
        reply = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="Done")
        self.committed(web_push.announce, self.owner.pk, "chat", [reply.pk])
        self.assertEqual(self.sent(), [])                         # … but nothing is sent while inactive
        Token.objects.create(user=self.owner)
        revoke.owner_tokens(self.owner, "password_changed")
        self.assertNotIn("biz-1", self.rows())                   # paths 8–10

    def test_a_staff_block_deletes_the_owners_push_rows_c44(self) -> None:
        """Path 11 (core C44, DECISIONS L68): the block deletes the Business app's rows, the members' stay; after an
        unblock nothing reaches the owner's phone until the app registers again."""
        from z_adminapi.services import set_blocked

        set_blocked(self.owner, True, reason="Payment reversed")
        self.assertEqual(self.rows(), {"karan-phone", "priya-phone"})
        set_blocked(self.owner, False)
        self.owner.refresh_from_db()
        reply = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="Done")
        self.committed(web_push.announce, self.owner.pk, "chat", [reply.pk])
        self.assertNotIn("tok-owner", self.tokens())
        token = Token.objects.create(user=self.owner)           # a new sign-in registers the app again
        r = self.api(f"Token {token.key}", BIZ).put(
            DEVICE, {"app": "zinwe_business", "install_id": "biz-1", "fcm_token": "tok-owner"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("biz-1", self.rows())


# --- due reminders (core §5.6) -------------------------------------------------------------------------------------------


class DueReminderTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.member_phone(self.c.member_token, "karan-phone", "tok-karan")

    def run_jobs(self, now: datetime) -> push.DueResult:
        with self.captureOnCommitCallbacks(execute=True):
            return push.send_due_reminders(now)

    def task(self, title: str, due: datetime, **kw: Any) -> Task:
        task = work_tasks.create_task(self.owner, self.karan, title, **kw)
        Task.objects.filter(pk=task.pk).update(due_at=due)
        return task

    def test_due_today_and_due_soon_once_each(self) -> None:
        now = local(9, 11)
        soon = self.task("Send the invoice", local(9, 11, 40))
        self.task("Call the bank", local(9, 23, 59))
        self.task("Tomorrow", local(10, 12))
        result = self.run_jobs(now)
        self.assertEqual((result.day, result.soon), (1, 1))
        titles = sorted(m["android"]["notification"]["title"] for m in self.sent())
        self.assertEqual(titles, ["2 tasks due today", "Due at 11:40 · Send the invoice"])
        due_day = next(m for m in self.sent() if m["data"]["link"] == "/tasks?view=day")
        self.assertEqual(due_day["data"]["kind"], "task")
        self.assertTrue(PushSent.objects.filter(key=f"due-{soon.pk}-{self.karan.pk}-2026-12-09").exists())
        fcm.STUB.clear()
        push.clear_pacing()
        self.assertEqual((self.run_jobs(local(9, 11, 30)).day, self.run_jobs(local(9, 11, 30)).soon), (0, 0))
        self.assertEqual(self.sent(), [])

    def test_outside_work_hours_no_due_today_and_finished_tasks_never_count(self) -> None:
        self.task("Late one", local(9, 23, 59))
        self.assertEqual(self.run_jobs(local(9, 8)).day, 0)        # before work: not yet
        done = self.task("Done already", local(9, 12))
        Task.objects.filter(pk=done.pk).update(status="approved")
        result = self.run_jobs(local(9, 10, 5))
        self.assertEqual(result.day, 1)
        self.assertEqual(self.sent()[0]["android"]["notification"]["title"], "1 task due today")

    def test_every_person_on_a_team_task_is_reminded(self) -> None:  # X-14
        self.member_phone(self.priya_token, "priya-phone", "tok-priya")
        task = work_tasks.create_team_task(self.owner, [self.karan, self.priya], "Ship v2")
        Task.objects.filter(pk=task.pk).update(due_at=local(9, 11, 30))
        self.run_jobs(local(9, 11))
        soon = sorted(m["token"] for m in self.sent() if m["android"]["notification"]["title"].startswith("Due at"))
        self.assertEqual(soon, ["tok-karan", "tok-priya"])

    def test_old_keys_are_removed_and_off_means_nothing(self) -> None:
        old = PushSent.objects.create(key="due-day-1-2026-11-01")
        # 8 days before the run's own clock (9 Dec), never the wall clock: once the real date passed ~17 Dec,
        # "now - 8 days" was after 9 Dec and the key was no longer old for the run.
        run_at = local(9, 11)
        PushSent.objects.filter(pk=old.pk).update(sent_at=run_at - timedelta(days=8))
        self.task("Today", local(9, 23, 59))
        with self.settings(ZINWE_FCM_SENDER="off"):
            result = self.run_jobs(run_at)
        self.assertEqual((result.pruned, result.day), (1, 0))
        self.assertIn("phone push off", result.summary())
        self.assertEqual(self.sent(), [])


# --- the FCM sender seam -------------------------------------------------------------------------------------------------


class SenderTests(TestCase):
    def test_which_sender(self) -> None:
        with self.settings(ZINWE_FCM_SENDER="stub"):
            self.assertIs(fcm.sender(), fcm.STUB)
        with self.settings(ZINWE_FCM_SENDER="", ZINWE_FCM_PROJECT_ID="", ZINWE_FCM_SERVICE_ACCOUNT_FILE=""):
            self.assertIsNone(fcm.sender())
            self.assertFalse(push.enabled())
        with self.settings(ZINWE_FCM_SENDER="", ZINWE_FCM_PROJECT_ID="zinwe-dev",
                           ZINWE_FCM_SERVICE_ACCOUNT_FILE="/srv/zinwe/dev/shared/fcm.json"):
            sender = fcm.sender()
            self.assertIsInstance(sender, fcm.HttpV1Sender)
            self.assertIs(fcm.sender(), sender)

    def test_http_v1_posts_the_message_and_reads_fcm_errors(self) -> None:
        sender = fcm.HttpV1Sender("zinwe-dev", "fcm.json")

        class Answer:
            def __init__(self, status: int, body: Any) -> None:
                self.status_code, self._body = status, body

            def json(self) -> Any:
                return self._body

        message = {"token": "tok", "data": {"v": "1"}}
        with mock.patch.object(fcm.HttpV1Sender, "_token", return_value="bearer-x"), \
                mock.patch("requests.post", return_value=Answer(200, {"name": "projects/x/messages/1"})) as post:
            self.assertEqual(sender.send(message), fcm.SendResult(True, status=200))
        args, kwargs = post.call_args
        self.assertEqual(args[0], "https://fcm.googleapis.com/v1/projects/zinwe-dev/messages:send")
        self.assertEqual(kwargs["json"], {"message": message})
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer bearer-x")
        self.assertEqual(kwargs["timeout"], 5)
        gone = Answer(404, {"error": {"status": "NOT_FOUND", "details": [{"errorCode": "UNREGISTERED"}]}})
        bad = Answer(400, {"error": {"status": "INVALID_ARGUMENT"}})  # no field named: a payload problem
        busy = Answer(503, {"error": {"status": "UNAVAILABLE"}})
        with mock.patch.object(fcm.HttpV1Sender, "_token", return_value="b"):
            for answer, want in ((gone, (False, True, "UNREGISTERED")), (bad, (False, False, "INVALID_ARGUMENT")),
                                 (busy, (False, False, "UNAVAILABLE"))):
                with mock.patch("requests.post", return_value=answer):
                    r = sender.send(message)
                self.assertEqual((r.ok, r.gone, r.error), want)
            with mock.patch("requests.post", side_effect=TimeoutError()):
                self.assertEqual(sender.send(message), fcm.SendResult(False, error="TimeoutError"))

    def test_no_google_auth_installed_is_a_failed_send_not_a_crash(self) -> None:
        sender = fcm.HttpV1Sender("zinwe-dev", "missing.json")
        with mock.patch.dict("sys.modules", {"google": None, "google.auth": None, "google.oauth2": None,
                                             "google.auth.transport.requests": None}):
            r = sender.send({"token": "t"})
        self.assertFalse(r.ok)


class FeedOnlyMembersTests(_Case):
    def test_owners_never_get_member_feed_items(self) -> None:
        self.owner_phone()
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk])
        self.committed(events.chat_line_new, chat.post(group, "hi", self.karan, group.people.get(member=self.karan)))
        self.assertFalse(any(m["token"] == "tok-owner" for m in self.sent()))


# --- wave 4 review fixes (be-push-k7k8) ------------------------------------------------------------------------------------


class DueRemindersOffTheTestPathTests(_Case):
    """Finding 1: the due reminders are sent inside `run_jobs` itself, also with the background queue on."""

    @override_settings(ZINWE_PHONE_PUSH_INLINE=False)
    def test_more_than_eight_members_all_get_their_reminder(self) -> None:
        now = local(9, 11)
        for n in range(12):
            member = Member.objects.create(owner=self.owner, name=f"Person {n}", email=f"p{n}@acme.in")
            session, _ = make_session(member)
            PushDevice.objects.create(owner=self.owner, subject=f"m{member.pk}", member=member, session=session,
                                      app="zinwe", install_id=f"phone-{n}", fcm_token=f"tok-p{n}")
            task = work_tasks.create_task(self.owner, member, f"Report {n}")
            Task.objects.filter(pk=task.pk).update(due_at=local(9, 23, 59))
        with mock.patch.object(push.sends, "submit") as queued:
            result = push.send_due_reminders(now)  # no on-commit capture: nothing may wait for a commit or a thread
        queued.assert_not_called()
        self.assertEqual(result.day, 12)
        self.assertEqual(sorted(self.tokens()), sorted(f"tok-p{n}" for n in range(12)))


class QueueTests(_Case):
    """Finding 1 / 3: a burst waits for one of the 8 senders instead of being dropped."""

    @override_settings(ZINWE_PHONE_PUSH_INLINE=False)
    def test_a_burst_is_queued_not_dropped(self) -> None:
        import threading

        done: list[int] = []
        gate = threading.Event()
        lock = threading.Lock()

        def job(n: int) -> None:
            gate.wait(5)
            with lock:
                done.append(n)

        for n in range(30):
            push._start(job, n)  # 30 > 8 senders: the rest wait in the queue
        gate.set()
        push.sends.join()
        self.assertEqual(sorted(done), list(range(30)))
        self.assertEqual(push.sends.workers, push.MAX_THREADS)


class AnnounceFilterTests(_Case):
    """Finding 3: an event upload queues nothing that has nobody to reach."""

    def setUp(self) -> None:
        super().setUp()
        self.pc = Device.objects.filter(member=self.karan).first()

    def event(self, severity: str, device: Any = None) -> int:
        return DeviceEvent.objects.create(device=device or self.pc, client_id=uuid.uuid4(), type="usb.blocked",
                                          severity=severity, occurred_at=timezone.now(), data={}).pk

    def queued(self, kind: str, ids: list[int]) -> int:
        with self.captureOnCommitCallbacks() as callbacks:
            with transaction.atomic():
                push.announce(self.owner.pk, kind, ids)
        return len(callbacks)

    def test_nothing_queued_without_a_business_phone_or_a_critical_alert(self) -> None:
        self.assertEqual(self.queued("alert", [self.event("warning")]), 0)
        self.assertEqual(self.queued("chat", [1]), 0)
        bare = Device.objects.filter(owner=self.owner, member__isnull=True).first()
        self.assertEqual(self.queued("alert", [self.event("critical", bare)]), 0)  # nobody's own PC
        self.assertEqual(self.queued("alert", [self.event("critical")]), 1)        # Karan's PC: his send only
        self.owner_phone()
        self.assertEqual(self.queued("alert", [self.event("warning")]), 1)         # the owner's send only
        self.assertEqual(self.queued("alert", [self.event("critical")]), 2)


class FcmGoneTests(TestCase):
    """Findings 2 / 17: only a dead token deletes the row (core §5.4)."""

    class Answer:
        def __init__(self, status: int, body: Any) -> None:
            self.status_code, self._body = status, body

        def json(self) -> Any:
            return self._body

    def gone(self, status: int, body: Any) -> bool:
        sender = fcm.HttpV1Sender("zinwe-dev", "fcm.json")
        with mock.patch.object(fcm.HttpV1Sender, "_token", return_value="b"), \
                mock.patch("requests.post", return_value=self.Answer(status, body)):
            return sender.send({"token": "t"}).gone

    def test_which_answers_delete_the_row(self) -> None:
        fcm_error = {"@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError", "errorCode": "INVALID_ARGUMENT"}

        def bad_request(field: str) -> dict[str, Any]:
            return {"@type": "type.googleapis.com/google.rpc.BadRequest",
                    "fieldViolations": [{"field": field, "description": "Invalid value"}]}

        unregistered = {"error": {"status": "NOT_FOUND", "details": [
            {"@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError", "errorCode": "UNREGISTERED"}]}}
        self.assertTrue(self.gone(404, unregistered))
        self.assertTrue(self.gone(400, {"error": {"status": "INVALID_ARGUMENT",
                                                  "details": [fcm_error, bad_request("message.token")]}}))
        # A wrong ZINWE_FCM_PROJECT_ID: a bare 404, no FCM error code.
        self.assertFalse(self.gone(404, {"error": {"code": 404, "status": "NOT_FOUND",
                                                   "message": "Requested entity was not found."}}))
        self.assertFalse(self.gone(404, "<html>Not Found</html>"))
        # A payload problem: too big, a bad field.
        self.assertFalse(self.gone(400, {"error": {"status": "INVALID_ARGUMENT", "details": [fcm_error]}}))
        self.assertFalse(self.gone(400, {"error": {"status": "INVALID_ARGUMENT",
                                                   "details": [fcm_error, bad_request("message.data")]}}))
        self.assertFalse(self.gone(400, {"error": {"status": "INVALID_ARGUMENT",
                                                   "details": [fcm_error, bad_request("message.android.ttl")]}}))


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="off")
class TaskPushWithLiveOffTests(_Case):
    """Finding 4: the task push seam for a write path that skips `task_upsert` while live is off."""

    def test_task_push_sends_without_a_live_event(self) -> None:
        from z_live.models import LiveEvent

        self.phones()
        task = work_tasks.create_team_task(self.owner, [self.karan, self.priya], "Ship v2")
        self.committed(events.task_push, task, "created", {"kind": "owner", "member_id": None, "name": "Ananya"})
        self.assertEqual(sorted(self.tokens()), ["tok-karan", "tok-priya"])
        self.assertFalse(LiveEvent.objects.exists())
        push.clear_pacing()
        fcm.STUB.clear()
        self.committed(events.task_upsert, task, "action:nudge", {"kind": "owner"})  # live off: still pushed
        self.assertEqual(sorted(self.tokens()), ["tok-karan", "tok-priya"])


class TaskEventsPushWiringTests(_Case):
    """DECISIONS L67: be-tasks `task_events.upsert` sends the phone push with live off (`events.task_push`), the
    upsert (which queues the same push) with live on, never both; an owner edit that changes a task's people sends
    `people_changed` with the added ids, so only they hear "New task"."""

    def setUp(self) -> None:
        super().setUp()
        self.phones()
        from z_devices.task_service import Actor

        self.boss = Actor.for_owner(self.owner)

    def make(self, *people: Member, priority: str = "normal") -> Task:
        from z_devices import task_service

        with self.captureOnCommitCallbacks(execute=True):
            task, _ = task_service.create(self.boss, title="Ship v2", who={"member_ids": [m.pk for m in people]},
                                          priority=priority)
        return task

    def test_live_off_an_owner_task_still_reaches_the_phones(self) -> None:
        from z_live.models import LiveEvent

        task = self.make(self.karan, self.priya)
        self.assertEqual(sorted(self.tokens()), ["tok-karan", "tok-priya"])
        self.assertTrue(all(m["android"]["notification"]["title"].startswith("New task from") for m in self.sent()))
        self.assertFalse(LiveEvent.objects.exists())
        fcm.STUB.clear()
        push.clear_pacing()
        from z_devices import task_service

        with self.captureOnCommitCallbacks(execute=True):
            task_service.act(self.boss, task.pk, "nudge", member_id=self.karan.pk)
        self.assertIn("tok-karan", self.tokens())
        self.assertFalse(LiveEvent.objects.exists())

    def test_task_push_or_task_upsert_never_both(self) -> None:
        with mock.patch.object(events, "task_upsert", wraps=events.task_upsert) as up, \
                mock.patch.object(events, "task_push", wraps=events.task_push) as only_push:
            self.make(self.karan)
            self.assertEqual((up.call_count, only_push.call_count), (0, 1))  # live off: the push alone
            with self.settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on"):
                from z_live import switch

                switch.clear_cache()
                self.make(self.priya)
                switch.clear_cache()
            self.assertEqual((up.call_count, only_push.call_count), (1, 1))  # live on: the upsert alone

    def test_live_on_the_upsert_queues_one_push_per_person(self) -> None:
        from z_live import switch
        from z_live.models import LiveEvent

        with self.settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on"):
            switch.clear_cache()
            with mock.patch.object(member_feed, "to_members", wraps=member_feed.to_members) as sends:
                self.make(self.karan, self.priya)
            switch.clear_cache()
        self.assertEqual(sends.call_count, 1)
        self.assertTrue(LiveEvent.objects.filter(type="task.upsert").exists())
        self.assertEqual(sorted(self.tokens()), ["tok-karan", "tok-priya"])

    def edit_adding(self, task: Task, person: Member, data: dict[str, Any]) -> Task:
        """An owner edit whose `_edit` also puts `person` on the task (no v1.7 PATCH field does that yet; this is the
        path L67 names for when one does)."""
        from z_devices import task_service
        from z_devices.models import TaskPerson

        real = task_service._edit

        def adding(*args: Any, **kw: Any) -> Any:
            TaskPerson.objects.create(task_id=task.pk, member=person, position=9)
            return real(*args, **kw)

        with mock.patch.object(task_service, "_edit", side_effect=adding), \
                self.captureOnCommitCallbacks(execute=True):
            return task_service.edit(self.boss, task.pk, data)

    def test_an_edit_that_adds_people_sends_people_changed_to_the_added_only(self) -> None:
        task = self.make(self.karan)
        fcm.STUB.clear()
        push.clear_pacing()
        with mock.patch.object(events, "task_push", wraps=events.task_push) as only_push:
            self.edit_adding(task, self.priya, {"title": "Ship v2 today"})
        reason, added = only_push.call_args.args[1], only_push.call_args.args[3]
        self.assertEqual((reason, list(added)), ("people_changed", [self.priya.pk]))
        self.assertEqual(self.tokens(), ["tok-priya"])
        self.assertTrue(self.sent()[0]["android"]["notification"]["title"].startswith("New task from"))

    def test_live_on_people_changed_carries_the_added_ids_into_the_upsert(self) -> None:
        from z_live import switch
        from z_live.models import LiveEvent

        task = self.make(self.karan)
        fcm.STUB.clear()
        push.clear_pacing()
        with self.settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on"):
            switch.clear_cache()
            self.edit_adding(task, self.priya, {"title": "Ship v2 today"})
            switch.clear_cache()
        reasons = {r.data.get("reason") for r in LiveEvent.objects.filter(type="task.upsert")}
        self.assertEqual(reasons, {"people_changed"})
        self.assertEqual(self.tokens(), ["tok-priya"])

    def test_a_plain_edit_stays_edited_and_a_pre_14_tasks_saved_row_is_not_a_new_person(self) -> None:
        from z_devices import task_service
        from z_devices.models import TaskPerson

        task = self.make(self.karan)
        TaskPerson.objects.filter(task=task).delete()  # a task made by a pre-1.4 server: only `Task.member`
        fcm.STUB.clear()
        with mock.patch.object(events, "task_push", wraps=events.task_push) as only_push, \
                self.captureOnCommitCallbacks(execute=True):
            task_service.edit(self.boss, task.pk, {"checklist": [{"title": "Draft"}]})
        self.assertTrue(TaskPerson.objects.filter(task=task, member=self.karan).exists())  # `_ensure_people` saved it
        self.assertEqual(only_push.call_args.args[1], "edited")
        self.assertEqual(self.sent(), [])  # an edit pushes nothing (member_feed)


class CorsTests(TestCase):
    """Finding 5: a browser client may send `X-Zinwe-App` cross-origin (core §6)."""

    def test_the_preflight_allows_the_app_header(self) -> None:
        from django.conf import settings

        origin = settings.CORS_ALLOWED_ORIGINS[0]
        r = self.client.options(SETTINGS, HTTP_ORIGIN=origin, HTTP_ACCESS_CONTROL_REQUEST_METHOD="GET",
                                HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization, x-zinwe-app")
        self.assertEqual(r.status_code, 200)
        allowed = {h.strip().lower() for h in r["Access-Control-Allow-Headers"].split(",")}
        self.assertIn("x-zinwe-app", allowed)
        self.assertIn("authorization", allowed)


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class RingTests(_Case):
    """Findings 6 / 14: in quiet hours members ring only for a high-priority task the owner gives them (V10)."""

    def setUp(self) -> None:
        super().setUp()
        self.phones()
        self.pc = Device.objects.filter(member=self.karan).first()

    def channels(self) -> list[str]:
        return [m["android"]["notification"]["channel_id"] for m in self.sent()]

    def test_only_a_given_high_priority_task_rings(self) -> None:
        urgent = work_tasks.create_task(self.owner, self.karan, "Server down", priority="high")
        owner = {"kind": "owner"}
        with mock.patch("z_apps.push.is_quiet", return_value=True):
            self.committed(events.task_upsert, urgent, "created", owner)
            for reason in ("action:approve", "action:cancel", "action:nudge", "action:reopen"):
                push.clear_pacing()
                self.committed(events.task_upsert, urgent, reason, owner)
        self.assertEqual(self.channels(), ["task", "quiet", "quiet", "quiet", "quiet"])

    def test_a_member_critical_alert_and_a_due_reminder_are_quiet(self) -> None:
        critical = DeviceEvent.objects.create(device=self.pc, client_id=uuid.uuid4(), type="usb.blocked",
                                              severity="critical", occurred_at=timezone.now(), data={})
        urgent = work_tasks.create_task(self.owner, self.karan, "Server down", priority="high")
        Task.objects.filter(pk=urgent.pk).update(due_at=local(9, 21, 30))
        with mock.patch("z_apps.push.is_quiet", return_value=True):
            self.committed(web_push.announce, self.owner.pk, "alert", [critical.pk])
            with self.captureOnCommitCallbacks(execute=True):
                push.send_due_reminders(local(9, 21))
        kinds = {m["data"]["id"]: m["android"]["notification"]["channel_id"] for m in self.sent()}
        self.assertEqual(kinds, {f"alert-{critical.pk}": "quiet", f"due-{urgent.pk}-{self.karan.pk}": "quiet"})


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class AddedPeopleTests(_Case):
    """Finding 7: adding or reassigning people tells only the people who were added."""

    def setUp(self) -> None:
        super().setUp()
        self.phones()
        self.task = work_tasks.create_team_task(self.owner, [self.karan, self.priya], "Ship v2")

    def test_people_changed_reaches_only_the_added(self) -> None:
        self.committed(events.task_upsert, self.task, "people_changed", {"kind": "owner"}, [self.priya.pk])
        self.assertEqual(self.tokens(), ["tok-priya"])
        self.assertEqual(self.sent()[0]["android"]["notification"]["title"], "New task from Ananya")
        push.clear_pacing()
        fcm.STUB.clear()
        self.committed(events.task_upsert, self.task, "people_changed", {"kind": "owner"})  # nobody known: nobody
        self.assertEqual(self.sent(), [])

    def test_a_reassign_reaches_the_new_person_from_the_activity(self) -> None:
        from z_devices.models import TaskActivity

        TaskActivity.objects.create(task=self.task, by="owner", action="reassigned", note="Karan to Priya",
                                    member=self.priya)
        self.committed(events.task_upsert, self.task, "reassigned", {"kind": "owner"})
        self.assertEqual(self.tokens(), ["tok-priya"])

    def test_a_given_high_priority_task_rings_for_the_added_person(self) -> None:
        Task.objects.filter(pk=self.task.pk).update(priority="high")
        self.task.refresh_from_db()
        with mock.patch("z_apps.push.is_quiet", return_value=True):
            self.committed(events.task_upsert, self.task, "people_changed", {"kind": "owner"}, [self.karan.pk])
        self.assertEqual([(m["token"], m["android"]["notification"]["channel_id"]) for m in self.sent()],
                         [("tok-karan", "task")])


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class CursorTests(_Case):
    """Finding 8: `data.cursor` = the newest live event id when the push goes (core §5.4)."""

    def test_the_cursor_covers_the_pushed_event(self) -> None:
        from z_live.models import LiveEvent

        self.phones()
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk, self.priya.pk])
        self.committed(events.chat_line_new, chat.post(group, "hello team", None))
        newest = LiveEvent.objects.order_by("-id").values_list("id", flat=True).first()
        self.assertIsNotNone(newest)
        self.assertEqual({m["data"]["cursor"] for m in self.sent()}, {str(newest)})
        self.owner_phone()
        reply = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="Done")
        fcm.STUB.clear()
        self.committed(web_push.announce, self.owner.pk, "chat", [reply.pk])
        self.assertTrue(self.sent()[0]["data"]["cursor"].isdigit())


class DecisionSavepointTests(_Case):
    """Finding 9: a DB error while building the answer's push never fails the break decision."""

    @override_settings(ZINWE_LIVE_STRICT=False)
    def test_a_broken_push_builder_keeps_the_decision(self) -> None:
        from django.db import connection

        pc = Device.objects.filter(member=self.karan).first()
        log = WorkLog.objects.create(owner=self.owner, device=pc, member=self.karan, state="on_break",
                                     reason="Lunch", approval="pending", at=timezone.now())

        def broken(_log: Any) -> None:
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM no_such_table_for_push")

        biz = self.api(f"Token {self.c.owner_token}", BIZ)
        with mock.patch("z_apps.member_feed.approval_answered", side_effect=broken), \
                self.assertLogs("zinwe.apps.push", "ERROR"):
            r = biz.post(f"/api/devices/work-log/{log.pk}/decision/", {"decision": "approved"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        log.refresh_from_db()
        self.assertEqual(log.approval, "approved")


class StubGuardTests(TestCase):
    """Findings 10 / 16: the stub only for DEBUG or the test run, and it never grows without limit."""

    def test_stub_refused_outside_debug_and_tests(self) -> None:
        fcm._stub_warned.clear()
        with self.settings(ZINWE_FCM_SENDER="stub", ZINWE_FCM_STUB_ALLOWED=False):
            with self.assertLogs("zinwe.apps.push", "WARNING") as logs:
                self.assertIsNone(fcm.sender())
            self.assertIn("stub ignored", "\n".join(logs.output))
            self.assertFalse(push.enabled())
        with self.settings(ZINWE_FCM_SENDER="stub", ZINWE_FCM_STUB_ALLOWED=True):
            self.assertIs(fcm.sender(), fcm.STUB)

    def test_the_stub_keeps_only_the_newest(self) -> None:
        fcm.STUB.clear()
        for n in range(fcm.STUB_KEEP + 50):
            fcm.STUB.send({"token": f"t{n}"})
        self.assertEqual(len(fcm.STUB.sent), fcm.STUB_KEEP)
        self.assertEqual(fcm.STUB.sent[-1]["token"], f"t{fcm.STUB_KEEP + 49}")
        fcm.STUB.clear()


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class PreviewOffTitleTests(_Case):
    """Finding 11: with "Show the message" off, no title carries a task name or a message subject."""

    def setUp(self) -> None:
        super().setUp()
        self.phones()
        for member in (self.karan, self.priya):
            PushPrefs.objects.create(member=member, preview=False)

    def titles(self) -> list[str]:
        return [m["android"]["notification"]["title"] for m in self.sent()]

    def bodies(self) -> list[str]:
        return [m["android"]["notification"]["body"] for m in self.sent()]

    def test_task_line_admin_line_and_due_soon(self) -> None:
        task = work_tasks.create_team_task(self.owner, [self.karan, self.priya], "Secret merger plan")
        self.committed(events.task_chat_line, work_tasks.post_task_chat(task, "on it", self.priya))
        line = self.committed(send_message, self.owner, self.karan, title="Salary revision", severity="info",
                              body="Please call me")
        self.committed(events.admin_line_new, line)
        Task.objects.filter(pk=task.pk).update(due_at=local(9, 11, 40))
        with self.captureOnCommitCallbacks(execute=True):
            push.send_due_reminders(local(9, 11))
        text = " | ".join(self.titles() + self.bodies())
        for secret in ("Secret merger", "Salary revision", "on it", "Please call me"):
            self.assertNotIn(secret, text)
        self.assertIn("Priya Shah", self.titles())
        self.assertIn("Ananya", self.titles())
        self.assertIn("Task due at 11:40", self.titles())

    def test_preview_on_keeps_the_full_title(self) -> None:
        PushPrefs.objects.filter(member=self.karan).update(preview=True)
        task = work_tasks.create_team_task(self.owner, [self.karan, self.priya], "Ship v2")
        self.committed(events.task_chat_line, work_tasks.post_task_chat(task, "on it", self.priya))
        self.assertEqual(self.titles(), ["Priya Shah · Ship v2"])


class PrivateTaskLineTests(_Case):
    """Finding 12: a member's line on a private personal task never reaches the owner (D3, C32 guard c)."""

    def test_the_owner_feed_drops_lines_the_rule_names(self) -> None:
        from z_devices import owner_feed

        self.owner_phone()
        task = work_tasks.create_task(self.owner, self.karan, "Mine only")
        hidden = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="private words",
                                        about_task=task)
        shown = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="Done")
        from django.db.models import Q

        with mock.patch("z_devices.owner_feed._private_task_lines", return_value=Q(about_task_id=task.pk)):
            ids = [i["id"] for i in owner_feed.items_for(self.owner, "chat", [hidden.pk, shown.pk])]
            self.committed(web_push.announce, self.owner.pk, "chat", [hidden.pk, shown.pk])
        self.assertEqual(ids, [f"chat-{shown.pk}"])
        self.assertEqual([m["data"]["id"] for m in self.sent()], [f"chat-{shown.pk}"])
        self.assertNotIn("private words", json.dumps(self.sent()))
        # Without the mock the real rule (be-tasks B fields) finds no private personal task here (an assigned task):
        # every line still goes. The real-field case is the test below.
        self.assertEqual(len(owner_feed.items_for(self.owner, "chat", [hidden.pk, shown.pk])), 2)

    def test_a_private_personal_task_line_after_the_tasks_merge(self) -> None:
        from z_devices import owner_feed

        names = {f.name for f in Task._meta.get_fields()}
        if not {"kind", "visibility"} <= names:
            self.skipTest("Task.kind / visibility arrive with be-tasks migration B")
        task = Task.objects.create(owner=self.owner, member=self.karan, title="Mine only", kind="personal",
                                   visibility="private")
        open_task = Task.objects.create(owner=self.owner, member=self.karan, title="Shared", kind="personal",
                                        visibility="owner_can_read")
        hidden = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="x",
                                        about_task=task)
        shown = Message.objects.create(owner=self.owner, member=self.karan, sender="member", body="y",
                                       about_task=open_task)
        ids = [i["id"] for i in owner_feed.items_for(self.owner, "chat", [hidden.pk, shown.pk])]
        self.assertEqual(ids, [f"chat-{shown.pk}"])


class RegisterRaceTests(_Case):
    """Findings 15 / 18: a registration race is a 409 without the token in any log; one phone per member session;
    a token too long for the unique index is a 400."""

    def put(self, fcm_token: str = "tok-race", install: str = "k-phone") -> Any:
        return self.api(f"Member {self.c.member_token}").put(
            DEVICE, {"app": "zinwe", "install_id": install, "fcm_token": fcm_token}, format="json")

    def test_a_race_is_tried_again_once(self) -> None:
        from django.db import IntegrityError

        real = push._register
        calls: list[int] = []

        def first_clashes(*args: Any) -> Any:
            calls.append(1)
            if len(calls) == 1:
                raise IntegrityError("Key (fcm_token)=(tok-race) already exists.")
            return real(*args)

        with mock.patch("z_apps.push._register", side_effect=first_clashes) as reg:
            self.assertEqual(self.put().status_code, 200)
        self.assertEqual(reg.call_count, 2)
        self.assertTrue(PushDevice.objects.filter(fcm_token="tok-race").exists())

    def test_a_second_clash_is_a_409_that_logs_no_token(self) -> None:
        from django.db import IntegrityError

        with mock.patch("z_apps.push._register",
                        side_effect=IntegrityError("Key (fcm_token)=(tok-race) already exists.")), \
                self.assertNoLogs("django.request", "ERROR"):
            r = self.put()
        self.assertEqual((r.status_code, r.json()["code"]), (409, "busy"))
        self.assertNotIn("tok-race", r.content.decode())

    def test_a_token_longer_than_the_index_allows_is_refused(self) -> None:
        r = self.put(fcm_token="x" * 1025)
        self.assertEqual((r.status_code, list(r.json())), (400, ["fcm_token"]))
        self.assertEqual(self.put(fcm_token="x" * 1024).status_code, 200)

    def test_one_phone_per_member_session(self) -> None:
        self.put("tok-1", "install-1")
        self.put("tok-2", "install-2")
        self.put("tok-3", "install-3")
        self.assertEqual(list(PushDevice.objects.filter(member=self.karan).values_list("install_id", flat=True)),
                         ["install-3"])
        # Another session of the same member keeps its own phone.
        _, other = make_session(self.karan)
        self.member_phone(other, "tablet", "tok-tablet")
        self.assertEqual(sorted(PushDevice.objects.filter(member=self.karan).values_list("install_id", flat=True)),
                         ["install-3", "tablet"])
