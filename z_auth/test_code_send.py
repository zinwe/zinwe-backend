"""
Owner email codes leave the request (DECISIONS L49–L53, the owner side of K2's finding 7): sign-up, sign-in and
password-reset codes are queued for a fixed set of background threads, the same job for every request, so an existing
account's answer is no slower than an unknown email's, even when every worker is busy (K3 review finding 21). The test run sends in the request (`ZINWE_OWNER_CODE_INLINE`); these tests switch
that off to check the thread path.
"""
from __future__ import annotations

import threading
import time
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from . import services
from .models import OneTimeCode, User
from .send_queue import SendQueue

LOGIN_CODE = "/api/auth/login/otp/request/"


class _Case(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.client = APIClient()
        self.owner = User.objects.create_user("asha@acme.in", "pw-12345678", full_name="Asha Rao")

    def ask(self, email: str) -> int:
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(LOGIN_CODE, {"email": email}, format="json").status_code


@override_settings(ZINWE_OWNER_CODE_INLINE=False)
class CodeSentOffTheRequestTests(_Case):
    def test_every_email_queues_the_same_send_and_nothing_is_sent_in_the_request(self) -> None:
        with mock.patch.object(services.code_sends, "submit", return_value=True) as submit, \
                mock.patch.object(services, "notify") as notify:
            for email in ("asha@acme.in", "nobody@nowhere.in"):
                self.assertEqual(self.ask(email), 200)
        notify.assert_not_called()
        self.assertEqual(mail.outbox, [])
        # One job each, account or not; both codes were counted (cooldowns can't tell either).
        self.assertEqual([c.args[0] for c in submit.call_args_list], [services.send_code_if_recipient] * 2)
        self.assertEqual([(c.args[1], c.args[2], c.args[4]) for c in submit.call_args_list],
                         [("asha@acme.in", OneTimeCode.Purpose.LOGIN, "Asha"),
                          ("nobody@nowhere.in", OneTimeCode.Purpose.LOGIN, None)])
        self.assertEqual(OneTimeCode.objects.filter(purpose=OneTimeCode.Purpose.LOGIN).count(), 2)

    def test_the_background_send_emails_only_a_recipient(self) -> None:
        self.assertTrue(services.send_code_if_recipient("asha@acme.in", OneTimeCode.Purpose.LOGIN, "482913", "Asha"))
        self.assertFalse(services.send_code_if_recipient("nobody@nowhere.in", OneTimeCode.Purpose.LOGIN, "482913",
                                                         None))
        self.assertEqual([m.to for m in mail.outbox], [["asha@acme.in"]])
        self.assertIn("482913", mail.outbox[0].body)

    def test_a_failing_send_is_logged_never_raised(self) -> None:
        with mock.patch.object(services, "send_code_email", side_effect=RuntimeError("smtp down")), \
                self.assertLogs("zinwe.auth", "ERROR"):
            self.assertFalse(services.send_code_if_recipient("asha@acme.in", OneTimeCode.Purpose.LOGIN, "1", "Asha"))

    def test_a_full_queue_never_sends_in_the_request(self) -> None:
        # K3 review finding 21: with every worker busy the old code sent a real account's code in the request (SMTP
        # time) while an unknown email answered at once. Now a full queue drops the job for both, logged.
        with mock.patch.object(services.code_sends, "submit", return_value=False) as submit, \
                mock.patch.object(services, "send_code_email") as send:
            for email in ("asha@acme.in", "nobody@nowhere.in"):
                self.assertEqual(self.ask(email), 200)
        send.assert_not_called()
        self.assertEqual(submit.call_count, 2)
        self.assertEqual(mail.outbox, [])

    def test_signup_and_reset_take_the_same_path(self) -> None:
        with mock.patch.object(services.code_sends, "submit", return_value=True) as submit:
            with self.captureOnCommitCallbacks(execute=True):
                services.request_password_reset("asha@acme.in", None)
            with self.captureOnCommitCallbacks(execute=True):
                services.signup("Ravi Kumar", "ravi@acme.in", "pw-12345678-x", None)
        self.assertEqual([c.args[2] for c in submit.call_args_list],
                         [OneTimeCode.Purpose.PASSWORD_RESET, OneTimeCode.Purpose.SIGNUP])
        self.assertEqual(mail.outbox, [])


class SendQueueTests(SimpleTestCase):
    """The bounded queue behind both code flows (`z_auth.send_queue`)."""

    def test_saturated_workers_never_run_a_job_in_the_caller(self) -> None:
        q = SendQueue("t-busy", workers=2, maxsize=10)
        release = threading.Event()
        ran: list[int] = []
        with mock.patch("z_auth.send_queue.connection"), mock.patch("z_auth.send_queue.close_old_connections"):
            for _ in range(2):
                self.assertTrue(q.submit(release.wait, 5))
            started = time.monotonic()
            self.assertTrue(q.submit(lambda: ran.append(threading.get_ident())))
            self.assertLess(time.monotonic() - started, 0.5)  # queued, not waited for
            self.assertEqual(ran, [])
            release.set()
            q.join()
        self.assertEqual(len(ran), 1)
        self.assertNotEqual(ran[0], threading.get_ident())

    def test_a_full_queue_drops_and_logs(self) -> None:
        q = SendQueue("t-full", workers=1, maxsize=1)
        release = threading.Event()
        ran: list[str] = []
        with mock.patch("z_auth.send_queue.connection"), mock.patch("z_auth.send_queue.close_old_connections"):
            self.assertTrue(q.submit(release.wait, 5))
            deadline = time.monotonic() + 2
            while q.waiting() and time.monotonic() < deadline:  # the worker took the blocking job
                time.sleep(0.01)
            self.assertTrue(q.submit(ran.append, "queued"))
            with self.assertLogs("zinwe.auth", "ERROR"):
                self.assertFalse(q.submit(ran.append, "dropped"))
            release.set()
            q.join()
        self.assertEqual(ran, ["queued"])

    def test_a_failing_job_is_logged_and_the_worker_keeps_going(self) -> None:
        q = SendQueue("t-fail", workers=1, maxsize=5)
        ran: list[str] = []

        def boom() -> None:
            raise RuntimeError("smtp down")

        with mock.patch("z_auth.send_queue.connection") as conn, \
                mock.patch("z_auth.send_queue.close_old_connections") as old, self.assertLogs("zinwe.auth", "ERROR"):
            q.submit(boom)
            q.submit(ran.append, "after")
            q.join()
        self.assertEqual(ran, ["after"])
        self.assertEqual((old.call_count, conn.close.call_count), (2, 2))


class InlineInTheTestRunTests(_Case):
    def test_the_test_run_sends_in_the_request(self) -> None:
        from django.conf import settings

        self.assertTrue(settings.ZINWE_OWNER_CODE_INLINE)
        self.ask("asha@acme.in")
        self.assertEqual([m.to for m in mail.outbox], [["asha@acme.in"]])
        self.ask("nobody@nowhere.in")
        self.assertEqual(len(mail.outbox), 1)
