"""
v2.0 PLAN-02 / PLAN-04 (specs/v20.md V11 limit error, V16): the owner's usage readout `GET /api/auth/usage/`, the
member's `me.ai_voice` state, the v2.0 fields of the 403 at the limit, and the AI minutes emails (`run_jobs`).

Mail goes to Django's test outbox only; nothing is ever sent for real.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from datetime import timezone as dt_tz
from typing import Any

from django.core import mail
from django.test import override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_auth.entitlements import next_plan
from z_auth.models import Plan, User
from z_devices.models import Device

from . import ledger, usage
from .models import AiUsageEvent, AiUsageMonth, AiVoiceSettings, UsageNotice
from .tests import VOICE_ON, _Case

USAGE = "/api/auth/usage/"
ME = "/api/member/me/"
LIMIT = 300 * 60  # the startups plan of `_Case`


class _UsageCase(_Case):
    def use(self, seconds: int, extra_s: int = 0) -> AiUsageMonth:
        row, _ = AiUsageMonth.objects.update_or_create(owner=self.c.owner, month=ledger.month_of(self.c.owner),
                                                       defaults={"used_s": seconds, "extra_s": extra_s})
        return row

    def readout(self) -> dict[str, Any]:
        r = self.as_owner().get(USAGE)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r["Cache-Control"], "no-store")
        return r.json()


class NextPlanTests(_UsageCase):
    def test_the_next_active_plan_by_sort_order(self) -> None:
        plans = {p.code: p for p in Plan.objects.all()}
        self.assertEqual(next_plan(plans["free"]).code, "startups")
        self.assertEqual(next_plan(plans["startups"]).code, "teams")
        self.assertEqual(next_plan(plans["teams"]).code, "businesses")
        self.assertIsNone(next_plan(plans["businesses"]))
        Plan.objects.filter(code="teams").update(is_active=False)
        self.assertEqual(next_plan(plans["startups"]).code, "businesses")  # an inactive plan is skipped
        self.assertEqual(next_plan(None).code, "free")

    def test_a_legacy_plan_gets_the_active_plan_at_its_tier(self) -> None:
        # Wave 17 finding 11: `pro` (inactive, sort 30) tied with `businesses` (sort 30) and the code tie-break
        # skipped it, so a legacy pro owner at the limit got no upgrade plan.
        plans = {p.code: p for p in Plan.objects.all()}
        self.assertFalse(plans["pro"].is_active or plans["early-access"].is_active)
        self.assertEqual(next_plan(plans["pro"]).code, "businesses")
        self.assertEqual(next_plan(plans["early-access"]).code, "startups")
        # Above every active plan: the first active plan with more AI minutes, else none.
        Plan.objects.filter(code="pro").update(sort_order=99)
        self.assertEqual(next_plan(Plan.objects.get(code="pro")).code, "startups")  # 300 > the legacy 30
        Plan.objects.filter(code="pro").update(ai_voice_minutes=5000)
        self.assertIsNone(next_plan(Plan.objects.get(code="pro")))


class ReadoutTests(_UsageCase):
    def test_the_shape_and_the_plan_numbers(self) -> None:
        self.use(4210)
        body = self.readout()
        self.assertEqual(set(body), {"period", "plan", "ai_voice", "pcs", "history_days", "chat_history_days",
                                     "file_max_mb", "next_plan"})
        month = ledger.month_of(self.c.owner)
        self.assertEqual(body["period"]["from"], month.isoformat())
        self.assertEqual(body["period"]["resets_on"], ledger.resets_on(self.c.owner, month).isoformat())
        self.assertEqual(date.fromisoformat(body["period"]["to"]) + timedelta(days=1),
                         date.fromisoformat(body["period"]["resets_on"]))
        self.assertEqual(body["plan"], {"code": "startups", "name": Plan.objects.get(code="startups").name})
        self.assertEqual(body["ai_voice"], {"limit_minutes": 300, "used_seconds": 4210, "used_minutes": 71,
                                            "percent": 23, "state": "ok"})
        startups = Plan.objects.get(code="startups")
        self.assertEqual(body["pcs"], {"used": Device.objects.filter(owner=self.c.owner, is_revoked=False).count(),
                                       "limit": startups.max_devices})
        self.assertEqual((body["history_days"], body["chat_history_days"], body["file_max_mb"]),
                         (startups.history_days, startups.chat_history_days, startups.file_max_mb))
        teams = Plan.objects.get(code="teams")
        self.assertEqual(body["next_plan"], {"code": "teams", "name": teams.name, "ai_voice_minutes": 1000,
                                             "max_devices": teams.max_devices})
        text = str(body)
        for word in ("price", "inr", "usd", "coupon", "₹"):
            self.assertNotIn(word, text.lower())  # never a price or a code

    def test_usage_maths_at_79_80_and_100_percent(self) -> None:
        cases = [(14399, 79, "ok"), (14400, 80, "near"), (17999, 99, "near"), (18000, 100, "used_up"),
                 (18050, 100, "used_up")]  # a call already started may run one clip over: still 100
        for used, percent, state in cases:
            with self.subTest(used=used):
                self.use(used)
                ai = self.readout()["ai_voice"]
                self.assertEqual((ai["percent"], ai["state"]), (percent, state))
        self.use(61)
        self.assertEqual(self.readout()["ai_voice"]["used_minutes"], 2)  # ceil(seconds / 60)

    def test_staff_extra_minutes_count_in_the_limit(self) -> None:
        self.use(18000, extra_s=600)
        ai = self.readout()["ai_voice"]
        self.assertEqual((ai["limit_minutes"], ai["state"]), (310, "near"))

    def test_off_when_the_limit_is_zero_and_null_next_plan_at_the_top(self) -> None:
        Plan.objects.filter(code="startups").update(ai_voice_minutes=0)
        ai = self.readout()["ai_voice"]
        self.assertEqual((ai["limit_minutes"], ai["percent"], ai["state"]), (0, 0, "off"))
        top = User.objects.create_user("top@usage.in", "pw-12345678", full_name="Top Owner")
        from z_auth._testing import give_plan

        give_plan(top, "businesses")
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=top).key}")
        self.assertIsNone(self.api.get(USAGE).json()["next_plan"])

    def test_only_the_owners_token(self) -> None:
        refused = {
            "member": f"Member {self.c.member_token}",
            "pc": f"Device {self.c.device_token}",
        }
        for kind, header in refused.items():
            with self.subTest(kind=kind):
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION=header)
                self.assertEqual(client.get(USAGE).status_code, 401)
        self.assertEqual(APIClient().get(USAGE).status_code, 401)
        cookie = APIClient()
        cookie.force_login(self.c.owner)
        self.assertIn(cookie.get(USAGE).status_code, (401, 403))  # a session cookie is never enough
        staff = User.objects.create_superuser("ops@usage.local", "ops-12345678")
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=staff).key}")
        self.assertEqual(client.get(USAGE).status_code, 403)


class MemberStateTests(_UsageCase):
    def state(self) -> dict[str, Any]:
        r = self.as_member().get(ME)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["ai_voice"]

    @VOICE_ON
    def test_words_only_never_numbers(self) -> None:
        for used, state in ((0, "ok"), (14400, "near"), (18000, "used_up")):
            with self.subTest(used=used):
                self.use(used)
                self.assertEqual(self.state(), {"state": state})

    @VOICE_ON
    def test_off_when_cloud_voice_cannot_run_for_the_member(self) -> None:
        AiVoiceSettings.objects.create(owner=self.c.owner, members_enabled=False)
        self.assertEqual(self.state(), {"state": "off"})
        AiVoiceSettings.objects.filter(owner=self.c.owner).update(members_enabled=True)
        Plan.objects.filter(code="startups").update(ai_voice_minutes=0)
        self.assertEqual(self.state(), {"state": "off"})

    def test_off_while_the_server_switch_is_off(self) -> None:
        self.assertEqual(self.state(), {"state": "off"})


@VOICE_ON
class LimitErrorV11Tests(_UsageCase):
    def test_owner_gets_resets_on_and_the_next_plan_members_never_do(self) -> None:
        self.use(LIMIT)
        r = self.send(self.as_owner())
        self.assertEqual(r.status_code, 403)
        body = r.json()
        month = ledger.month_of(self.c.owner)
        self.assertEqual(body["code"], "ai_minutes_used")  # the v1.9 wire code stays
        self.assertEqual(body["resets_on"], ledger.resets_on(self.c.owner, month).isoformat())
        self.assertEqual((body["upgrade_plan"], body["upgrade_plan_name"]),
                         ("teams", Plan.objects.get(code="teams").name))
        member = self.send(self.as_member()).json()
        self.assertEqual((member["code"], member["resets_on"]), ("ai_minutes_used", body["resets_on"]))
        for key in ("upgrade_plan", "upgrade_plan_name", "upgrade_url"):
            self.assertNotIn(key, member)

    def test_members_and_pcs_get_only_code_detail_and_reset_days(self) -> None:
        # V11 + wave 17 finding 13: no used_s / limit_s (they give the plan size away), no upgrade fields.
        self.use(LIMIT)
        month = ledger.month_of(self.c.owner)
        day = ledger.resets_on(self.c.owner, month)
        for client in (self.as_member(), self.as_device()):
            r = self.send(client)
            self.assertEqual(r.status_code, 403)
            body = r.json()
            self.assertEqual(set(body), {"code", "detail", "resets_at", "resets_on"})
            self.assertEqual((body["code"], body["resets_on"]), ("ai_minutes_used", day.isoformat()))
            self.assertIn(f"They come back on {day.day} {day:%b}.", body["detail"])
            self.assertIn("Voice on this device still works", body["detail"])
        owner = self.send(self.as_owner()).json()
        self.assertEqual((owner["used_s"], owner["limit_s"]), (LIMIT, LIMIT))  # the owner keeps the v1.9 numbers
        self.assertEqual(owner["detail"], body["detail"])

    def test_the_top_plan_has_no_upgrade_plan(self) -> None:
        Plan.objects.filter(code="startups").update(sort_order=99)
        self.use(LIMIT)
        body = self.send(self.as_owner()).json()
        self.assertEqual((body["upgrade_plan"], body["upgrade_plan_name"]), (None, None))

    def test_resets_on_rolls_over_in_the_work_zone(self) -> None:
        # 31 Dec 20:00 UTC is 1 Jan 01:30 in India: January's minutes, back on 1 Feb.
        now = datetime(2026, 12, 31, 20, 0, tzinfo=dt_tz.utc)
        month = ledger.month_of(self.c.owner, now)
        self.assertEqual(month, date(2027, 1, 1))
        self.assertEqual(ledger.resets_on(self.c.owner, month), date(2027, 2, 1))


@override_settings(ZINWE_APP_URL="https://dev.frontend.zinwe.io")
class NudgeTests(_UsageCase):
    def setUp(self) -> None:
        super().setUp()
        mail.outbox.clear()

    def run_job(self, now: datetime | None = None) -> int:
        return usage.send_nudges(now).sent

    def test_each_level_is_sent_once_a_month(self) -> None:
        self.use(14000)
        self.assertEqual(self.run_job(), 0)  # 77 %: nothing
        self.use(14400)
        self.assertEqual(self.run_job(), 1)
        self.assertEqual(self.run_job(), 0)  # never twice
        self.assertEqual(mail.outbox[0].to, [self.c.owner.email])
        self.assertEqual(mail.outbox[0].subject, "Your team has used 80% of this month's AI voice minutes")
        self.use(18000)
        self.assertEqual(self.run_job(), 1)
        self.assertEqual(self.run_job(), 0)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[1].subject, "Your team has used this month's AI voice minutes")
        period = f"{ledger.month_of(self.c.owner):%Y-%m}"
        self.assertEqual(sorted(UsageNotice.objects.filter(owner=self.c.owner).values_list("period", "level")),
                         [(period, "near"), (period, "used_up")])

    def test_the_email_is_plain_text_with_usage_reset_and_next_plan_and_no_price(self) -> None:
        self.use(18000)
        self.run_job()
        email = mail.outbox[0]
        self.assertEqual(email.alternatives, [])  # plain text only, no HTML, no inline images
        self.assertEqual(email.attachments, [])
        body = email.body
        self.assertIn("Hi Ananya,", body)
        self.assertIn("all 300 AI voice minutes", body)
        reset = ledger.resets_on(self.c.owner, ledger.month_of(self.c.owner))
        self.assertIn(f"until {reset.day} {reset:%b}", body)
        self.assertIn("The Teams plan has 1000 AI voice minutes a month", body)
        self.assertIn("https://dev.frontend.zinwe.io/app/settings/billing", body)
        for word in ("₹", "INR", "price", "ZINWE2", "coupon", "<"):
            self.assertNotIn(word, body)

    def test_the_email_links_the_same_page_as_the_owners_403(self) -> None:
        # Wave 17 findings 4/14: one upgrade path for the 403s and the emails, and it is a real portal route.
        self.assertEqual(ledger.UPGRADE_PATH, "/app/settings/billing")
        self.use(LIMIT)
        with VOICE_ON:
            path = self.send(self.as_owner()).json()["upgrade_url"]
        self.assertEqual(path, ledger.UPGRADE_PATH)
        self.run_job()
        self.assertIn(f"https://dev.frontend.zinwe.io{path}", mail.outbox[0].body)

    def hold(self, seconds: int = ledger.MAX_CLIP_SECONDS) -> AiUsageEvent:
        """A call still running: its hold is in `used_s` and a `pending` event (as `ledger.reserve` writes them)."""
        row = AiUsageMonth.objects.get(owner=self.c.owner, month=ledger.month_of(self.c.owner))
        AiUsageMonth.objects.filter(pk=row.pk).update(used_s=row.used_s + seconds)
        return AiUsageEvent.objects.create(owner=self.c.owner, month=row.month, actor_kind="owner",
                                           kind=AiUsageEvent.Kind.TRANSCRIBE, seconds=seconds,
                                           status=AiUsageEvent.Status.PENDING)

    def settle(self, event: AiUsageEvent, charged: int) -> None:
        r = ledger.Reservation(self.c.owner.pk, event.month, event.seconds, LIMIT, event.pk)
        ledger.settle(r, charged, provider="fake", status=AiUsageEvent.Status.OK)

    def test_a_running_calls_hold_never_sends_an_email(self) -> None:
        # Wave 17 finding 2: a transcription holds 60 s whatever its length. Settled 14380 s (79.9 %) + a hold is
        # over 80 % for the few seconds the call runs; the job must not spend the month's "near" email on it.
        self.use(14380)
        event = self.hold()
        self.assertGreaterEqual(AiUsageMonth.objects.get().used_s * 100, 80 * LIMIT)
        self.assertEqual(self.run_job(), 0)
        self.assertFalse(UsageNotice.objects.exists())
        self.settle(event, 5)  # the clip was 5 s: still under 80 %
        self.assertEqual(self.run_job(), 0)
        self.use(14400)  # the real crossing later still sends
        self.assertEqual(self.run_job(), 1)
        self.assertEqual(mail.outbox[0].subject, "Your team has used 80% of this month's AI voice minutes")

    def test_a_hold_over_the_limit_sends_near_not_used_up(self) -> None:
        self.use(LIMIT - 10)
        event = self.hold()
        self.assertEqual(self.run_job(), 1)  # 99.9 % settled: the 80 % email, not "used up"
        self.assertEqual(list(UsageNotice.objects.values_list("level", flat=True)), ["near"])
        self.settle(event, 10)  # now really at 100 %
        self.assertEqual(self.run_job(), 1)
        self.assertEqual(mail.outbox[1].subject, "Your team has used this month's AI voice minutes")

    def test_settled_budget_leaves_out_only_pending_holds(self) -> None:
        self.use(1000)
        self.hold(60)
        AiUsageEvent.objects.create(owner=self.c.owner, month=ledger.month_of(self.c.owner), actor_kind="owner",
                                    kind=AiUsageEvent.Kind.COMMAND, seconds=7, status=AiUsageEvent.Status.OK)
        self.assertEqual((ledger.budget(self.c.owner).used_s, ledger.settled_budget(self.c.owner).used_s),
                         (1060, 1000))
        AiUsageMonth.objects.all().delete()
        self.assertEqual(ledger.settled_budget(self.c.owner).used_s, 0)  # no month row yet: nothing used

    def test_straight_to_used_up_sends_only_that_one(self) -> None:
        self.use(18000)
        self.assertEqual(self.run_job(), 1)
        self.use(18000, extra_s=3600)  # staff extra brings it back under 100 % but over 80 %
        self.assertEqual(self.run_job(), 0)  # no "80 %" email after the "used up" one
        self.assertEqual(len(mail.outbox), 1)

    def test_a_new_month_starts_again(self) -> None:
        now = timezone.now()
        self.use(18000)
        self.run_job(now)
        nxt = ledger.resets_at(self.c.owner, ledger.month_of(self.c.owner, now)) + timedelta(hours=1)
        AiUsageMonth.objects.create(owner=self.c.owner, month=ledger.month_of(self.c.owner, nxt), used_s=18000)
        self.assertEqual(self.run_job(nxt), 1)
        self.assertEqual(UsageNotice.objects.filter(owner=self.c.owner, level="used_up").count(), 2)

    def test_off_plans_inactive_owners_and_no_use_get_nothing(self) -> None:
        self.use(18000)
        Plan.objects.filter(code="startups").update(ai_voice_minutes=0)
        self.assertEqual(self.run_job(), 0)  # limit 0 = off, not "used up"
        Plan.objects.filter(code="startups").update(ai_voice_minutes=300)
        User.objects.filter(pk=self.c.owner.pk).update(is_active=False)
        self.assertEqual(self.run_job(), 0)
        self.assertEqual(mail.outbox, [])

    def test_run_jobs_lists_it(self) -> None:
        from z_main.management.commands.run_jobs import JOBS

        self.assertIn(("AI minutes emails", usage.send_nudges), JOBS)
        self.use(18000)
        self.assertEqual(usage.send_nudges().summary(), "1 AI minutes emails sent")
