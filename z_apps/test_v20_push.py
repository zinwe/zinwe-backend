"""
v2.0 push additions (specs/v20.md V10, §3): `PushSettings.quiet.ring` per actor, the ring rule inside quiet hours, and
the member's critical alert push (only that member, nothing from a PC whose member declined, preview off blanks it).
Fake FCM only (`fcm.STUB`), sent inline in the test run.
"""
from __future__ import annotations

import uuid
from unittest import mock

from django.test import override_settings
from django.utils import timezone

from z_devices import web_push, work_tasks
from z_devices.models import Device, DeviceEvent, WorkLog
from z_live import events

from . import push
from .models import PushPrefs
from .test_push import BIZ, SETTINGS, _Case


class RingSettingsTests(_Case):
    def test_member_ring_values(self) -> None:
        api = self.api(f"Member {self.c.member_token}")
        self.assertEqual(api.get(SETTINGS).json()["quiet"]["ring"], ["task_high"])
        r = api.patch(SETTINGS, {"quiet": {"ring": ["alert", "task_high"]}}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["quiet"]["ring"], ["task_high", "alert"])
        self.assertEqual(PushPrefs.objects.get(member=self.karan).quiet_ring, ["task_high", "alert"])
        r = api.patch(SETTINGS, {"quiet": {"ring": []}}, format="json")
        self.assertEqual(r.json()["quiet"]["ring"], [])  # nothing rings: an explicit empty list is kept
        r = api.patch(SETTINGS, {"quiet": {"ring": ["approval"]}}, format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(list(r.json()), ["quiet"])
        self.assertEqual(list(r.json()["quiet"]), ["ring"])

    def test_owner_ring_values_alert_is_always_there(self) -> None:
        api = self.api(f"Token {self.c.owner_token}", BIZ)
        self.assertEqual(api.get(SETTINGS).json()["quiet"]["ring"], ["alert"])
        r = api.patch(SETTINGS, {"quiet": {"ring": ["approval"]}}, format="json")
        self.assertEqual(r.json()["quiet"]["ring"], ["alert", "approval"])
        r = api.patch(SETTINGS, {"quiet": {"ring": []}}, format="json")
        self.assertEqual(r.json()["quiet"]["ring"], ["alert"])  # read-only: critical alerts always ring
        r = api.patch(SETTINGS, {"quiet": {"ring": ["task_high"]}}, format="json")
        self.assertEqual((r.status_code, list(r.json()["quiet"])), (400, ["ring"]))

    def test_the_ring_list_decides_the_channel(self) -> None:
        item = push.Item("alert", "alert-1", "Critical alert on PC", "USB", "/work/alerts", "alert-1", ring_kind="alert")
        quiet = push.fcm_message("t", "m1", item, quiet=True, preview=True, ring=["task_high"])
        loud = push.fcm_message("t", "m1", item, quiet=True, preview=True, ring=["task_high", "alert"])
        awake = push.fcm_message("t", "m1", item, quiet=False, preview=True, ring=[])
        self.assertEqual([m["android"]["notification"]["channel_id"] for m in (quiet, loud, awake)],
                         ["quiet", "alert", "alert"])


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class RingDeliveryTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.phones()
        self.pc = Device.objects.filter(member=self.karan).first()

    def critical(self, device: Device | None = None) -> DeviceEvent:
        return DeviceEvent.objects.create(device=device or self.pc, client_id=uuid.uuid4(), type="usb.blocked",
                                          severity="critical", occurred_at=timezone.now(), data={"label": "SanDisk"})

    def test_a_member_who_chose_alert_hears_it_ring_in_quiet_hours(self) -> None:
        PushPrefs.objects.create(member=self.karan, quiet_ring=["task_high", "alert"])
        event = self.critical()
        with mock.patch("z_apps.push.is_quiet", return_value=True):
            self.committed(web_push.announce, self.owner.pk, "alert", [event.pk])
        msgs = [m for m in self.sent() if m["token"] == "tok-karan"]
        self.assertEqual([m["android"]["notification"]["channel_id"] for m in msgs], ["alert"])

    def test_a_member_who_took_task_high_out_gets_it_quiet(self) -> None:
        PushPrefs.objects.create(member=self.karan, quiet_ring=[])
        urgent = work_tasks.create_task(self.owner, self.karan, "Server down", priority="high")
        with mock.patch("z_apps.push.is_quiet", return_value=True):
            self.committed(events.task_upsert, urgent, "created", {"kind": "owner"})
        self.assertEqual([m["android"]["notification"]["channel_id"] for m in self.sent()], ["quiet"])

    def test_the_critical_alert_reaches_only_that_member(self) -> None:
        event = self.critical()
        self.committed(web_push.announce, self.owner.pk, "alert", [event.pk])
        subjects = {m["data"]["subject"] for m in self.sent()}
        self.assertEqual(subjects, {f"m{self.karan.pk}"})  # no owner phone here; never Priya
        msg = self.sent()[0]
        self.assertEqual((msg["data"]["id"], msg["data"]["link"]), (f"alert-{event.pk}", "/work/alerts"))

    def test_consent_declined_on_the_pc_sends_nothing(self) -> None:
        Device.objects.filter(pk=self.pc.pk).update(consent_declined_at=timezone.now())
        event = self.critical()
        self.committed(web_push.announce, self.owner.pk, "alert", [event.pk])
        self.assertEqual(self.sent(), [])

    def test_preview_off_blanks_the_alert_text(self) -> None:
        PushPrefs.objects.create(member=self.karan, preview=False)
        event = self.critical()
        self.committed(web_push.announce, self.owner.pk, "alert", [event.pk])
        note = self.sent()[0]["android"]["notification"]
        self.assertEqual(note["body"], push.BLANK["alert"])
        self.assertNotIn("SanDisk", str(self.sent()[0]))


class OwnerApprovalRingTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.owner_phone()
        self.pc = Device.objects.filter(member=self.karan).first()

    def channel(self) -> str:
        return [m for m in self.sent() if m["token"] == "tok-owner"][-1]["data"]["channel"]

    def ask(self) -> WorkLog:
        return WorkLog.objects.create(owner=self.owner, device=self.pc, member=self.karan, state="on_break",
                                      approval="pending", at=timezone.now())

    def test_requests_are_quiet_by_default_and_ring_when_urgent(self) -> None:
        with mock.patch("z_apps.push.is_quiet", return_value=True):
            self.committed(web_push.announce, self.owner.pk, "approval", [self.ask().pk])
        self.assertEqual(self.channel(), "quiet")
        PushPrefs.objects.create(owner=self.owner, quiet_ring=["alert", "approval"])
        push.clear_pacing()
        with mock.patch("z_apps.push.is_quiet", return_value=True):
            self.committed(web_push.announce, self.owner.pk, "approval", [self.ask().pk])
        self.assertEqual(self.channel(), "approval")
