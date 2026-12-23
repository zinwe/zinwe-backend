"""
v2.0 PLAN-04 (specs/v20.md V13): `POST /api/devices/members/app-invite/`, the owner emails the Zinwe app link.

Each skip reason, 409 while the `zinwe/android` store link is empty, one email per member per day, another owner's
member ids -> 404 (nothing sent), the email is plain text (no HTML, no inline image), the body checks, the throttle,
and who may call it. The fake mail backend only: no real email is ever sent.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_auth.models import User
from z_devices.models import Member
from z_notification import retry
from z_notification.channels.email import EmailChannel
from z_notification.models import Notification

from . import invite, versions
from ._testing import make_company, make_session
from .models import AppVersionRule, MemberAppAccess, MemberSession

URL = "/api/devices/members/app-invite/"
PLAY = "https://play.google.com/store/apps/details?id=io.zinwe.member"


@override_settings(ZINWE_APP_INVITE_INLINE=True)  # the queued job runs at commit; QueueTests check the real queue
class _Case(TestCase):
    def setUp(self) -> None:
        cache.clear()
        versions.clear_cache()
        self.c = make_company("acme")
        self.other = make_company("other")
        self.owner = self.c.owner
        self.karan = self.c.member  # has a live phone session (make_company)
        self.priya = Member.objects.create(owner=self.owner, name="Priya Nair", email="priya@acme.in")
        self.raj = Member.objects.create(owner=self.owner, name="Raj Mehta", email="raj@acme.in")
        AppVersionRule.objects.update_or_create(app="zinwe", platform="android", defaults={"store_url": PLAY})
        self.api = APIClient()
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        mail.outbox.clear()

    def post(self, body: Any, api: APIClient | None = None) -> Any:
        with self.captureOnCommitCallbacks(execute=True):
            return (api or self.api).post(URL, body, format="json")

    def ok(self, response: Any) -> dict[str, Any]:
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()


class SendTests(_Case):
    def test_the_email(self) -> None:
        self.assertEqual(self.ok(self.post({"member_ids": [self.priya.pk]})), {"sent": 1, "skipped": []})
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.to, ["priya@acme.in"])
        self.assertEqual(email.subject, "Get Zinwe on your phone")
        self.assertIn(PLAY, email.body)
        self.assertIn("Sign in with priya@acme.in", email.body)
        self.assertIn("Ananya", email.body)
        self.assertIn("Hi Priya", email.body)
        # Plain text only: no HTML part, no inline image, no attachment (an inline image made Gmail drop mail).
        self.assertEqual(getattr(email, "alternatives", []), [])
        self.assertEqual(email.attachments, [])
        self.assertNotIn("<", email.body)
        row = Notification.objects.get(template=invite.TEMPLATE)
        self.assertEqual((row.ref_type, row.ref_id), ("z_devices.member", str(self.priya.pk)))

    def test_each_skip_reason(self) -> None:
        nomail = Member.objects.create(owner=self.owner, name="Asha", email="")
        MemberAppAccess.objects.create(member=self.raj, enabled=False)
        body = self.ok(self.post({"member_ids": [nomail.pk, self.raj.pk, self.karan.pk, self.priya.pk]}))
        self.assertEqual(body, {"sent": 1, "skipped": [
            {"member_id": nomail.pk, "reason": "no_email"},
            {"member_id": self.raj.pk, "reason": "app_access_off"},
            {"member_id": self.karan.pk, "reason": "already_on_app"},
        ]})
        body = self.ok(self.post({"member_ids": [self.priya.pk]}))
        self.assertEqual(body, {"sent": 0, "skipped": [{"member_id": self.priya.pk, "reason": "sent_today"}]})
        self.assertEqual([m.to for m in mail.outbox], [["priya@acme.in"]])

    def test_already_on_app_means_a_live_phone_session(self) -> None:
        # Signed out, idle for 60 days, or on member web only: the link still goes out.
        s, _ = make_session(self.priya)
        MemberSession.objects.filter(pk=s.pk).update(revoked_at=timezone.now(), revoke_reason="signed_out")
        old = timezone.now() - timedelta(days=61)
        make_session(self.raj, created_at=old, last_used_at=old)
        asha = Member.objects.create(owner=self.owner, name="Asha Rao", email="asha@acme.in")
        make_session(asha, app="zinwe", platform="web")
        body = self.ok(self.post({"member_ids": [self.priya.pk, self.raj.pk, asha.pk]}))
        self.assertEqual(body, {"sent": 3, "skipped": []})
        ios = Member.objects.create(owner=self.owner, name="Dev Iyer", email="dev@acme.in")
        make_session(ios, platform="ios")
        self.assertEqual(self.ok(self.post({"member_ids": [ios.pk]}))["skipped"],
                         [{"member_id": ios.pk, "reason": "already_on_app"}])

    def test_one_email_per_member_per_day(self) -> None:
        self.ok(self.post({"member_ids": [self.priya.pk]}))
        self.ok(self.post({"all": True}))
        self.assertEqual(len([m for m in mail.outbox if m.to == ["priya@acme.in"]]), 1)
        # Yesterday's invite doesn't count; a failed one today doesn't either.
        start = invite._day_start(self.owner, timezone.now())
        Notification.objects.filter(template=invite.TEMPLATE).update(created_at=start - timedelta(minutes=1))
        Notification.objects.create(channel="email", recipient="priya@acme.in", template=invite.TEMPLATE,
                                    status=Notification.Status.FAILED, ref_type="z_devices.member",
                                    ref_id=str(self.priya.pk))
        self.assertEqual(self.ok(self.post({"member_ids": [self.priya.pk]}))["sent"], 1)

    def test_all_sends_to_every_active_member_that_can_get_it(self) -> None:
        Member.objects.create(owner=self.owner, name="Gone", email="gone@acme.in", is_active=False)
        body = self.ok(self.post({"all": True}))
        self.assertEqual(body, {"sent": 2, "skipped": [{"member_id": self.karan.pk, "reason": "already_on_app"}]})
        self.assertCountEqual([m.to[0] for m in mail.outbox], ["priya@acme.in", "raj@acme.in"])

    def test_409_while_the_app_is_not_on_google_play(self) -> None:
        AppVersionRule.objects.filter(app="zinwe", platform="android").update(store_url="")
        r = self.post({"member_ids": [self.priya.pk]})
        self.assertEqual((r.status_code, r.json()), (409, {"code": "apps_not_public",
                                                           "detail": "The Zinwe app isn't on Google Play yet."}))
        AppVersionRule.objects.filter(app="zinwe", platform="android").delete()
        self.assertEqual(self.post({"all": True}).status_code, 409)
        self.assertEqual(len(mail.outbox), 0)

    def test_another_owners_or_an_inactive_member_is_404_and_nothing_is_sent(self) -> None:
        r = self.post({"member_ids": [self.priya.pk, self.other.member.pk]})
        self.assertEqual(r.status_code, 404)
        gone = Member.objects.create(owner=self.owner, name="Gone", email="gone@acme.in", is_active=False)
        self.assertEqual(self.post({"member_ids": [gone.pk]}).status_code, 404)
        self.assertEqual(self.post({"member_ids": [999999]}).status_code, 404)
        self.assertEqual(len(mail.outbox), 0)

    def test_bad_bodies(self) -> None:
        for body, field in (({}, "member_ids"), ({"member_ids": []}, "member_ids"),
                            ({"member_ids": ["7"]}, "member_ids"), ({"member_ids": [True]}, "member_ids"),
                            ({"member_ids": [0]}, "member_ids"), ({"member_ids": 7}, "member_ids"),
                            ({"all": "yes"}, "all"), ({"all": True, "member_ids": [self.priya.pk]}, "all"),
                            ({"all": False}, "member_ids"),
                            ({"member_ids": list(range(1, invite.MAX_IDS + 2))}, "member_ids")):
            r = self.post(body)
            self.assertEqual((r.status_code, list(r.json())), (400, [field]), body)
        self.assertEqual(len(mail.outbox), 0)

    def test_a_repeated_id_gets_one_email(self) -> None:
        self.assertEqual(self.ok(self.post({"member_ids": [self.priya.pk, self.priya.pk]}))["sent"], 1)
        self.assertEqual(len(mail.outbox), 1)


class FailedSendTests(_Case):
    """Wave 17 findings 5/10: a failed invite that `run_jobs` will still retry counts as sent today."""

    def test_a_failure_due_for_a_retry_blocks_a_second_invite_today(self) -> None:
        with mock.patch.object(EmailChannel, "send", side_effect=ConnectionRefusedError("down")), \
                self.assertLogs("zinwe.notification", "ERROR"):
            self.assertEqual(self.ok(self.post({"member_ids": [self.priya.pk]}))["sent"], 1)
        row = Notification.objects.get(template=invite.TEMPLATE)
        self.assertEqual(row.status, Notification.Status.FAILED)
        self.assertIsNotNone(row.next_retry_at)  # the default retry policy covers the invite
        # The owner taps again: skipped, so the member doesn't get the re-tap AND the retry.
        self.assertEqual(self.ok(self.post({"member_ids": [self.priya.pk]})),
                         {"sent": 0, "skipped": [{"member_id": self.priya.pk, "reason": "sent_today"}]})
        retry.run(now=row.next_retry_at + timedelta(seconds=1))
        self.assertEqual([m.to for m in mail.outbox], [["priya@acme.in"]])  # one email in all
        self.assertEqual(Notification.objects.get(pk=row.pk).status, Notification.Status.SENT)

    def test_a_failure_given_up_opens_the_day_again(self) -> None:
        Notification.objects.create(channel="email", recipient="priya@acme.in", template=invite.TEMPLATE,
                                    status=Notification.Status.FAILED, ref_type="z_devices.member",
                                    ref_id=str(self.priya.pk), next_retry_at=None, error="gave up")
        self.assertEqual(self.ok(self.post({"member_ids": [self.priya.pk]}))["sent"], 1)
        self.assertEqual(len(mail.outbox), 1)

    def test_a_claim_still_queued_counts_as_sent(self) -> None:
        Notification.objects.create(channel="email", recipient="priya@acme.in", template=invite.TEMPLATE,
                                    status=Notification.Status.QUEUED, ref_type="z_devices.member",
                                    ref_id=str(self.priya.pk))
        self.assertEqual(self.ok(self.post({"member_ids": [self.priya.pk]}))["skipped"],
                         [{"member_id": self.priya.pk, "reason": "sent_today"}])


@override_settings(ZINWE_APP_INVITE_INLINE=False)
class QueueTests(_Case):
    """Wave 17 findings 1/9: the request never emails; it writes the claims and queues one job after commit."""

    def test_the_request_only_queues(self) -> None:
        with mock.patch.object(invite.invite_sends, "submit", return_value=True) as submit, \
                mock.patch.object(EmailChannel, "send", side_effect=AssertionError("sent inside the request")):
            body = self.ok(self.post({"all": True}))
        self.assertEqual(body, {"sent": 2, "skipped": [{"member_id": self.karan.pk, "reason": "already_on_app"}]})
        self.assertEqual(mail.outbox, [])
        claims = Notification.objects.filter(template=invite.TEMPLATE)
        self.assertEqual(sorted(claims.values_list("recipient", "status")),
                         [("priya@acme.in", "queued"), ("raj@acme.in", "queued")])
        submit.assert_called_once()
        fn, owner_id, jobs, link = submit.call_args.args
        self.assertEqual((fn, owner_id, link), (invite.deliver, self.owner.pk, PLAY))
        self.assertCountEqual(jobs, [(c.pk, int(c.ref_id)) for c in claims])
        # A second tap before the queue ran: the claims already count (no lock-free gap).
        with mock.patch.object(invite.invite_sends, "submit", return_value=True) as again:
            self.assertEqual(self.ok(self.post({"member_ids": [self.priya.pk]}))["sent"], 0)
        again.assert_not_called()
        # The worker's job sends each claim on its own row.
        self.assertEqual(invite.deliver(owner_id, jobs, link), 2)
        self.assertCountEqual([m.to[0] for m in mail.outbox], ["priya@acme.in", "raj@acme.in"])
        self.assertEqual(sorted(claims.values_list("status", flat=True)), ["sent", "sent"])
        self.assertEqual(Notification.objects.filter(template=invite.TEMPLATE).count(), 2)  # no second log row
        self.assertIn("Sign in with priya@acme.in", next(m.body for m in mail.outbox if m.to == ["priya@acme.in"]))

    def test_a_slow_mail_server_never_holds_the_request(self) -> None:
        def slow(*args: Any, **kwargs: Any) -> None:
            raise AssertionError("SMTP inside the request")

        with mock.patch.object(invite.invite_sends, "submit", return_value=True), \
                mock.patch.object(EmailChannel, "send", side_effect=slow):
            members = [Member.objects.create(owner=self.owner, name=f"M {i}", email=f"m{i}@acme.in")
                       for i in range(60)]
            body = self.ok(self.post({"member_ids": [m.pk for m in members]}))
        self.assertEqual(body["sent"], 60)
        self.assertEqual(Notification.objects.filter(template=invite.TEMPLATE, status="queued").count(), 60)

    def test_a_full_queue_marks_the_claims_failed_so_the_owner_can_send_again(self) -> None:
        with mock.patch.object(invite.invite_sends, "submit", return_value=False):
            self.ok(self.post({"member_ids": [self.priya.pk]}))
        row = Notification.objects.get(template=invite.TEMPLATE)
        self.assertEqual((row.status, row.next_retry_at, row.error), ("failed", None, invite.DROPPED))
        with mock.patch.object(invite.invite_sends, "submit", return_value=True):
            self.assertEqual(self.ok(self.post({"member_ids": [self.priya.pk]}))["sent"], 1)

    def test_deliver_skips_claims_already_closed_and_members_removed_since(self) -> None:
        with mock.patch.object(invite.invite_sends, "submit", return_value=True) as submit:
            self.ok(self.post({"member_ids": [self.priya.pk, self.raj.pk]}))
        _, owner_id, jobs, link = submit.call_args.args
        by_member = {member_id: row_id for row_id, member_id in jobs}
        Notification.objects.filter(pk=by_member[self.priya.pk]).update(status="failed")  # marked stuck meanwhile
        Member.objects.filter(pk=self.raj.pk).update(is_active=False)
        self.assertEqual(invite.deliver(owner_id, jobs, link), 0)
        self.assertEqual(mail.outbox, [])
        raj = Notification.objects.get(pk=by_member[self.raj.pk])
        self.assertEqual((raj.status, raj.next_retry_at), ("failed", None))


class WhoMayCallTests(_Case):
    def test_the_owners_token_only(self) -> None:
        for header in (f"Member {self.c.member_token}", f"Device {self.c.device_token}", None):
            api = APIClient()
            if header:
                api.credentials(HTTP_AUTHORIZATION=header)
            self.assertEqual(self.post({"all": True}, api).status_code, 401, header)
        staff = User.objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True)
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=staff).key}")
        self.assertEqual(self.post({"all": True}, api).status_code, 403)
        cookie = APIClient(enforce_csrf_checks=True)
        cookie.force_login(self.owner)  # a session cookie alone is never enough
        self.assertIn(self.post({"all": True}, cookie).status_code, (401, 403))
        self.assertEqual(len(mail.outbox), 0)

    def test_throttle_app_invite_10_an_hour(self) -> None:
        codes = [self.post({"member_ids": [self.priya.pk]}).status_code for _ in range(11)]
        self.assertEqual(codes, [200] * 10 + [429])
        self.assertEqual(len(mail.outbox), 1)

    def test_an_old_business_app_gets_426(self) -> None:
        AppVersionRule.objects.create(app="zinwe_business", platform="android", min_version="9.0")
        versions.clear_cache()
        with self.captureOnCommitCallbacks(execute=True):
            r = self.api.post(URL, {"all": True}, format="json", HTTP_X_ZINWE_APP="zinwe_business/1.9.0 (android; 1)")
        self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"))
        self.assertEqual(len(mail.outbox), 0)
