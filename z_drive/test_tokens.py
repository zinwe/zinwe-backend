"""
Z2b (FILE-01, spec v18 §3.4, §3.13, §3.15; §10.1 "Token life"): refresh under a row lock, `invalid_grant` -> broken +
one email, Google down -> retry + 503, the revoke paths (account delete before the cascade, unfinished grants), the
idle health probe, the hourly job entry and the staff route.
"""
from __future__ import annotations

import threading
import time
from datetime import timedelta
from unittest import mock, skipUnless

from django.core import mail
from django.db import connection
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_auth._testing import CommitTestCase
from z_auth.models import User
from z_chat.models import ChatFile
from z_live.models import LiveEvent
from z_notification.models import Notification

from . import crypto, tokens
from ._testing import DriveCase, drive_on, fake_google
from .config import DriveRefused
from .google import GoogleError
from .models import DriveConnection, DriveGrant


def refused_code(test: DriveCase, owner_id: int, **kwargs: object) -> str:
    with test.assertRaises(DriveRefused) as caught:
        tokens.access_token(owner_id, **kwargs)  # type: ignore[arg-type]
    return caught.exception.code


class AccessTokenTests(DriveCase):
    def setUp(self) -> None:
        super().setUp()
        self.connect()
        self.g.calls.clear()
        self.pk = self.owner.pk

    def test_a_fresh_token_is_used_without_calling_google(self) -> None:
        self.assertEqual(tokens.access_token(self.pk), "ya29.access-1")
        self.assertEqual(self.g.calls, [])

    def test_under_five_minutes_left_refreshes_and_stores_it_encrypted(self) -> None:
        DriveConnection.objects.update(access_expires_at=timezone.now() + timedelta(minutes=4, seconds=59))
        self.assertEqual(tokens.access_token(self.pk), "ya29.access-2")
        self.assertEqual(self.g.names(), ["refresh"])
        conn = DriveConnection.objects.get()
        self.assertNotIn(b"ya29", bytes(conn.access_token_enc))
        self.assertGreater(conn.access_expires_at, timezone.now() + timedelta(minutes=55))
        self.assertIsNotNone(conn.last_ok_at)
        self.assertEqual(tokens.access_token(self.pk), "ya29.access-2")  # cached now
        self.assertEqual(self.g.names(), ["refresh"])

    def test_a_rotated_refresh_token_is_kept(self) -> None:
        self.g.refresh = lambda token: {"access_token": "ya29.new", "expires_in": 3599,  # type: ignore[method-assign]
                                        "refresh_token": "1//rotated"}
        self.assertEqual(tokens.access_token(self.pk, force_refresh=True), "ya29.new")
        conn = DriveConnection.objects.get()
        self.assertEqual(crypto.decrypt(conn.refresh_token_enc, crypto.conn_aad(self.pk, "refresh_token")),
                         "1//rotated")

    def test_invalid_grant_breaks_the_connection_and_mails_once(self) -> None:
        LiveEvent.objects.all().delete()
        self.g.refresh_errors = [GoogleError("invalid_grant", 400)]
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(refused_code(self, self.pk, force_refresh=True), "drive_broken")
        conn = DriveConnection.objects.get()
        self.assertEqual((conn.state, conn.last_error_code, conn.access_token_enc), ("broken", "invalid_grant", None))
        self.assertIsNotNone(conn.broken_mailed_at)
        sent = Notification.objects.filter(template="drive_broken")
        self.assertEqual(sent.count(), 1)
        self.assertEqual(sent.get().recipient, self.owner.email)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, "Google Drive got disconnected from Zinwe")
        self.assertIn("https://portal.test/app/storage", mail.outbox[0].body)
        self.assertNotIn("ya29", mail.outbox[0].body)
        self.assertEqual(LiveEvent.objects.get(type="drive.changed", recipient=f"o{self.pk}").data,
                         {"connected": False, "state": "broken", "files_send": "none", "rules_version": 1})
        # Broken stays broken (no Google call, no second mail) until the owner connects again.
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(refused_code(self, self.pk), "drive_broken")
        self.assertEqual(self.g.names(), ["refresh"])
        self.assertEqual(Notification.objects.filter(template="drive_broken").count(), 1)
        status = self.owner_api().get("/api/drive/").json()
        self.assertEqual((status["state"], status["last_error"]["code"]), ("broken", "invalid_grant"))

    def test_a_reconnect_rearms_the_one_email(self) -> None:
        self.g.refresh_errors = [GoogleError("invalid_grant", 400)]
        with self.captureOnCommitCallbacks(execute=True):
            refused_code(self, self.pk, force_refresh=True)
        self.connect()
        conn = DriveConnection.objects.get()
        self.assertEqual((conn.state, conn.broken_mailed_at, conn.last_error_code), ("connected", None, ""))
        self.g.refresh_errors = [GoogleError("invalid_grant", 400)]
        with self.captureOnCommitCallbacks(execute=True):
            refused_code(self, self.pk, force_refresh=True)
        self.assertEqual(Notification.objects.filter(template="drive_broken").count(), 2)

    def test_google_down_retries_once_then_503_and_stays_connected(self) -> None:
        self.g.refresh_errors = [GoogleError("unreachable", 503), GoogleError("unreachable", 503)]
        with mock.patch.object(tokens, "RETRY_BACKOFF_S", 0):
            self.assertEqual(refused_code(self, self.pk, force_refresh=True), "drive_unreachable")
        self.assertEqual(self.g.names(), ["refresh", "refresh"])
        conn = DriveConnection.objects.get()
        self.assertEqual((conn.state, conn.last_error_code), ("connected", "google_unreachable"))
        self.assertIsNotNone(conn.last_error_at)
        self.assertFalse(Notification.objects.filter(template="drive_broken").exists())

    def test_google_down_once_then_fine(self) -> None:
        self.g.refresh_errors = [GoogleError("unreachable", 503)]
        with mock.patch.object(tokens, "RETRY_BACKOFF_S", 0):
            self.assertEqual(tokens.access_token(self.pk, force_refresh=True), "ya29.access-2")
        self.assertEqual(DriveConnection.objects.get().last_error_code, "")

    def test_another_google_error_is_not_retried(self) -> None:
        self.g.refresh_errors = [GoogleError("google_error", 500)]
        self.assertEqual(refused_code(self, self.pk, force_refresh=True), "drive_unreachable")
        self.assertEqual(self.g.names(), ["refresh"])
        self.assertEqual(DriveConnection.objects.get().last_error_code, "google_error")

    def test_an_unreadable_refresh_token_breaks_the_connection(self) -> None:
        DriveConnection.objects.update(refresh_token_enc=b"v1\x02k9" + b"\x00" * 40)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(refused_code(self, self.pk, force_refresh=True), "drive_broken")
        self.assertEqual(DriveConnection.objects.get().last_error_code, "token_unreadable")
        self.assertEqual(self.g.calls, [])

    def test_not_connected_disconnected_and_off(self) -> None:
        self.assertEqual(refused_code(self, self.other.owner.pk), "drive_not_connected")
        self.owner_api().post("/api/drive/disconnect/")
        self.assertEqual(refused_code(self, self.pk), "drive_not_connected")
        with drive_on(ZINWE_DRIVE_CLIENT_SECRET=""):
            self.assertEqual(refused_code(self, self.pk), "drive_off")

    def test_no_token_in_any_log_line(self) -> None:
        self.g.refresh_errors = [GoogleError("invalid_grant", 400)]
        with self.assertLogs("zinwe.drive", "DEBUG") as logs:
            import logging

            logging.getLogger("zinwe.drive").debug("marker")
            with self.captureOnCommitCallbacks(execute=True):
                refused_code(self, self.pk, force_refresh=True)
        self.assertFalse(any("1//" in line or "ya29" in line for line in logs.output))


class RevokeOnDeleteTests(DriveCase):
    def test_delete_customer_revokes_before_the_cascade(self) -> None:
        from z_adminapi.services import delete_customer

        self.connect()
        parked = self.api(self.c.owner_token)
        self.g.refresh_token = "1//parked"
        self.pending(parked)  # a second, unfinished connect
        seen: list[bool] = []
        real = self.g.revoke

        def revoke(token: str) -> None:
            seen.append(DriveConnection.objects.filter(owner=self.owner).exists())  # the row is still there
            real(token)

        self.g.revoke = revoke  # type: ignore[method-assign]
        delete_customer(self.owner)
        self.assertEqual(sorted(self.g.revoked), ["1//parked", "1//refresh-abc"])
        self.assertEqual(seen, [True, True])
        self.assertFalse(DriveConnection.objects.exists())
        self.assertFalse(DriveGrant.objects.exists())

    def test_a_google_failure_never_stops_the_delete(self) -> None:
        from z_adminapi.services import delete_customer

        self.connect()
        self.g.revoke_error = GoogleError("unreachable", 503)
        with self.assertLogs("zinwe.drive", "WARNING"):
            delete_customer(self.owner)
        self.assertFalse(User.objects.filter(pk=self.owner.pk).exists())

    def test_revoke_account_without_drive_is_a_no_op(self) -> None:
        self.assertEqual(tokens.revoke_account(self.owner), 0)
        self.assertEqual(self.g.calls, [])


class GrantCleanTests(DriveCase):
    def test_unfinished_grants_are_revoked_wiped_then_deleted(self) -> None:
        self.pending()
        now = timezone.now()
        self.assertEqual(tokens.clean_grants(now).wiped, 0)  # still inside its 10 minutes
        result = tokens.clean_grants(now + timedelta(minutes=11))
        self.assertEqual((result.wiped, result.revoked, result.deleted), (1, 1, 0))
        self.assertEqual(self.g.revoked, ["1//refresh-abc"])
        grant = DriveGrant.objects.get()
        self.assertEqual((grant.pending_refresh_enc, grant.pending_hash), (None, None))
        self.assertEqual(tokens.clean_grants(now + timedelta(minutes=12)).wiped, 0)  # once
        DriveGrant.objects.update(created_at=now - timedelta(days=2))
        self.assertEqual(tokens.clean_grants(now).deleted, 1)
        self.assertFalse(DriveGrant.objects.exists())

    def test_finished_grants_are_deleted_after_a_day_and_never_revoked(self) -> None:
        self.connect()
        self.g.revoked.clear()
        DriveGrant.objects.update(created_at=timezone.now() - timedelta(days=2))
        result = tokens.clean_grants()
        self.assertEqual((result.wiped, result.deleted), (0, 1))
        self.assertEqual(self.g.revoked, [])
        self.assertEqual(DriveConnection.objects.get().state, "connected")

    def test_a_started_but_never_called_back_grant_is_deleted(self) -> None:
        self.start()
        DriveGrant.objects.update(created_at=timezone.now() - timedelta(days=2))
        self.assertEqual(tokens.clean_grants().deleted, 1)
        self.assertEqual(self.g.calls, [])


class ProbeTests(DriveCase):
    def setUp(self) -> None:
        super().setUp()
        self.connect()
        self.g.calls.clear()
        self.later = timezone.now() + timedelta(days=8)

    def test_a_recently_used_connection_is_not_probed(self) -> None:
        DriveConnection.objects.update(last_ok_at=timezone.now())
        result = tokens.probe_idle(timezone.now() + timedelta(days=6))
        self.assertEqual((result.ok, result.broken), (0, 0))
        self.assertEqual(self.g.calls, [])

    def test_an_idle_connection_gets_one_about_call(self) -> None:
        DriveConnection.objects.update(last_ok_at=timezone.now() - timedelta(days=8))
        result = tokens.probe_idle()
        self.assertEqual(result.ok, 1)
        self.assertEqual(self.g.names(), ["about"])
        self.assertGreater(DriveConnection.objects.get().last_ok_at, timezone.now() - timedelta(minutes=1))

    def test_a_401_forces_one_refresh(self) -> None:
        DriveConnection.objects.update(last_ok_at=None)
        self.g.about_error = GoogleError("unauthorized", 401)
        self.assertEqual(tokens.probe_idle(self.later).ok, 1)
        self.assertEqual(self.g.names(), ["about", "refresh", "about"])

    def test_a_revoked_grant_turns_broken(self) -> None:
        DriveConnection.objects.update(last_ok_at=None, access_expires_at=timezone.now())
        self.g.refresh_errors = [GoogleError("invalid_grant", 400)]
        with self.captureOnCommitCallbacks(execute=True):
            result = tokens.probe_idle(self.later)
        self.assertEqual((result.ok, result.broken), (0, 1))
        self.assertEqual(DriveConnection.objects.get().state, "broken")
        self.assertEqual(Notification.objects.filter(template="drive_broken").count(), 1)

    def test_google_down_is_counted_not_broken(self) -> None:
        DriveConnection.objects.update(last_ok_at=None)
        self.g.about_error = GoogleError("unreachable", 503)
        self.assertEqual(tokens.probe_idle(self.later).failed, 1)
        self.assertEqual(DriveConnection.objects.get().state, "connected")

    def test_drive_off_probes_nothing(self) -> None:
        with drive_on(ZINWE_DRIVE_ENABLED=False):
            self.assertTrue(tokens.probe_idle(self.later).off)
        self.assertEqual(self.g.calls, [])

    def test_the_hourly_job_runs_both(self) -> None:
        from z_main.management.commands.run_jobs import JOBS

        self.assertIn(("google drive", tokens.run_jobs), [(label, job) for label, job in JOBS
                                                          if label == "google drive"])
        DriveConnection.objects.update(last_ok_at=None)
        summary = tokens.run_jobs().summary()
        self.assertIn("1 idle connection(s) fine", summary)
        self.assertIn("unfinished grant(s)", summary)


class StaffRouteTests(DriveCase):
    def setUp(self) -> None:
        super().setUp()
        self.staff = User.objects.create_superuser("ops@zinwe.local", "ops-12345678")
        self.staff_api = self.api(Token.objects.get_or_create(user=self.staff)[0].key)

    def test_shape_without_names_email_or_ids(self) -> None:
        url = f"/api/admin/customers/{self.owner.pk}/drive/"
        self.assertEqual(self.staff_api.get(url).json(),
                         {"state": "never", "connected_at": None, "last_error_code": None, "files_on_drive": 0})
        self.connect()
        ChatFile.objects.create(owner=self.owner, name="secret-plan.pdf", size=5, store="drive", drive_state="ready",
                                drive_sub="g-sub-1", drive_file_id="1AbCdEfGhIjKlM")
        ChatFile.objects.create(owner=self.owner, name="on-pc.pdf", size=5)
        r = self.staff_api.get(url)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(set(body), {"state", "connected_at", "last_error_code", "files_on_drive"})
        self.assertEqual((body["state"], body["files_on_drive"], body["last_error_code"]), ("connected", 1, None))
        text = r.content.decode()
        for leak in ("ananya", "kitecrest", "secret-plan", "1AbCdEfGhIjKlM", "folder-", "g-sub", "ya29", "1//"):
            self.assertNotIn(leak, text)

    def test_staff_accounts_and_unknown_ids_are_404(self) -> None:
        self.assertEqual(self.staff_api.get(f"/api/admin/customers/{self.staff.pk}/drive/").status_code, 404)
        self.assertEqual(self.staff_api.get("/api/admin/customers/999999/drive/").status_code, 404)

    def test_owners_members_devices_and_strangers_are_refused(self) -> None:
        url = f"/api/admin/customers/{self.owner.pk}/drive/"
        for client in (APIClient(), self.owner_api(), self.api(self.c.member_token, "Member"),
                       self.api(self.c.device_token, "Device")):
            self.assertIn(client.get(url).status_code, (401, 403))


@skipUnless(connection.vendor == "postgresql", "PostgreSQL only: row locks (runs on the VPS test step)")
class RefreshLockTests(CommitTestCase):
    """Two API workers need a fresh token at the same moment: one refresh at Google, both get the same token."""

    def test_two_workers_refresh_once(self) -> None:
        from django.core.cache import cache

        from z_apps._testing import make_company

        cache.clear()
        crypto._cache.update(raw=None, keys=None)
        with drive_on(), fake_google() as g:
            owner = make_company("lock").owner
            DriveConnection.objects.create(
                owner=owner, state="connected", google_sub="g-sub-1", key_id=crypto.writer_key_id(),
                refresh_token_enc=crypto.encrypt("1//refresh-abc", crypto.conn_aad(owner.pk, "refresh_token")))
            real = g.refresh

            def slow_refresh(token: str) -> dict[str, object]:
                time.sleep(0.5)
                return real(token)

            g.refresh = slow_refresh  # type: ignore[method-assign]
            got: list[str] = []
            errors: list[BaseException] = []

            def worker() -> None:
                try:
                    got.append(tokens.access_token(owner.pk))
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    connection.close()

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            self.assertEqual(errors, [])
            self.assertEqual(g.names(), ["refresh"])
            self.assertEqual(got, ["ya29.access-1", "ya29.access-1"])
