"""
Owner email codes leave the request (DECISIONS L49–L53, the owner side of K2's finding 7): sign-up, sign-in and
password-reset codes are emailed from a background thread started for every request, so an existing account's answer
is no slower than an unknown email's. The test run sends in the request (`ZINWE_OWNER_CODE_INLINE`); these tests switch
that off to check the thread path.
"""
from __future__ import annotations

from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from . import services
from .models import OneTimeCode, User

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
    def test_every_email_starts_the_same_background_send_and_nothing_is_sent_in_the_request(self) -> None:
        with mock.patch.object(services.threading, "Thread") as thread, \
                mock.patch.object(services, "notify") as notify:
            for email in ("asha@acme.in", "nobody@nowhere.in"):
                self.assertEqual(self.ask(email), 200)
        notify.assert_not_called()
        self.assertEqual(mail.outbox, [])
        # One thread each, account or not; both codes were counted (cooldowns can't tell either).
        self.assertEqual(thread.call_count, 2)
        self.assertEqual(thread.return_value.start.call_count, 2)
        targets = {call.kwargs["target"] for call in thread.call_args_list}
        self.assertEqual(targets, {services._send_code_in_background})
        args = [call.kwargs["args"] for call in thread.call_args_list]
        self.assertEqual([(a[0], a[1], a[3]) for a in args],
                         [("asha@acme.in", OneTimeCode.Purpose.LOGIN, "Asha"),
                          ("nobody@nowhere.in", OneTimeCode.Purpose.LOGIN, None)])
        self.assertEqual(OneTimeCode.objects.filter(purpose=OneTimeCode.Purpose.LOGIN).count(), 2)
        for _ in range(2):  # the mocked threads never ran: give their slots back
            services._code_send_slots.release()

    def test_the_background_send_emails_only_a_recipient(self) -> None:
        self.assertTrue(services.send_code_if_recipient("asha@acme.in", OneTimeCode.Purpose.LOGIN, "482913", "Asha"))
        self.assertFalse(services.send_code_if_recipient("nobody@nowhere.in", OneTimeCode.Purpose.LOGIN, "482913",
                                                         None))
        self.assertEqual([m.to for m in mail.outbox], [["asha@acme.in"]])
        self.assertIn("482913", mail.outbox[0].body)

    def test_the_thread_body_sends_and_gives_its_slot_back(self) -> None:
        services._code_send_slots.acquire()
        # The thread's own DB connection is closed at the end (never the test's: both calls are mocked here).
        with mock.patch.object(services, "close_old_connections") as old, \
                mock.patch.object(services.connection, "close") as close:
            services._send_code_in_background("asha@acme.in", OneTimeCode.Purpose.PASSWORD_RESET, "111222", "Asha")
        old.assert_called_once()
        close.assert_called_once()
        self.assertEqual([m.to for m in mail.outbox], [["asha@acme.in"]])
        # The slot came back: all of them can be taken again.
        taken = 0
        while services._code_send_slots.acquire(blocking=False):
            taken += 1
        for _ in range(taken):
            services._code_send_slots.release()
        self.assertEqual(taken, services.MAX_CODE_SEND_THREADS)

    def test_a_failing_send_is_logged_never_raised(self) -> None:
        with mock.patch.object(services, "send_code_email", side_effect=RuntimeError("smtp down")), \
                self.assertLogs("zinwe.auth", "ERROR"):
            self.assertFalse(services.send_code_if_recipient("asha@acme.in", OneTimeCode.Purpose.LOGIN, "1", "Asha"))

    def test_when_every_slot_is_busy_the_code_is_still_sent(self) -> None:
        taken = 0
        while services._code_send_slots.acquire(blocking=False):
            taken += 1
        try:
            with mock.patch.object(services.threading, "Thread") as thread, self.assertLogs("zinwe.auth", "WARNING"):
                self.ask("asha@acme.in")
            thread.assert_not_called()
            self.assertEqual([m.to for m in mail.outbox], [["asha@acme.in"]])
        finally:
            for _ in range(taken):
                services._code_send_slots.release()

    def test_signup_and_reset_take_the_same_path(self) -> None:
        with mock.patch.object(services.threading, "Thread") as thread:
            with self.captureOnCommitCallbacks(execute=True):
                services.request_password_reset("asha@acme.in", None)
            with self.captureOnCommitCallbacks(execute=True):
                services.signup("Ravi Kumar", "ravi@acme.in", "pw-12345678-x", None)
        self.assertEqual([c.kwargs["args"][1] for c in thread.call_args_list],
                         [OneTimeCode.Purpose.PASSWORD_RESET, OneTimeCode.Purpose.SIGNUP])
        self.assertEqual(mail.outbox, [])
        for _ in range(2):
            services._code_send_slots.release()


class InlineInTheTestRunTests(_Case):
    def test_the_test_run_sends_in_the_request(self) -> None:
        from django.conf import settings

        self.assertTrue(settings.ZINWE_OWNER_CODE_INLINE)
        self.ask("asha@acme.in")
        self.assertEqual([m.to for m in mail.outbox], [["asha@acme.in"]])
        self.ask("nobody@nowhere.in")
        self.assertEqual(len(mail.outbox), 1)
