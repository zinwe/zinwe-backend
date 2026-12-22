"""
v1.9 BE-09 (BD6, BD7, BD10): the AI minutes ledger, cloud voice to text, the owner's usage and settings, the staff AI
voice API and the plan field (specs/v19.md §8.2, §8.4, §8.5, §11, §14 S9 / S12, §15 "be z_voice").

No test ever calls Google or any AI: the transcribe route runs on `providers.fake.FAKE`; the Google provider's own
tests replace `requests.post` and the token step.
"""
from __future__ import annotations

import threading
from datetime import date, datetime, timedelta
from datetime import timezone as dt_tz
from typing import Any
from unittest import mock, skipUnless

from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_analytics.models import Event
from z_apps._testing import make_company, make_session
from z_auth._testing import CommitTestCase
from z_auth.entitlements import FALLBACK_AI_VOICE_MINUTES, entitlements_for
from z_auth.models import Plan, Subscription, User

from . import ledger, providers
from .models import AiUsageEvent, AiUsageMonth, AiVoiceSettings
from .providers import google
from .providers.base import ProviderError, Transcript
from .providers.fake import FAKE

TRANSCRIBE = "/api/voice/transcribe/"
USAGE = "/api/voice/usage/"
SETTINGS = "/api/voice/settings/"
STAFF = "/api/admin/ai-voice/"

WEBM = b"\x1a\x45\xdf\xa3" + b"\x00" * 2000
OGG = b"OggS" + b"\x00" * 1000
PLANTED = "Rahul ka OTP 482913 hai"  # must never reach a log, a table or an event

VOICE_ON = override_settings(ZINWE_AI_VOICE_ENABLED=True, ZINWE_STT_PROVIDER="fake", ZINWE_STT_FAKE_ALLOWED=True)


def at_ist(y: int, m: int, d: int, h: int = 12, mi: int = 0) -> datetime:
    return timezone.make_aware(datetime(y, m, d, h, mi), timezone.get_current_timezone())


class _Case(TestCase):
    def setUp(self) -> None:
        FAKE.reset()
        self.c = make_company("voice", plan="startups")  # 300 minutes
        self.api = APIClient()

    def as_owner(self) -> APIClient:
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        return self.api

    def as_member(self, token: str | None = None) -> APIClient:
        self.api.credentials(HTTP_AUTHORIZATION=f"Member {token or self.c.member_token}")
        return self.api

    def as_device(self, token: str | None = None) -> APIClient:
        self.api.credentials(HTTP_AUTHORIZATION=f"Device {token or self.c.device_token}")
        return self.api

    def send(self, client: APIClient, body: bytes = WEBM, mime: str = "audio/webm", ms: Any = 8400,
             lang: str = "hi-IN,en-IN", **extra: Any):
        headers = dict(extra)
        if ms is not None:
            headers["HTTP_X_ZINWE_DURATION_MS"] = str(ms)
        path = TRANSCRIBE + (f"?lang={lang}" if lang is not None else "")
        return client.generic("POST", path, body, content_type=mime, **headers)

    def month_row(self) -> AiUsageMonth | None:
        return AiUsageMonth.objects.filter(owner=self.c.owner).first()


# --- Plan field, entitlements (S12) --------------------------------------------------------------------------------


class PlanMinutesTests(_Case):
    def test_the_data_migration_sets_the_plan02_numbers(self) -> None:
        self.assertEqual(dict(Plan.objects.filter(code__in=["free", "startups", "teams", "businesses"])
                              .values_list("code", "ai_voice_minutes")),
                         {"free": 30, "startups": 300, "teams": 1000, "businesses": 3000})

    def test_entitlements_follow_the_plan_and_zero_means_off_not_the_fallback(self) -> None:
        self.assertEqual(entitlements_for(self.c.owner).ai_voice_seconds, 300 * 60)
        Plan.objects.filter(code="startups").update(ai_voice_minutes=0)
        self.assertEqual(entitlements_for(self.c.owner).ai_voice_seconds, 0)  # S12: 0 stays 0

    def test_the_fallback_applies_only_when_the_plan_row_is_missing(self) -> None:
        Subscription.objects.filter(owner=self.c.owner).delete()
        Plan.objects.filter(code="free").delete()
        self.assertEqual(entitlements_for(self.c.owner).ai_voice_seconds, FALLBACK_AI_VOICE_MINUTES * 60)

    def test_me_and_the_public_plans_show_the_minutes(self) -> None:
        me = self.as_owner().get("/api/auth/me/").json()
        self.assertEqual(me["entitlements"]["ai_voice_minutes"], 300)
        plans = {p["code"]: p for p in APIClient().get("/api/auth/plans/").json()}
        self.assertEqual(plans["teams"]["ai_voice_minutes"], 1000)

    def test_a_new_plan_row_defaults_to_off(self) -> None:
        plan = Plan.objects.create(code="trial-x", name="Trial X")
        self.assertEqual(Plan.objects.get(pk=plan.pk).ai_voice_minutes, 0)


# --- Ledger ---------------------------------------------------------------------------------------------------------


class LedgerTests(_Case):
    def test_the_month_is_the_calendar_month_in_the_work_time_zone(self) -> None:
        # 31 Dec 19:00 UTC is already 1 Jan 00:30 in India.
        late = datetime(2026, 12, 31, 19, 0, tzinfo=dt_tz.utc)
        self.assertEqual(ledger.month_of(self.c.owner, late), date(2027, 1, 1))
        self.assertEqual(ledger.month_of(self.c.owner, late - timedelta(hours=1)), date(2026, 12, 1))
        self.assertEqual(ledger.resets_at(self.c.owner, date(2026, 12, 1)).isoformat(), "2027-01-01T00:00:00+05:30")
        self.assertEqual(ledger.resets_at(self.c.owner, date(2027, 1, 1)).isoformat(), "2027-02-01T00:00:00+05:30")

    def test_charge_is_ceil_of_the_provider_seconds_else_the_clients_at_least_one(self) -> None:
        self.assertEqual(ledger.charge_seconds(8.2, 99000), 9)
        self.assertEqual(ledger.charge_seconds(None, 8400), 9)
        self.assertEqual(ledger.charge_seconds(None, 1), 1)
        self.assertEqual(ledger.charge_seconds(0.0, 0), 1)

    def test_reserve_then_settle_moves_used_by_the_real_charge(self) -> None:
        held = ledger.reserve(self.c.owner, 9)
        self.assertEqual(self.month_row().used_s, 9)
        left = ledger.settle(held, 12, actor_kind="owner", member_id=None, kind="transcribe", provider="fake",
                             status="ok")
        self.assertEqual((self.month_row().used_s, left), (12, 300 * 60 - 12))
        event = AiUsageEvent.objects.get()
        self.assertEqual((event.seconds, event.status, event.month), (12, "ok", ledger.month_of(self.c.owner)))

    def test_a_failed_call_gives_the_reservation_back(self) -> None:
        held = ledger.reserve(self.c.owner, 30)
        ledger.settle(held, 0, actor_kind="member", member_id=self.c.member.pk, kind="transcribe", provider="fake",
                      status="failed", error="deadline")
        self.assertEqual(self.month_row().used_s, 0)
        self.assertEqual(AiUsageEvent.objects.get().error, "deadline")

    def test_allowed_while_under_the_limit_so_one_clip_can_overrun_then_refused(self) -> None:
        limit = 300 * 60
        AiUsageMonth.objects.create(owner=self.c.owner, month=ledger.month_of(self.c.owner), used_s=limit - 10)
        held = ledger.reserve(self.c.owner, 60)
        ledger.settle(held, 60, actor_kind="owner", member_id=None, kind="transcribe", provider="fake", status="ok")
        self.assertEqual(self.month_row().used_s, limit + 50)  # at most one clip over
        with self.assertRaises(ledger.MinutesUsed) as caught:
            ledger.reserve(self.c.owner, 5)
        self.assertEqual((caught.exception.budget.used_s, caught.exception.budget.left_s), (limit + 50, 0))

    def test_staff_extra_minutes_raise_the_limit(self) -> None:
        AiUsageMonth.objects.create(owner=self.c.owner, month=ledger.month_of(self.c.owner), used_s=300 * 60,
                                    extra_s=600)
        b = ledger.budget(self.c.owner)
        self.assertEqual((b.limit_s, b.left_s), (300 * 60 + 600, 600))
        ledger.reserve(self.c.owner, 10)  # allowed again

    def test_a_plan_with_zero_minutes_refuses_at_once(self) -> None:
        Plan.objects.filter(code="startups").update(ai_voice_minutes=0)
        with self.assertRaises(ledger.MinutesUsed):
            ledger.reserve(self.c.owner, 1)

    def test_a_new_month_starts_at_zero(self) -> None:
        AiUsageMonth.objects.create(owner=self.c.owner, month=date(2026, 11, 1), used_s=300 * 60)
        b = ledger.budget(self.c.owner, at_ist(2026, 12, 1, 0, 1))
        self.assertEqual((b.month, b.used_s), (date(2026, 12, 1), 0))

    def test_prune_drops_events_past_13_months_only(self) -> None:
        old = AiUsageEvent.objects.create(owner=self.c.owner, month=date(2025, 10, 1), actor_kind="owner",
                                          kind="transcribe", status="ok", seconds=5,
                                          created_at=timezone.now() - timedelta(days=400))
        keep = AiUsageEvent.objects.create(owner=self.c.owner, month=date(2026, 1, 1), actor_kind="owner",
                                           kind="transcribe", status="ok", seconds=5,
                                           created_at=timezone.now() - timedelta(days=380))
        self.assertEqual(ledger.prune().events, 1)
        self.assertEqual(list(AiUsageEvent.objects.values_list("pk", flat=True)), [keep.pk])
        self.assertNotEqual(old.pk, keep.pk)

    def test_run_jobs_lists_the_clean_up(self) -> None:
        from z_main.management.commands.run_jobs import JOBS

        self.assertIn(ledger.prune, [job for _, job in JOBS])


@skipUnless(connection.vendor == "postgresql", "row locks need PostgreSQL (SQLite has no SELECT FOR UPDATE)")
class LedgerRaceTests(CommitTestCase):
    """Two calls at the same moment with one clip of room left: both may start (each saw used < limit) only when the
    first hadn't reserved yet; the lock makes the second see the first's reservation, so at most one overruns."""

    def test_two_threads_reserve_under_the_month_lock(self) -> None:
        c = make_company("race", plan="free")  # 30 minutes
        month = ledger.month_of(c.owner)
        AiUsageMonth.objects.create(owner=c.owner, month=month, used_s=30 * 60 - 5)
        results: list[str] = []
        barrier = threading.Barrier(2)

        def call() -> None:
            barrier.wait()
            try:
                ledger.reserve(c.owner, 60)
                results.append("ok")
            except ledger.MinutesUsed:
                results.append("refused")
            finally:
                connection.close()

        threads = [threading.Thread(target=call) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), ["ok", "refused"])
        self.assertEqual(AiUsageMonth.objects.get(owner=c.owner, month=month).used_s, 30 * 60 + 55)


# --- POST /api/voice/transcribe/ ------------------------------------------------------------------------------------


@VOICE_ON
class TranscribeTests(_Case):
    def test_owner_member_and_pc_get_text_and_are_charged(self) -> None:
        for client, kind, member_id in ((self.as_owner, "owner", None), (self.as_member, "member", self.c.member.pk),
                                        (self.as_device, "device", self.c.member.pk)):
            AiUsageEvent.objects.all().delete()
            used_before = self.month_row().used_s if self.month_row() else 0
            r = self.send(client())
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual(r.json(), {"text": "Ananya ko invoice Friday tak bhejna hai", "lang": "hi-IN",
                                        "seconds_charged": 9, "left_s": 300 * 60 - used_before - 9})
            self.assertEqual(r["Cache-Control"], "no-store")
            event = AiUsageEvent.objects.get()
            self.assertEqual((event.actor_kind, event.member_id, event.kind, event.seconds, event.provider,
                              event.status), (kind, member_id, "transcribe", 9, "fake", "ok"))
        self.assertEqual((FAKE.calls, FAKE.last_size, FAKE.last_mime, FAKE.last_langs),
                         (3, len(WEBM), "audio/webm", ["hi-IN", "en-IN"]))

    def test_the_providers_own_seconds_win(self) -> None:
        FAKE.answer_next.append(Transcript("Send the invoice", 4.2, "en-in"))
        r = self.send(self.as_owner(), OGG, "audio/ogg; codecs=opus", ms=9000, lang="en-IN")
        self.assertEqual((r.status_code, r.json()["seconds_charged"], r.json()["text"]), (200, 5, "Send the invoice"))
        self.assertEqual(FAKE.last_mime, "audio/ogg")

    def test_default_languages_when_none_sent(self) -> None:
        self.send(self.as_owner(), lang=None)
        self.assertEqual(FAKE.last_langs, ["hi-IN", "en-IN"])

    def test_bad_audio_answers_400_and_never_reaches_the_provider(self) -> None:
        cases = [
            dict(mime="audio/mpeg"),                     # not webm/ogg
            dict(mime="application/json"),
            dict(body=b"RIFF" + b"\x00" * 100),          # says webm, isn't
            dict(body=OGG),                              # ogg bytes sent as webm
            dict(ms=None), dict(ms="soon"), dict(ms=0),  # no / bad duration
        ]
        for case in cases:
            r = self.send(self.as_owner(), **case)
            self.assertEqual((r.status_code, r.json()["code"]), (400, "bad_audio"), case)
        r = self.send(self.as_owner(), body=b"")
        self.assertEqual((r.status_code, r.json()["code"]), (400, "bad_audio"))
        self.assertEqual(FAKE.calls, 0)
        self.assertIsNone(self.month_row())

    def test_too_long_answers_413(self) -> None:
        r = self.send(self.as_owner(), ms=60001)
        self.assertEqual((r.status_code, r.json()["code"]), (413, "too_long"))
        big = b"\x1a\x45\xdf\xa3" + b"\x00" * (2 * 1024 * 1024)
        r = self.send(self.as_owner(), body=big)
        self.assertEqual((r.status_code, r.json()["code"]), (413, "too_long"))
        self.assertEqual(FAKE.calls, 0)

    def test_exactly_2_mb_and_60_s_are_allowed(self) -> None:
        body = b"\x1a\x45\xdf\xa3" + b"\x00" * (2 * 1024 * 1024 - 4)
        r = self.send(self.as_owner(), body=body, ms=60000)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(FAKE.last_size, 2 * 1024 * 1024)

    def test_bad_language_codes(self) -> None:
        for lang in ("hindi", "hi-IN,en-IN,ta-IN,te-IN", "hi_IN"):
            r = self.send(self.as_owner(), lang=lang)
            self.assertEqual(r.status_code, 400, lang)
            self.assertIn("lang", r.json())

    def test_the_body_is_never_parsed_as_a_form_or_file(self) -> None:
        with mock.patch("rest_framework.request.Request._parse", side_effect=AssertionError("parsed")):
            r = self.send(self.as_owner())
        self.assertEqual(r.status_code, 200, r.content)

    @override_settings(ZINWE_AI_VOICE_ENABLED=False)
    def test_master_switch_off(self) -> None:
        r = self.send(self.as_owner())
        self.assertEqual((r.status_code, r.json()["code"]), (403, "ai_voice_off"))
        self.assertEqual(FAKE.calls, 0)

    @override_settings(ZINWE_STT_PROVIDER="off")
    def test_no_provider_is_off(self) -> None:
        self.assertEqual(self.send(self.as_member()).json()["code"], "ai_voice_off")

    @override_settings(ZINWE_STT_FAKE_ALLOWED=False)
    def test_the_fake_is_never_used_outside_debug_and_tests(self) -> None:
        self.assertIsNone(providers.get())
        self.assertEqual(self.send(self.as_owner()).json()["code"], "ai_voice_off")

    def test_the_owners_members_switch(self) -> None:
        AiVoiceSettings.objects.create(owner=self.c.owner, members_enabled=False)
        for client in (self.as_member, self.as_device):
            r = self.send(client())
            self.assertEqual((r.status_code, r.json()["code"]), (403, "ai_voice_off"))
        self.assertEqual(self.send(self.as_owner()).status_code, 200)  # the owner still has it

    def test_minutes_used_answers_403_and_logs_a_refused_call(self) -> None:
        AiUsageMonth.objects.create(owner=self.c.owner, month=ledger.month_of(self.c.owner), used_s=300 * 60)
        r = self.send(self.as_owner())
        self.assertEqual(r.status_code, 403)
        body = r.json()
        self.assertEqual(body["code"], "ai_minutes_used")
        self.assertEqual((body["used_s"], body["limit_s"], body["upgrade_url"]), (18000, 18000, "/dashboard/billing"))
        self.assertTrue(body["resets_at"].endswith("+05:30"))
        self.assertIn("Voice on this device still works", body["detail"])
        member = self.send(self.as_member()).json()
        self.assertEqual(member["code"], "ai_minutes_used")
        self.assertNotIn("upgrade_url", member)  # members get no upgrade link
        self.assertEqual(FAKE.calls, 0)
        self.assertEqual(list(AiUsageEvent.objects.values_list("status", "seconds")), [("refused", 0)] * 2)

    def test_a_provider_failure_is_503_ai_busy_and_charges_nothing(self) -> None:
        FAKE.fail_next.append("deadline")
        with self.assertLogs("zinwe.voice", "WARNING") as logs:
            r = self.send(self.as_member())
        self.assertEqual((r.status_code, r.json()["code"]), (503, "ai_busy"))
        self.assertEqual(self.month_row().used_s, 0)
        event = AiUsageEvent.objects.get()
        self.assertEqual((event.status, event.seconds, event.error), ("failed", 0, "deadline"))
        self.assertIn("code=deadline", "\n".join(logs.output))

    def test_a_provider_crash_is_a_code_too(self) -> None:
        with mock.patch.object(FAKE, "transcribe", side_effect=RuntimeError(PLANTED)):
            with self.assertLogs("zinwe.voice", "WARNING") as logs:
                r = self.send(self.as_owner())
        self.assertEqual((r.status_code, r.json()["code"]), (503, "ai_busy"))
        self.assertEqual(AiUsageEvent.objects.get().error, "runtimeerror")
        self.assertNotIn(PLANTED, "\n".join(logs.output))

    def test_no_audio_or_text_is_stored_or_logged(self) -> None:
        """S9: the transcript goes back to the caller and nowhere else."""
        from z_live.models import LiveEvent

        import logging

        FAKE.answer_next.append(Transcript(PLANTED, 3.0, "hi-IN"))
        with self.assertLogs(level="DEBUG") as root, self.assertLogs("zinwe", "DEBUG") as ours:
            logging.getLogger().debug("probe")  # assertLogs needs one line on each
            logging.getLogger("zinwe.voice").debug("probe")
            r = self.send(self.as_member())
        self.assertEqual(r.json()["text"], PLANTED)
        self.assertNotIn(PLANTED, "\n".join(root.output + ours.output))
        for model in (AiUsageEvent, AiUsageMonth, Event, LiveEvent):
            for row in model.objects.all().values():
                self.assertNotIn(PLANTED, repr(row), model.__name__)

    def test_a_pc_without_a_member_and_a_member_without_the_notice_are_refused(self) -> None:
        self.assertEqual(self.send(self.as_device(self.c.bare_device_token)).status_code, 403)
        _, token = make_session(self.c.member, consent_version="")
        r = self.send(self.as_member(token))
        self.assertEqual((r.status_code, r.json()["code"]), (403, "consent_required"))
        self.assertEqual(FAKE.calls, 0)

    def test_an_old_app_gets_426(self) -> None:
        from z_apps import versions
        from z_apps.models import AppVersionRule

        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="1.9.0", latest_version="1.9.0")
        versions.clear_cache()
        r = self.send(self.as_member(), HTTP_X_ZINWE_APP="zinwe/1.8.0 (android; 80)")
        self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"))
        r = self.as_member().get(USAGE, HTTP_X_ZINWE_APP="zinwe/1.8.0 (android; 80)")
        self.assertEqual(r.status_code, 426)
        versions.clear_cache()


# --- GET /api/voice/usage/, /api/voice/settings/ ---------------------------------------------------------------------


@VOICE_ON
class UsageAndSettingsTests(_Case):
    def test_owner_usage_with_people(self) -> None:
        self.send(self.as_member())
        self.send(self.as_device())
        self.send(self.as_owner())
        body = self.as_owner().get(USAGE).json()
        self.assertEqual({k: body[k] for k in ("used_s", "limit_s", "extra_s", "left_s", "enabled", "members_enabled")},
                         {"used_s": 27, "limit_s": 18000, "extra_s": 0, "left_s": 17973, "enabled": True,
                          "members_enabled": True})
        self.assertEqual(body["month"], f"{ledger.month_of(self.c.owner):%Y-%m}")
        self.assertEqual(body["by_person"], [
            {"kind": "member", "member_id": self.c.member.pk, "seconds": 18, "name": self.c.member.name},
            {"kind": "owner", "member_id": None, "seconds": 9, "name": "Ananya"},
        ])

    def test_member_and_pc_see_only_what_is_left(self) -> None:
        self.send(self.as_owner())
        for client in (self.as_member, self.as_device):
            body = client().get(USAGE).json()
            self.assertEqual(set(body), {"left_s", "resets_at", "enabled"})
            self.assertEqual((body["left_s"], body["enabled"]), (18000 - 9, True))

    def test_settings_default_on_and_the_owner_switches_members_off(self) -> None:
        self.assertEqual(self.as_owner().get(SETTINGS).json(), {"members_enabled": True})
        r = self.as_owner().patch(SETTINGS, {"members_enabled": False}, format="json")
        self.assertEqual((r.status_code, r.json()), (200, {"members_enabled": False}))
        self.assertFalse(self.as_member().get(USAGE).json()["enabled"])
        self.assertTrue(self.as_owner().get(USAGE).json()["enabled"])
        self.assertTrue(Event.objects.filter(name="voice.members_enabled").exists())
        self.assertEqual(self.as_owner().patch(SETTINGS, {}, format="json").status_code, 400)

    def test_settings_take_the_owners_token_only(self) -> None:
        for client in (self.as_member, self.as_device):
            self.assertIn(client().get(SETTINGS).status_code, (401, 403))
            self.assertIn(client().patch(SETTINGS, {"members_enabled": False}, format="json").status_code, (401, 403))
        self.assertTrue(ledger.members_enabled(self.c.owner))

    def test_each_company_sees_its_own_month(self) -> None:
        other = make_company("voice-b", plan="teams")
        self.send(self.as_owner())
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {other.owner_token}")
        body = self.api.get(USAGE).json()
        self.assertEqual((body["used_s"], body["limit_s"], body["by_person"]), (0, 60000, []))


# --- Staff AI voice API (BD10, §11) --------------------------------------------------------------------------------


@VOICE_ON
class StaffApiTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.staff = User.objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True)
        self.staff_api = APIClient()
        self.staff_api.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=self.staff).key}")

    def test_list_is_numbers_only(self) -> None:
        self.send(self.as_owner())
        FAKE.fail_next.append("http_503")
        self.send(self.as_member())
        body = self.staff_api.get(STAFF).json()
        self.assertEqual(body["month"], f"{ledger.month_of(self.c.owner):%Y-%m}")
        self.assertEqual(body["results"], [{
            "owner_id": self.c.owner.pk, "company": "Ananya Voice", "plan": "startups", "limit_s": 18000,
            "extra_s": 0, "used_s": 9, "calls": 2, "failed": 1, "extra_note": "",
        }])
        self.assertEqual(self.staff_api.get(STAFF, {"month": "2026-13"}).status_code, 400)
        self.assertEqual(self.staff_api.get(STAFF, {"month": "2020-01"}).json()["results"], [])

    def test_extra_minutes_are_saved_logged_and_raise_the_limit(self) -> None:
        month = f"{ledger.month_of(self.c.owner):%Y-%m}"
        r = self.staff_api.put(f"{STAFF}{self.c.owner.pk}/extra/",
                               {"month": month, "extra_minutes": 60, "note": "Launch week"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["extra_s"], r.json()["limit_s"], r.json()["extra_note"]),
                         (3600, 18000 + 3600, "Launch week"))
        row = self.month_row()
        self.assertEqual((row.extra_by, row.extra_note), (self.staff, "Launch week"))
        event = Event.objects.get(name="admin.ai_voice_extra")
        self.assertEqual((event.actor_email, event.properties["extra_minutes"]), ("staff@zinwe.io", 60))
        self.assertEqual(self.as_owner().get(USAGE).json()["extra_s"], 3600)

    def test_extra_refuses_a_past_month_bad_input_and_unknown_owners(self) -> None:
        past = ledger.month_of(self.c.owner) - timedelta(days=1)
        r = self.staff_api.put(f"{STAFF}{self.c.owner.pk}/extra/", {"month": f"{past:%Y-%m}", "extra_minutes": 5},
                               format="json")
        self.assertEqual(r.status_code, 400)
        month = f"{ledger.month_of(self.c.owner):%Y-%m}"
        for body in ({"month": month, "extra_minutes": -1}, {"month": "12-2026", "extra_minutes": 5}, {}):
            self.assertEqual(self.staff_api.put(f"{STAFF}{self.c.owner.pk}/extra/", body, format="json").status_code,
                             400, body)
        self.assertEqual(self.staff_api.put(f"{STAFF}999999/extra/", {"month": month, "extra_minutes": 5},
                                            format="json").status_code, 404)

    @override_settings(ZINWE_STT_PROVIDER="google", ZINWE_STT_GOOGLE_PROJECT="zinwe-test-project",
                       ZINWE_STT_GOOGLE_MODEL="", ZINWE_STT_GOOGLE_CREDENTIALS_FILE="/srv/secret/stt-key.json")
    def test_health_never_shows_a_key_or_a_path(self) -> None:
        AiUsageEvent.objects.create(owner=self.c.owner, month=ledger.month_of(self.c.owner), actor_kind="owner",
                                    kind="transcribe", status="failed", error="deadline")
        AiUsageEvent.objects.create(owner=self.c.owner, month=ledger.month_of(self.c.owner), actor_kind="owner",
                                    kind="transcribe", status="ok", seconds=4)
        r = self.staff_api.get(f"{STAFF}health/")
        self.assertEqual(r.json(), {"provider": "google", "configured": True, "model_set": False, "enabled": True,
                                    "calls_today": 2, "failed_today": 1, "last_error_code": "deadline"})
        self.assertNotIn("stt-key", r.content.decode())
        self.assertNotIn("zinwe-test-project", r.content.decode())
        self.assertIsNone(providers.get())  # no model: google is not called

    def test_staff_routes_refuse_owners_members_and_pcs(self) -> None:
        for client in (self.as_owner, self.as_member, self.as_device):
            for path in (STAFF, f"{STAFF}health/"):
                self.assertIn(client().get(path).status_code, (401, 403))
            self.assertIn(client().put(f"{STAFF}{self.c.owner.pk}/extra/", {"month": "2030-01", "extra_minutes": 9},
                                       format="json").status_code, (401, 403))

    def test_the_plans_editor_reads_and_writes_the_minutes(self) -> None:
        r = self.staff_api.get("/api/admin/pricing/teams/")
        self.assertEqual(r.json()["ai_voice_minutes"], 1000)
        r = self.staff_api.patch("/api/admin/pricing/teams/", {"ai_voice_minutes": 0}, format="json")
        self.assertEqual((r.status_code, r.json()["ai_voice_minutes"]), (200, 0), r.content)
        self.assertEqual(Plan.objects.get(code="teams").ai_voice_minutes, 0)
        self.assertEqual(self.staff_api.patch("/api/admin/pricing/teams/", {"ai_voice_minutes": -5},
                                              format="json").status_code, 400)


# --- The Google provider (never called for real) -------------------------------------------------------------------


class _Response:
    def __init__(self, status_code: int, body: Any) -> None:
        self.status_code, self._body = status_code, body

    def json(self) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class GoogleProviderTests(TestCase):
    def setUp(self) -> None:
        self.provider = google.GoogleTranscriber("proj-1", "asia-south1", "chirp_2", "/no/such/file.json")
        patcher = mock.patch.object(google.GoogleTranscriber, "_token", return_value="tok")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_endpoint_and_body(self) -> None:
        self.assertEqual(google.endpoint("p", "global"),
                         "https://speech.googleapis.com/v2/projects/p/locations/global/recognizers/_:recognize")
        self.assertEqual(google.endpoint("p", "asia-south1"), "https://asia-south1-speech.googleapis.com/v2/projects/"
                                                             "p/locations/asia-south1/recognizers/_:recognize")
        body = google.request_body(b"abc", ["hi-IN", "en-IN"], "chirp_2")
        self.assertEqual(body["content"], "YWJj")
        self.assertEqual(body["config"]["languageCodes"], ["hi-IN", "en-IN"])
        self.assertEqual((body["config"]["model"], body["config"]["autoDecodingConfig"]), ("chirp_2", {}))

    def test_a_good_answer(self) -> None:
        answer = {"results": [{"alternatives": [{"transcript": "Ananya ko invoice"}], "languageCode": "hi-in"},
                              {"alternatives": [{"transcript": " Friday tak "}]}],
                  "metadata": {"totalBilledDuration": "9s"}}
        with mock.patch("requests.post", return_value=_Response(200, answer)) as post:
            got = self.provider.transcribe(WEBM, "audio/webm", ["hi-IN"])
        self.assertEqual(got, Transcript("Ananya ko invoice Friday tak", 9.0, "hi-IN"))
        url = post.call_args.args[0]
        self.assertTrue(url.startswith("https://asia-south1-speech.googleapis.com/v2/projects/proj-1/"))
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer tok")
        self.assertEqual(post.call_args.kwargs["timeout"], google.TIMEOUT_SECONDS)

    def test_silence_and_missing_duration(self) -> None:
        with mock.patch("requests.post", return_value=_Response(200, {})):
            self.assertEqual(self.provider.transcribe(WEBM, "audio/webm", ["hi-IN"]), Transcript("", None, ""))
        self.assertEqual(google._seconds("8.400s"), 8.4)
        self.assertIsNone(google._seconds("soon"))

    def test_errors_become_short_codes_never_the_body(self) -> None:
        import requests

        cases = [
            (_Response(429, {"error": {"status": "RESOURCE_EXHAUSTED", "message": PLANTED}}), "resource_exhausted"),
            (_Response(500, ValueError("not json")), "http_500"),
            (_Response(200, ValueError("not json")), "bad_answer"),
            (_Response(200, ["not", "a", "dict"]), "bad_answer"),
        ]
        for response, code in cases:
            with mock.patch("requests.post", return_value=response):
                with self.assertRaises(ProviderError) as caught:
                    self.provider.transcribe(WEBM, "audio/webm", ["hi-IN"])
            self.assertEqual(caught.exception.code, code)
            self.assertNotIn(PLANTED, str(caught.exception))
        with mock.patch("requests.post", side_effect=requests.Timeout()):
            with self.assertRaises(ProviderError) as caught:
                self.provider.transcribe(WEBM, "audio/webm", ["hi-IN"])
        self.assertEqual(caught.exception.code, "deadline")

    def test_a_bad_key_file_is_the_auth_code(self) -> None:
        mock.patch.stopall()
        with self.assertRaises(ProviderError) as caught:
            self.provider.transcribe(WEBM, "audio/webm", ["hi-IN"])
        self.assertEqual(caught.exception.code, "auth")

    @override_settings(ZINWE_STT_PROVIDER="google", ZINWE_STT_GOOGLE_PROJECT="p", ZINWE_STT_GOOGLE_MODEL="m",
                       ZINWE_STT_GOOGLE_CREDENTIALS_FILE="/x.json", ZINWE_STT_GOOGLE_LOCATION="global")
    def test_get_builds_google_only_when_fully_configured(self) -> None:
        got = providers.get()
        self.assertIsInstance(got, google.GoogleTranscriber)
        self.assertIs(providers.get(), got)  # one per process and configuration
        self.assertEqual(providers.status(), providers.Status("google", True, True))
        with override_settings(ZINWE_STT_GOOGLE_CREDENTIALS_FILE=""):
            self.assertIsNone(providers.get())
            self.assertFalse(providers.status().configured)

    @override_settings(ZINWE_STT_PROVIDER="off")
    def test_off_by_default(self) -> None:
        self.assertIsNone(providers.get())
        self.assertEqual(providers.status(), providers.Status("off", False, False))
