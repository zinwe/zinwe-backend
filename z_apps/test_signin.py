"""
BE-03 K2: member sign-in (contract `core.md` §4.1, §4.1.1, §4.5; `member-api.md` S1–S3, T-SIGN; core §10.1
"Member sign-in", "Reviewer code (F-03)", "Consent (F-11)").
"""
from __future__ import annotations

import re
from datetime import timedelta
from typing import Any
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from z_analytics.models import Event
from z_auth import otp
from z_auth.models import OneTimeCode, User
from z_devices.models import Member

from . import review, services
from ._testing import make_company
from .models import MemberAppAccess, MemberPick, MemberSession
from .tokens import hash_member_token

CODE = "/api/member/auth/code/"
VERIFY = "/api/member/auth/verify/"
SELECT = "/api/member/auth/select/"
ME = "/api/member/me/"
CODE_RE = re.compile(r"^\s+(\d{6})\s*$", re.MULTILINE)
CLIENT = {"app": "zinwe", "platform": "android", "device_name": "Pixel 8", "os_version": "Android 15",
          "app_version": "1.7.0", "install_id": "inst-1"}
DEMO = "reviewer@kitecrestdigital.com"


def sent_codes(email: str) -> list[str]:
    return [m.group(1) for msg in mail.outbox if email in msg.to for m in [CODE_RE.search(msg.body)] if m]


@override_settings(ZINWE_MEMBER_CODE_INLINE=True)
class _SignInCase(TestCase):
    def setUp(self) -> None:
        cache.clear()
        review._parse.cache_clear()
        self.client = APIClient()
        self.c = make_company("acme")

    def ask(self, email: str) -> Any:
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(CODE, {"email": email}, format="json")

    def verify(self, email: str, code: str, client: dict | None = None) -> Any:
        return self.client.post(VERIFY, {"email": email, "code": code, "client": client or CLIENT}, format="json")

    def code_for(self, email: str) -> str:
        self.assertEqual(self.ask(email).status_code, 200)
        return sent_codes(email)[-1]


class CodeRequestTests(_SignInCase):
    """S1: the same answer whatever the email; the code goes out only to an eligible member."""

    def test_same_answer_for_unknown_inactive_and_valid_emails(self) -> None:
        gone = make_company("gone")
        Member.objects.filter(pk=gone.member.pk).update(is_active=False)
        answers = [self.ask(e) for e in ("nobody@nowhere.in", gone.member.email, self.c.member.email)]
        for response in answers:
            self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual({r.content for r in answers}, {answers[0].content})
        self.assertEqual(answers[0].json(), {"detail": services.CODE_SENT_DETAIL, "retry_after": 60})
        # Only the eligible member got an email; every request still counted (no enumeration through the limits).
        self.assertEqual([m.to for m in mail.outbox], [[self.c.member.email]])
        self.assertEqual(OneTimeCode.objects.filter(purpose=OneTimeCode.Purpose.MEMBER_LOGIN).count(), 3)

    def test_the_email_is_plain_with_no_inline_image(self) -> None:
        self.ask(self.c.member.email)
        message = mail.outbox[0]
        self.assertEqual(message.subject, "Your Zinwe app sign-in code")
        self.assertIn("Karan", message.body)
        self.assertRegex(message.body, CODE_RE)
        self.assertEqual(message.attachments, [])
        html = message.alternatives[0][0] if message.alternatives else ""
        self.assertNotIn("cid:", html)

    def test_app_access_off_gets_no_email_at_step_one(self) -> None:
        MemberAppAccess.objects.create(member=self.c.member, enabled=False)
        self.assertEqual(self.ask(self.c.member.email).status_code, 200)
        self.assertEqual(mail.outbox, [])

    def test_cooldown_answers_429_with_retry_after(self) -> None:
        self.ask(self.c.member.email)
        response = self.ask(self.c.member.email)
        self.assertEqual(response.status_code, 429)
        self.assertGreater(response.json()["retry_after"], 0)

    def test_bad_email_is_a_field_error(self) -> None:
        self.assertEqual(self.client.post(CODE, {"email": "nope"}, format="json").status_code, 400)


class VerifyTests(_SignInCase):
    """S2: one company signs in at once; several answer a pick list; errors only after a correct code."""

    def test_one_company_signs_in(self) -> None:
        code = self.code_for(self.c.member.email)
        response = self.verify(self.c.member.email.upper(), code)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["token"].startswith("zm_"))
        session = MemberSession.objects.get(token_hash=hash_member_token(body["token"]))
        self.assertEqual(session.member_id, self.c.member.pk)
        self.assertEqual((session.app, session.platform, session.device_name, session.install_id, session.app_version),
                         ("zinwe", "android", "Pixel 8", "inst-1", "1.7.0"))
        self.assertEqual(session.signed_in_via, "code")
        self.assertEqual(body["session"]["id"], str(session.pk))
        self.assertTrue(body["session"]["current"])
        self.assertEqual(set(body["session"]), {"id", "app", "platform", "device_name", "app_version",
                                                "signed_in_at", "last_used_at", "current"})
        self.assertEqual(body["member"]["id"], self.c.member.pk)
        self.assertEqual(body["member"]["email"], self.c.member.email)
        self.assertIn("picture_url", body["member"])
        self.assertEqual(body["company"]["owner_first_name"], "Ananya")
        # A new session hasn't accepted the member notice yet (core §4.5).
        self.assertTrue(body["consent"]["needs_acceptance"])
        self.assertIsNone(body["consent"]["version"])
        # The token works on a member route.
        self.client.credentials(HTTP_AUTHORIZATION=f"Member {body['token']}")
        self.assertEqual(self.client.get(ME).status_code, 200)

    def test_the_code_works_once(self) -> None:
        code = self.code_for(self.c.member.email)
        self.assertEqual(self.verify(self.c.member.email, code).status_code, 200)
        response = self.verify(self.c.member.email, code)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "invalid_code")

    def test_wrong_code_and_five_wrong_tries_burn_it(self) -> None:
        code = self.code_for(self.c.member.email)
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(otp.MAX_ATTEMPTS):
            response = self.verify(self.c.member.email, wrong)
            self.assertEqual(response.status_code, 400)
            self.assertEqual(response.json()["code"], "invalid_code")
        self.assertEqual(self.verify(self.c.member.email, code).json()["code"], "invalid_code")  # burnt
        self.assertEqual(MemberSession.objects.filter(member=self.c.member).count(), 1)  # only the fixture's

    def test_unknown_email_with_any_code_is_invalid(self) -> None:
        otp.issue_code("nobody@nowhere.in", OneTimeCode.Purpose.MEMBER_LOGIN)
        response = self.verify("nobody@nowhere.in", "123456")
        self.assertEqual(response.json()["code"], "invalid_code")

    def test_an_owner_login_code_is_not_a_member_code(self) -> None:
        owner_code = otp.issue_code(self.c.member.email, OneTimeCode.Purpose.LOGIN)
        self.assertEqual(self.verify(self.c.member.email, owner_code).json()["code"], "invalid_code")

    def test_app_access_off_is_said_only_after_a_correct_code(self) -> None:
        code = self.code_for(self.c.member.email)
        MemberAppAccess.objects.create(member=self.c.member, enabled=False)
        self.assertEqual(self.verify(self.c.member.email, "999999" if code != "999999" else "888888"
                                     ).json()["code"], "invalid_code")
        response = self.verify(self.c.member.email, code)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "app_access_off")
        self.assertIn("Ananya", response.json()["detail"])

    def test_member_removed_and_company_blocked_after_a_correct_code(self) -> None:
        code = self.code_for(self.c.member.email)
        Member.objects.filter(pk=self.c.member.pk).update(is_active=False)
        self.assertEqual(self.verify(self.c.member.email, code).json()["code"], "member_inactive")
        Member.objects.filter(pk=self.c.member.pk).update(is_active=True)
        OneTimeCode.objects.all().delete()  # past the resend cooldown
        code = otp.issue_code(self.c.member.email, OneTimeCode.Purpose.MEMBER_LOGIN)
        User.objects.filter(pk=self.c.owner.pk).update(is_active=False)
        response = self.verify(self.c.member.email, code)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "member_inactive")
        self.assertIn("company's Zinwe account is not active", response.json()["detail"])

    def test_every_plan_gets_member_sign_in(self) -> None:
        # DECISIONS D7: no plan gate (never `plan_no_app`), Free included.
        free = make_company("freeco", plan="free")
        code = otp.issue_code(free.member.email, OneTimeCode.Purpose.MEMBER_LOGIN)
        self.assertEqual(self.verify(free.member.email, code).status_code, 200)

    def test_ten_sessions_at_most_the_oldest_goes(self) -> None:
        first = MemberSession.objects.get(member=self.c.member)  # the fixture's phone, used an hour ago
        MemberSession.objects.filter(pk=first.pk).update(last_used_at=timezone.now() - timedelta(hours=1))
        for i in range(services.MAX_SESSIONS):
            services.create_session(self.c.member, services.ClientInfo(platform="android", install_id=f"i{i}"))
        live = MemberSession.objects.filter(member=self.c.member, revoked_at__isnull=True)
        self.assertEqual(live.count(), services.MAX_SESSIONS)
        first.refresh_from_db()
        self.assertEqual(first.revoke_reason, "too_many")
        self.assertIsNotNone(first.revoked_at)

    def test_failed_verifies_are_throttled_per_email_and_ip(self) -> None:
        self.code_for(self.c.member.email)
        with _rates(member_login="3/hour"):
            for _ in range(3):
                self.assertEqual(self.verify(self.c.member.email, "000001").status_code, 400)
            self.assertEqual(self.verify(self.c.member.email, "000001").status_code, 429)
            # Another email from the same address still gets its tries (CGNAT offices, J5-22).
            self.assertEqual(self.verify("someone@else.in", "000001").status_code, 400)

    def test_ip_throttle_ignores_a_spoofed_first_forwarded_hop(self) -> None:
        # Behind one trusted proxy (NUM_PROXIES=1) the ident is the hop nginx appended, so a client can't get a fresh
        # bucket by inventing X-Forwarded-For values (wave2 K1 report item 3).
        with _rates(member_login_ip="2/hour"), _proxies(1):
            for spoof in ("1.1.1.1", "2.2.2.2"):
                response = self.client.post(VERIFY, {"email": "a@b.in", "code": "1"}, format="json",
                                            HTTP_X_FORWARDED_FOR=f"{spoof}, 10.0.0.7")
                self.assertEqual(response.status_code, 400)
            response = self.client.post(VERIFY, {"email": "a@b.in", "code": "1"}, format="json",
                                        HTTP_X_FORWARDED_FOR="3.3.3.3, 10.0.0.7")
            self.assertEqual(response.status_code, 429)


def _rates(**rates: str) -> Any:
    """DRF reads the rates once, into the shared `SimpleRateThrottle.THROTTLE_RATES` dict: patch that."""
    from unittest import mock

    from rest_framework.throttling import SimpleRateThrottle

    return mock.patch.dict(SimpleRateThrottle.THROTTLE_RATES, rates)


def _proxies(n: int) -> Any:
    from django.conf import settings

    return override_settings(REST_FRAMEWORK={**settings.REST_FRAMEWORK, "NUM_PROXIES": n})


class PickTests(_SignInCase):
    """S2 several companies + S3 select: single use, bound to the email and the member ids verify found."""

    def setUp(self) -> None:
        super().setUp()
        self.other = make_company("beta")
        self.second = Member.objects.create(owner=self.other.owner, name="Karan Beta", email=self.c.member.email)

    def choose(self) -> dict:
        code = self.code_for(self.c.member.email)
        response = self.verify(self.c.member.email, code)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def select(self, pick: str, member_id: Any) -> Any:
        return self.client.post(SELECT, {"pick_token": pick, "member_id": member_id, "client": CLIENT}, format="json")

    def test_several_companies_answer_a_pick_list(self) -> None:
        body = self.choose()
        self.assertNotIn("token", body)
        self.assertEqual(body["expires_in"], 300)
        self.assertEqual({c["member_id"] for c in body["choose"]}, {self.c.member.pk, self.second.pk})
        self.assertEqual(set(body["choose"][0]), {"member_id", "company", "owner_first_name"})
        response = self.select(body["pick_token"], self.second.pk)
        self.assertEqual(response.status_code, 200, response.content)
        session = MemberSession.objects.get(token_hash=hash_member_token(response.json()["token"]))
        self.assertEqual((session.member_id, session.owner_id), (self.second.pk, self.other.owner.pk))

    def test_a_pick_works_once(self) -> None:
        body = self.choose()
        self.assertEqual(self.select(body["pick_token"], self.second.pk).status_code, 200)
        response = self.select(body["pick_token"], self.c.member.pk)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["code"], "pick_expired")

    def test_a_member_outside_the_pick_is_refused_and_the_pick_survives(self) -> None:
        body = self.choose()
        stranger = make_company("gamma").member
        self.assertEqual(self.select(body["pick_token"], stranger.pk).json()["code"], "pick_expired")
        self.assertEqual(self.select(body["pick_token"], "x").json()["code"], "pick_expired")
        self.assertEqual(self.select(body["pick_token"], self.c.member.pk).status_code, 200)

    def test_expired_and_unknown_picks(self) -> None:
        body = self.choose()
        MemberPick.objects.filter(pk=body["pick_token"]).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.select(body["pick_token"], self.second.pk).json()["code"], "pick_expired")
        self.assertEqual(self.select("not-a-uuid", self.second.pk).json()["code"], "pick_expired")
        self.assertEqual(self.select("6f0e3c1e-0000-4000-8000-000000000000", self.second.pk).json()["code"],
                         "pick_expired")

    def test_only_eligible_companies_are_listed(self) -> None:
        MemberAppAccess.objects.create(member=self.second, enabled=False)
        code = self.code_for(self.c.member.email)
        body = self.verify(self.c.member.email, code).json()
        self.assertIn("token", body)  # one company left: signed straight in
        self.assertEqual(body["member"]["id"], self.c.member.pk)

    def test_a_company_switched_off_after_verify_answers_its_403(self) -> None:
        body = self.choose()
        MemberAppAccess.objects.create(member=self.second, enabled=False)
        response = self.select(body["pick_token"], self.second.pk)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "app_access_off")

    def test_a_refused_pick_cannot_be_used_again(self) -> None:
        # Wave 2 K2 finding 12: the 403 spends the pick (single use, core §4.1); no rollback brings it back.
        body = self.choose()
        access = MemberAppAccess.objects.create(member=self.second, enabled=False)
        self.assertEqual(self.select(body["pick_token"], self.second.pk).json()["code"], "app_access_off")
        self.assertIsNotNone(MemberPick.objects.get(pk=body["pick_token"]).used_at)
        access.enabled = True
        access.save()
        response = self.select(body["pick_token"], self.c.member.pk)
        self.assertEqual((response.status_code, response.json()["code"]), (400, "pick_expired"))


@override_settings(ZINWE_REVIEW_LOGINS=f"{DEMO}:482913,owner@acme.in:482913,bad@kitecrestdigital.com:111111")
class ReviewerCodeTests(_SignInCase):
    """Core §4.1.1 (F-03): the Play reviewer's fixed code."""

    def setUp(self) -> None:
        super().setUp()
        patcher = mock.patch.object(review.logger, "warning")
        self.warned = patcher.start()
        self.addCleanup(patcher.stop)
        self.demo = make_company("kitecrest")
        Member.objects.filter(pk=self.demo.member.pk).update(email=DEMO)
        self.demo.member.refresh_from_db()

    def test_parse_keeps_only_valid_demo_domain_pairs(self) -> None:
        self.assertEqual(review.review_logins(), {DEMO: "482913"})
        logged = " ".join(str(c.args) for c in self.warned.call_args_list)
        self.assertIn("owner@acme.in", logged)  # a listed email on a real domain: ignored and logged
        self.assertIn("bad@kitecrestdigital.com", logged)  # a weak code: ignored and logged
        self.assertNotIn("482913", logged)  # never the code
        calls = self.warned.call_count
        review.review_logins()
        self.assertEqual(self.warned.call_count, calls)  # parsed (and logged) once per setting value
        with override_settings(ZINWE_REVIEW_LOGINS=""):
            self.assertEqual(review.review_logins(), {})
        with override_settings(ZINWE_REVIEW_LOGINS="a@kitecrestdigital.com:123456,b@kitecrestdigital.com:555555,"
                                                   "c@kitecrestdigital.com:12345,garbage"):
            self.assertEqual(review.review_logins(), {})
        with override_settings(ZINWE_REVIEW_LOGINS="a@kitecrestdigital.com:482913,b@kitecrestdigital.com:482914,"
                                                   "c@kitecrestdigital.com:482915"):
            self.assertEqual(len(review.review_logins()), 2)  # at most 2

    def test_step_one_sends_nothing_for_the_reviewer(self) -> None:
        response = self.ask(DEMO)
        self.assertEqual(response.json()["detail"], services.CODE_SENT_DETAIL)
        self.assertEqual(mail.outbox, [])
        self.assertFalse(OneTimeCode.objects.filter(email=DEMO).exists())

    def test_the_listed_code_signs_the_reviewer_in(self) -> None:
        response = self.verify(DEMO, "482913")
        self.assertEqual(response.status_code, 200, response.content)
        session = MemberSession.objects.get(token_hash=hash_member_token(response.json()["token"]))
        self.assertEqual(session.signed_in_via, "review")
        tries = Event.objects.filter(name="member.review_login")
        self.assertEqual(tries.count(), 1)
        self.assertEqual(tries[0].properties, {"email": DEMO, "ok": True, "app": "zinwe", "app_version": "1.7.0"})
        self.assertNotIn("482913", str(tries[0].properties))

    def test_another_email_with_the_listed_code_is_invalid(self) -> None:
        otp.issue_code(self.c.member.email, OneTimeCode.Purpose.MEMBER_LOGIN)
        self.assertEqual(self.verify(self.c.member.email, "482913").json()["code"], "invalid_code")

    def test_a_listed_email_on_another_domain_is_ignored(self) -> None:
        # owner@acme.in is listed but not on a demo domain: it signs in like anyone, with an emailed code only.
        Member.objects.create(owner=self.c.owner, name="Ananya", email="owner@acme.in")
        self.assertEqual(self.verify("owner@acme.in", "482913").json()["code"], "invalid_code")

    def test_unset_means_the_code_never_works(self) -> None:
        with override_settings(ZINWE_REVIEW_LOGINS=""):
            self.assertEqual(self.verify(DEMO, "482913").json()["code"], "invalid_code")

    def test_five_wrong_codes_lock_the_email_for_an_hour(self) -> None:
        with _rates(review_login="100/hour", member_login="100/hour"):
            for _ in range(review.LOCK_AFTER):
                self.assertEqual(self.verify(DEMO, "000000").json()["code"], "invalid_code")
            self.assertEqual(self.verify(DEMO, "482913").json()["code"], "invalid_code")  # locked
            Event.objects.filter(name="member.review_login").update(created_at=timezone.now() - timedelta(hours=2))
            self.assertEqual(self.verify(DEMO, "482913").status_code, 200)
        oks = [e.properties["ok"] for e in Event.objects.filter(name="member.review_login").order_by("pk")]
        self.assertEqual(oks, [False] * review.LOCK_AFTER + [False, True])  # every try tracked

    def test_reviewer_tries_are_throttled_per_email(self) -> None:
        with _rates(review_login="2/hour", member_login="100/hour"):
            self.verify(DEMO, "000000")
            self.verify(DEMO, "000000")
            self.assertEqual(self.verify(DEMO, "482913").status_code, 429)


class ConsentTests(_SignInCase):
    """Core §4.5 (F-11): a new session must accept the member notice before using member routes."""

    def signed_in(self) -> tuple[str, MemberSession]:
        code = self.code_for(self.c.member.email)
        token = self.verify(self.c.member.email, code).json()["token"]
        self.client.credentials(HTTP_AUTHORIZATION=f"Member {token}")
        return token, MemberSession.objects.get(token_hash=hash_member_token(token))

    def test_gate_then_accept(self) -> None:
        from .consent import current_version

        _, session = self.signed_in()
        response = self.client.get("/api/member/sessions/")
        self.assertEqual(response.status_code, 200)  # signing-out routes stay open
        me = self.client.get(ME)
        self.assertEqual(me.status_code, 200)
        self.assertTrue(me.json()["consent"]["needs_acceptance"])
        wrong = self.client.post("/api/member/consent/", {"version": "1999-01-01"}, format="json")
        self.assertEqual(wrong.status_code, 400)
        self.assertIn("version", wrong.json())
        ok = self.client.post("/api/member/consent/", {"version": current_version()}, format="json")
        self.assertEqual(ok.status_code, 200)
        self.assertFalse(ok.json()["consent"]["needs_acceptance"])
        self.assertEqual(ok.json()["consent"]["version"], current_version())
        session.refresh_from_db()
        self.assertEqual(session.consent_version, current_version())
        self.assertIsNotNone(session.consent_at)
        self.assertTrue(Event.objects.filter(name="member.consent", properties__version=current_version()).exists())

    def test_a_version_bump_gates_existing_sessions_again(self) -> None:
        from .consent import ConsentGate, consent_json, current_version, needs_acceptance

        _, session = self.signed_in()
        self.client.post("/api/member/consent/", {"version": current_version()}, format="json")
        session.refresh_from_db()
        self.assertFalse(needs_acceptance(session))
        with override_settings(ZINWE_MEMBER_CONSENT_VERSION="2027-01-01"):
            self.assertTrue(needs_acceptance(session))
            self.assertEqual(consent_json(session)["current_version"], "2027-01-01")
            # A gated route (no exemption) answers 403 consent_required.
            from types import SimpleNamespace

            from .consent import ConsentRequired

            request = SimpleNamespace(auth=session, method="GET")
            with self.assertRaises(ConsentRequired) as ctx:
                ConsentGate().has_permission(request, SimpleNamespace())
            self.assertEqual(ctx.exception.detail["code"], "consent_required")
            self.assertTrue(ConsentGate().has_permission(request, SimpleNamespace(consent_exempt=True)))
            self.assertTrue(ConsentGate().has_permission(request, SimpleNamespace(consent_exempt={"GET"})))
            # Owners and PCs are never gated by it.
            self.assertTrue(ConsentGate().has_permission(SimpleNamespace(auth=None, method="GET"), SimpleNamespace()))


# --- wave 2 K2 review fixes -------------------------------------------------------------------------------------------


@override_settings(ZINWE_MEMBER_CODE_INLINE=False)
class CodeSentOffTheRequestTests(_SignInCase):
    """Finding 7: step 1 never emails inside the request, so a member's answer is not slower than anyone else's."""

    def test_every_email_starts_the_same_background_send_and_nothing_is_sent_in_the_request(self) -> None:
        with mock.patch.object(services.threading, "Thread") as thread, \
                mock.patch("z_notification.services.notify") as notify:
            for email in (self.c.member.email, "nobody@nowhere.in"):
                self.assertEqual(self.ask(email).status_code, 200)
        notify.assert_not_called()
        self.assertEqual(mail.outbox, [])
        # The same work for a member and a stranger: one thread each, which decides who gets the code.
        self.assertEqual(thread.call_count, 2)
        for call, email in zip(thread.call_args_list, (self.c.member.email, "nobody@nowhere.in")):
            self.assertIs(call.kwargs["target"], services._send_in_background)
            self.assertEqual(call.kwargs["args"][0], email)
            self.assertRegex(call.kwargs["args"][1], r"^\d{6}$")
        self.assertEqual(thread.return_value.start.call_count, 2)
        for _ in range(2):  # the mocked threads never ran: give their slots back
            services._send_slots.release()

    def test_the_background_send_emails_only_an_eligible_member(self) -> None:
        self.assertTrue(services.send_code_if_eligible(self.c.member.email, "482913"))
        self.assertFalse(services.send_code_if_eligible("nobody@nowhere.in", "482913"))
        self.assertEqual([m.to for m in mail.outbox], [[self.c.member.email]])
        self.assertIn("482913", mail.outbox[0].body)

    def test_a_failing_send_is_logged_never_raised(self) -> None:
        with mock.patch.object(services, "send_code_email", side_effect=RuntimeError("smtp down")), \
                self.assertLogs("zinwe.member_signin", "ERROR"):
            self.assertFalse(services.send_code_if_eligible(self.c.member.email, "482913"))

    def test_when_every_slot_is_busy_the_code_is_still_sent(self) -> None:
        taken = 0
        while services._send_slots.acquire(blocking=False):
            taken += 1
        try:
            with mock.patch.object(services.threading, "Thread") as thread, \
                    self.assertLogs("zinwe.member_signin", "WARNING"):
                self.ask(self.c.member.email)
            thread.assert_not_called()
            self.assertEqual([m.to for m in mail.outbox], [[self.c.member.email]])
        finally:
            for _ in range(taken):
                services._send_slots.release()


class RecordedIpTests(_SignInCase):
    """Finding 8: the IPs z_apps records are the hop nginx appended (NUM_PROXIES), never the client-written first hop."""

    def test_code_and_session_record_the_proxy_hop(self) -> None:
        spoofed = {"HTTP_X_FORWARDED_FOR": "6.6.6.6, 10.0.0.7"}
        with _proxies(1), override_settings(ZINWE_TRUST_X_FORWARDED_FOR=True):
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(CODE, {"email": self.c.member.email}, format="json", **spoofed)
            row = OneTimeCode.objects.filter(purpose=OneTimeCode.Purpose.MEMBER_LOGIN).latest("pk")
            self.assertEqual(row.ip, "10.0.0.7")
            code = sent_codes(self.c.member.email)[-1]
            response = self.client.post(VERIFY, {"email": self.c.member.email, "code": code, "client": CLIENT},
                                        format="json", **spoofed)
            self.assertEqual(response.status_code, 200, response.content)
            session = MemberSession.objects.get(token_hash=hash_member_token(response.json()["token"]))
            self.assertEqual(session.last_ip, "10.0.0.7")

    def test_a_non_ip_ident_records_nothing(self) -> None:
        from rest_framework.test import APIRequestFactory

        from .authentication import client_ip

        request = APIRequestFactory().get("/", REMOTE_ADDR="not-an-ip")
        self.assertIsNone(client_ip(request))
        with _proxies(1):
            request = APIRequestFactory().get("/", REMOTE_ADDR="10.0.0.1", HTTP_X_FORWARDED_FOR="1.1.1.1, 10.0.0.9")
            self.assertEqual(client_ip(request), "10.0.0.9")


class EligibilityUnderTheLockTests(_SignInCase):
    """Finding 1: `create_session` checks eligibility again under the member row lock that the off switches take."""

    def test_access_turned_off_after_the_check_refuses_the_session(self) -> None:
        member = Member.objects.get(pk=self.c.member.pk)
        self.assertIsNone(services.refusal(member))  # eligible when verify looked
        MemberAppAccess.objects.create(member=member, enabled=False)  # the owner's switch lands meanwhile
        before = MemberSession.objects.count()
        with self.assertRaises(services.SignInError) as caught:
            services.create_session(member, services.ClientInfo())
        self.assertEqual((caught.exception.code, caught.exception.status), ("app_access_off", 403))
        self.assertEqual(MemberSession.objects.count(), before)

    def test_member_removed_or_company_blocked_meanwhile_is_refused(self) -> None:
        member = Member.objects.get(pk=self.c.member.pk)
        Member.objects.filter(pk=member.pk).update(is_active=False)
        with self.assertRaises(services.SignInError) as caught:
            services.create_session(member, services.ClientInfo())
        self.assertEqual(caught.exception.code, "member_inactive")

    def test_sign_in_and_every_off_switch_take_the_same_lock(self) -> None:
        from z_devices.services import deactivate_member

        from . import revoke

        with mock.patch.object(revoke, "lock_member", wraps=revoke.lock_member) as lock:
            services.create_session(self.c.member, services.ClientInfo())
            services.set_app_access(self.c.member, False, by=self.c.owner)
            deactivate_member(Member.objects.get(pk=self.c.member.pk))
        self.assertEqual([c.args[0] for c in lock.call_args_list], [self.c.member.pk] * 3)

    def test_the_cap_counts_only_live_sessions(self) -> None:
        # Finding 4: idle-expired sessions (hidden from every list) never push a live one out.
        old = timezone.now() - timedelta(days=61)
        for i in range(5):
            MemberSession.objects.create(member=self.c.member, owner=self.c.owner, token_hash=f"idle{i}",
                                         created_at=old, last_used_at=old)
        for i in range(services.MAX_SESSIONS - 1):
            services.create_session(self.c.member, services.ClientInfo(install_id=f"i{i}"))
        self.assertEqual(services.live_sessions(self.c.member).count(), services.MAX_SESSIONS)
        self.assertFalse(MemberSession.objects.filter(revoke_reason="too_many").exists())


@override_settings(ZINWE_REVIEW_LOGINS=f"{DEMO}:482913")
class ReviewSessionEndsWithTheReviewTests(_SignInCase):
    """Finding 9: a reviewer's session stops working once its email is taken off `ZINWE_REVIEW_LOGINS`."""

    def setUp(self) -> None:
        super().setUp()
        self.demo = make_company("kitecrestdigital")
        Member.objects.filter(pk=self.demo.member.pk).update(email=DEMO)

    def test_removing_the_setting_ends_the_review_session(self) -> None:
        token = self.verify(DEMO, "482913").json()["token"]
        session = MemberSession.objects.get(token_hash=hash_member_token(token))
        self.assertEqual(session.signed_in_via, "review")
        MemberSession.objects.filter(pk=session.pk).update(consent_version=current_version_())
        self.client.credentials(HTTP_AUTHORIZATION=f"Member {token}")
        self.assertEqual(self.client.get(ME).status_code, 200)
        with override_settings(ZINWE_REVIEW_LOGINS=""):
            review._parse.cache_clear()
            response = self.client.get(ME)
            self.assertEqual((response.status_code, response.json()["code"]), (401, "session_revoked"))

    def test_a_code_session_of_the_same_email_is_not_affected(self) -> None:
        from ._testing import make_session

        _, token = make_session(Member.objects.get(pk=self.demo.member.pk))  # signed_in_via = code
        self.client.credentials(HTTP_AUTHORIZATION=f"Member {token}")
        with override_settings(ZINWE_REVIEW_LOGINS=""):
            self.assertEqual(self.client.get(ME).status_code, 200)


def current_version_() -> str:
    from .consent import current_version

    return current_version()


class ReviewLockCountTests(_SignInCase):
    """Finding 14: the lock counts every wrong try in the hour, however many good ones are logged around them."""

    def test_wrong_tries_behind_many_good_ones_still_lock(self) -> None:
        for _ in range(60):
            review.track_try(DEMO, True, "zinwe", "1.7.0")
        self.assertFalse(review.is_locked(DEMO))
        for _ in range(review.LOCK_AFTER):
            review.track_try(DEMO, False, "zinwe", "1.7.0")
        self.assertTrue(review.is_locked(DEMO))
        self.assertFalse(review.is_locked("other@kitecrestdigital.com"))
