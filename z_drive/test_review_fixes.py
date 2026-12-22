"""
be-drive Z1–Z3a review fixes (wave 5 review of `v2/be-drive`, findings 1/9, 3/14, 4/11, 5, 6/10, 7, 12, 15).

- Google's revoke drops the WHOLE user+client grant (FakeGoogle models that, and `unique_refresh` gives every code
  swap a new refresh token as Google does): a token whose Google account is still connected is wiped, never revoked.
- Disconnect reads and wipes under the row lock, then revokes the token it read.
- Every user delete path revokes (pre_delete), once.
- `access_token`: the refresh blob follows the writer key (so `key_id` is true), it refuses to run inside an outer
  transaction, and the unreachable retry runs outside the row lock.
- An odd `exp` claim is a clean `drive_error`, never a 500.
- The log redaction covers non-str args, a non-str msg, `extra=` fields and a Python dict repr.
"""
from __future__ import annotations

import io
import logging
import threading
import time
from datetime import timedelta
from unittest import mock, skipUnless

from django.db import connection, transaction
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from z_auth._testing import CommitTestCase
from z_auth.models import User

from . import crypto, logredact, tokens
from ._testing import KEYS_ONE, KEYS_ONLY_NEW, KEYS_ROTATED, DriveCase, drive_on, fake_google
from .google import DRIVE_FILE_SCOPE, GoogleError, id_token_ok
from .models import DriveConnection, DriveGrant


def refresh_of(owner_id: int) -> str:
    conn = DriveConnection.objects.get(owner_id=owner_id)
    return crypto.decrypt(conn.refresh_token_enc, crypto.conn_aad(owner_id, "refresh_token"))


class SameAccountNeverRevokedTests(DriveCase):
    """Findings 1 and 9: a revoke of ANY token of a Google account kills the live connection of that account."""

    def setUp(self) -> None:
        super().setUp()
        self.g.unique_refresh = True
        with self.captureOnCommitCallbacks(execute=True):
            self.connect()
        self.first = refresh_of(self.owner.pk)
        self.assertEqual(self.first, "1//refresh-abc-1")

    def still_works(self, owner_id: int | None = None) -> None:
        """The live connection still refreshes at Google (it would be `invalid_grant` after a grant revoke)."""
        owner_id = owner_id or self.owner.pk
        self.assertTrue(self.g.live(refresh_of(owner_id)))
        self.assertTrue(tokens.access_token(owner_id, force_refresh=True).startswith("ya29."))
        self.assertEqual(DriveConnection.objects.get(owner_id=owner_id).state, "connected")

    def test_the_fake_drops_the_whole_grant_like_google(self) -> None:
        self.g.revoke("1//refresh-abc-1")
        self.g.refresh_errors.clear()
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(tokens.DriveRefused):
                tokens.access_token(self.owner.pk, force_refresh=True)
        self.assertEqual(DriveConnection.objects.get().state, "broken")

    def test_a_same_account_reconnect_while_connected_revokes_nothing(self) -> None:
        with self.captureOnCommitCallbacks(execute=True):
            body = self.connect()
        self.assertEqual(body["state"], "connected")
        self.assertEqual(self.g.revoked, [])
        self.assertEqual(refresh_of(self.owner.pk), "1//refresh-abc-2")  # the old token is only overwritten
        self.still_works()

    def test_an_abandoned_same_account_reconnect_is_wiped_not_revoked(self) -> None:
        self.pending()  # a second consent for the SAME account, never finished
        result = tokens.clean_grants(timezone.now() + timedelta(minutes=11))
        self.assertEqual((result.wiped, result.revoked), (1, 0))
        self.assertEqual(self.g.revoked, [])
        grant = DriveGrant.objects.get(finished_at__isnull=True)
        self.assertIsNone(grant.pending_refresh_enc)
        self.still_works()

    def test_an_abandoned_grant_of_an_account_not_connected_is_still_revoked(self) -> None:
        self.g.sub, self.g.email = "g-sub-9", "other@kitecrest.in"
        self.pending()
        result = tokens.clean_grants(timezone.now() + timedelta(minutes=11))
        self.assertEqual((result.wiped, result.revoked), (1, 1))
        self.assertEqual(self.g.revoked, ["1//refresh-abc-2"])
        self.still_works()

    def test_a_callback_refusal_for_the_connected_account_revokes_nothing(self) -> None:
        self.g.scope = "openid https://www.googleapis.com/auth/userinfo.email"  # Drive unticked this time
        self.assertEqual(self.callback(self.start()["state"][0])["drive_error"], ["scope_missing"])
        self.g.scope = f"openid {DRIVE_FILE_SCOPE}"
        self.g.claims = {"aud": "someone-else"}
        self.assertEqual(self.callback(self.start()["state"][0])["drive_error"], ["google_error"])
        self.assertEqual(self.g.revoked, [])
        self.still_works()

    def test_an_expired_finish_for_the_connected_account_revokes_nothing(self) -> None:
        pending = self.pending()
        DriveGrant.objects.filter(finished_at__isnull=True).update(
            pending_expires_at=timezone.now() - timedelta(seconds=1))
        r = self.finish(pending)
        self.assertEqual((r.status_code, r.json()["code"]), (400, "pending_expired"))
        self.assertEqual(self.g.revoked, [])
        self.assertIsNone(DriveGrant.objects.get(finished_at__isnull=True).pending_refresh_enc)  # wiped
        self.still_works()

    def test_not_your_pending_for_an_account_connected_elsewhere_revokes_nothing(self) -> None:
        # The other company's owner starts a connect with the SAME Google account (it is connected to acme) and the
        # acme owner finishes it: refused, wiped, but acme's live connection is not killed by a revoke.
        pending = self.pending(self.api(self.other.owner_token))
        r = self.finish(pending)
        self.assertEqual((r.status_code, r.json()["code"]), (403, "not_your_pending"))
        self.assertEqual(self.g.revoked, [])
        self.still_works()

    def test_two_companies_on_one_google_account(self) -> None:
        other = self.api(self.other.owner_token)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.finish(self.pending(other), other).status_code, 200)
        # acme disconnects: its token is wiped; the grant stays, because "other" still uses that account.
        self.assertEqual(self.owner_api().post("/api/drive/disconnect/").json()["state"], "disconnected")
        self.assertEqual(self.g.revoked, [])
        self.assertEqual(bytes(DriveConnection.objects.get(owner=self.owner).refresh_token_enc), b"")
        self.still_works(self.other.owner.pk)
        # Account delete of acme while "other" is connected: nothing revoked either.
        self.assertEqual(tokens.revoke_account(self.owner), 0)
        self.assertEqual(self.g.revoked, [])
        # Now the last company disconnects: revoked at Google.
        other.post("/api/drive/disconnect/")
        self.assertEqual(self.g.revoked, ["1//refresh-abc-2"])

    def test_another_account_replacing_one_still_connected_elsewhere_is_not_revoked(self) -> None:
        other = self.api(self.other.owner_token)
        with self.captureOnCommitCallbacks(execute=True):
            self.finish(self.pending(other), other)  # "other" also on g-sub-1
        self.g.sub, self.g.email = "g-sub-2", "ops@kitecrest.in"
        with self.captureOnCommitCallbacks(execute=True):
            self.connect()  # acme moves to another Google account
        self.assertEqual(self.g.revoked, [])
        self.still_works(self.other.owner.pk)

    def test_another_account_replacing_one_used_nowhere_else_is_revoked(self) -> None:
        self.g.sub, self.g.email = "g-sub-2", "ops@kitecrest.in"
        with self.captureOnCommitCallbacks(execute=True):
            self.connect()
        self.assertEqual(self.g.revoked, ["1//refresh-abc-1"])
        self.still_works()


class DisconnectOrderTests(DriveCase):
    """Findings 6(1) and 10: the token is read and wiped under the row lock, and revoked only after that."""

    def test_the_revoke_runs_after_the_wipe_and_revokes_the_token_it_wiped(self) -> None:
        self.connect()
        seen: list[tuple[str, bytes]] = []
        real = self.g.revoke

        def revoke(token: str) -> None:
            conn = DriveConnection.objects.get(owner=self.owner)
            seen.append((conn.state, bytes(conn.refresh_token_enc)))
            real(token)

        self.g.revoke = revoke  # type: ignore[method-assign]
        self.owner_api().post("/api/drive/disconnect/")
        self.assertEqual(seen, [("disconnected", b"")])
        self.assertEqual(self.g.revoked, ["1//refresh-abc"])


class UserDeleteRevokeTests(DriveCase):
    """Finding 7: a delete outside `delete_customer` (the Django admin, a shell) revokes too; never twice."""

    def test_a_plain_user_delete_revokes_before_the_cascade(self) -> None:
        self.connect()
        seen: list[bool] = []
        real = self.g.revoke

        def revoke(token: str) -> None:
            seen.append(DriveConnection.objects.filter(owner_id=self.owner.pk).exists())
            real(token)

        self.g.revoke = revoke  # type: ignore[method-assign]
        User.objects.filter(pk=self.owner.pk).delete()  # the Django admin's bulk delete path
        self.assertEqual((self.g.revoked, seen), (["1//refresh-abc"], [True]))
        self.assertFalse(DriveConnection.objects.exists())

    def test_delete_customer_revokes_once(self) -> None:
        from z_adminapi.services import delete_customer

        self.connect()
        delete_customer(self.owner)
        self.assertEqual(self.g.names().count("revoke"), 1)

    def test_a_revoke_failure_never_stops_a_plain_delete(self) -> None:
        self.connect()
        self.g.revoke_error = GoogleError("unreachable", 503)
        with self.assertLogs("zinwe.drive", "WARNING"):
            User.objects.get(pk=self.owner.pk).delete()
        self.assertFalse(User.objects.filter(pk=self.owner.pk).exists())

    def test_deleting_someone_without_drive_calls_nobody(self) -> None:
        User.objects.get(pk=self.other.owner.pk).delete()
        self.assertEqual(self.g.calls, [])


class AccessTokenFixTests(DriveCase):
    def setUp(self) -> None:
        super().setUp()
        self.connect()
        self.g.calls.clear()
        self.pk = self.owner.pk

    def keys(self, raw: str) -> override_settings:
        crypto._cache.update(raw=None, keys=None)
        self.addCleanup(crypto._cache.update, raw=None, keys=None)
        return drive_on(ZINWE_DRIVE_TOKEN_KEYS=raw)

    def test_a_refresh_moves_the_refresh_blob_to_the_writer_key_so_key_id_is_true(self) -> None:
        # Findings 4 and 11. Connected under k1; k2 becomes the writer; Google does NOT rotate the refresh token.
        self.assertEqual(DriveConnection.objects.get().key_id, "k1")
        with self.keys(KEYS_ROTATED):
            tokens.access_token(self.pk, force_refresh=True)
            conn = DriveConnection.objects.get()
            self.assertEqual(conn.key_id, "k2")
            self.assertEqual(crypto.key_id_of(conn.refresh_token_enc), "k2")
            self.assertEqual(crypto.key_id_of(conn.access_token_enc), "k2")
        # So dropping k1 now (trusting the column) breaks nothing.
        with self.keys(KEYS_ONLY_NEW):
            self.assertTrue(tokens.access_token(self.pk, force_refresh=True).startswith("ya29."))
            self.assertEqual(DriveConnection.objects.get().state, "connected")

    def test_the_same_key_leaves_the_refresh_blob_alone(self) -> None:
        before = bytes(DriveConnection.objects.get().refresh_token_enc)
        with self.keys(KEYS_ONE):
            tokens.access_token(self.pk, force_refresh=True)
        self.assertEqual(bytes(DriveConnection.objects.get().refresh_token_enc), before)

    def test_it_refuses_to_run_inside_an_outer_transaction(self) -> None:
        # Finding 5: inside an outer atomic, a broken state + event + email would be rolled back with the caller.
        self.g.refresh_errors = [GoogleError("invalid_grant", 400)]
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                tokens.access_token(self.pk, force_refresh=True)
        self.assertEqual(self.g.calls, [])
        # Outside a transaction it commits the broken state on its own.
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(tokens.DriveRefused):
                tokens.access_token(self.pk, force_refresh=True)
        self.assertEqual(DriveConnection.objects.get().state, "broken")

    def test_the_unreachable_retry_runs_outside_the_row_lock(self) -> None:
        # Finding 12: one Google call under the lock; last_error committed and the lock let go before the back-off.
        self.g.refresh_errors = [GoogleError("unreachable", 503), GoogleError("unreachable", 503)]
        base = len(connection.atomic_blocks)
        during_sleep: list[tuple[int, str]] = []

        def sleep(seconds: float) -> None:
            during_sleep.append((len(connection.atomic_blocks) - base,
                                 DriveConnection.objects.get().last_error_code))

        with mock.patch.object(tokens.time, "sleep", sleep):
            with self.assertRaises(tokens.DriveRefused) as caught:
                tokens.access_token(self.pk, force_refresh=True)
        self.assertEqual(caught.exception.code, "drive_unreachable")
        self.assertEqual(during_sleep, [(0, "google_unreachable")])
        self.assertEqual(self.g.names(), ["refresh", "refresh"])

    def test_another_google_error_is_answered_at_once(self) -> None:
        self.g.refresh_errors = [GoogleError("google_error", 500)]
        with mock.patch.object(tokens.time, "sleep") as sleep:
            with self.assertRaises(tokens.DriveRefused):
                tokens.access_token(self.pk, force_refresh=True)
        sleep.assert_not_called()
        self.assertEqual(self.g.names(), ["refresh"])


class OddExpClaimTests(DriveCase):
    """Finding 15."""

    def test_a_non_numeric_exp_is_a_clean_drive_error(self) -> None:
        for exp in ("soon", [], {"a": 1}):
            self.g.claims = {"exp": exp}
            self.g.revoked.clear()
            self.assertEqual(self.callback(self.start()["state"][0])["drive_error"], ["google_error"], exp)
            self.assertEqual(self.g.revoked, ["1//refresh-abc"], exp)
        self.assertFalse(DriveConnection.objects.exists())

    def test_id_token_ok_never_raises(self) -> None:
        base = {"aud": "c", "iss": "https://accounts.google.com", "email_verified": True, "sub": "s", "email": "e"}
        for exp in ("soon", None, [], "1e999", object()):
            self.assertFalse(id_token_ok({**base, "exp": exp}, "c"), exp)
        self.assertTrue(id_token_ok({**base, "exp": str(int(time.time()) + 60)}, "c"))


class RedactionHardeningTests(SimpleTestCase):
    """Findings 3 and 14: whatever is logged, through a handler that carries the filter (as settings.LOGGING does)."""

    def emit(self, *calls: tuple) -> str:
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(logredact.RedactFilter())
        handler.setFormatter(logging.Formatter("%(message)s|%(tok)s"))
        log = logging.getLogger("z_drive.test.hardening")
        log.addHandler(handler)
        log.propagate = False
        log.setLevel(logging.INFO)
        try:
            for msg, args, extra in calls:
                log.info(msg, *args, extra={"tok": "-", **extra})
        finally:
            log.removeHandler(handler)
        return stream.getvalue()

    def test_exceptions_lists_objects_extras_and_dict_reprs(self) -> None:
        class Holder:
            def __str__(self) -> str:
                return "holder 1//obj-SECRET"

        text = self.emit(
            ("%s", (GoogleError("refresh 1//exc-SECRET failed", 400),), {}),
            ("%s", (["ya29.list-SECRET", 3],), {}),
            ("%s and %d", (Holder(), 7), {}),
            ("%s", ({"id_token": "eyJdict.SECRET.sig", "n": 1},), {}),   # a single dict arg
            ("%s", (("x", {"id_token": "eyJrepr.SECRET.sig"}),), {}),   # a dict repr inside a tuple
            ("plain", (), {"tok": "ya29.extra-SECRET"}),
            (GoogleError("msg 1//msgobj-SECRET"), (), {}),
        )
        for secret in ("exc-SECRET", "list-SECRET", "obj-SECRET", "dict.SECRET", "repr.SECRET", "extra-SECRET",
                       "msgobj-SECRET"):
            self.assertNotIn(secret, text)
        self.assertIn("and 7|", text)                                  # numbers stay numbers
        self.assertIn("'id_token': '[redacted]'", text)
        self.assertIn("plain|[redacted]", text)

    def test_clean_values_are_left_exactly_as_they_were(self) -> None:
        marker = object()
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "%r %d %s", (marker, 5, ["a"]), None)
        record.extra_obj = marker
        logredact.RedactFilter().filter(record)
        self.assertIs(record.args[0], marker)
        self.assertIs(record.extra_obj, marker)
        self.assertEqual(record.getMessage(), f"{marker!r} 5 ['a']")

    def test_a_request_object_in_extra_stays_an_object(self) -> None:
        # django.request logs a 500 with extra={"request": request}; its repr holds the full URL (?code=… on the Drive
        # callback). The handler (OpsErrorHandler) reads request.method / resolver_match, so it must stay the object.
        from django.test import RequestFactory

        request = RequestFactory().get("/api/drive/callback/", {"state": "s", "code": "c0de-SECRET"})
        self.assertIn("code=c0de-SECRET", repr(request))
        record = logging.LogRecord("django.request", logging.ERROR, __file__, 1, "Internal Server Error: %s",
                                   (request.path,), None)
        record.request, record.status_code = request, 500
        logredact.RedactFilter().filter(record)
        self.assertIs(record.request, request)
        self.assertEqual((record.status_code, record.getMessage()),
                         (500, "Internal Server Error: /api/drive/callback/"))

    def test_the_filter_never_raises_on_a_broken_format(self) -> None:
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "%d", ("not a number",), None)
        self.assertTrue(logredact.RedactFilter().filter(record))


@skipUnless(connection.vendor == "postgresql", "PostgreSQL only: row locks (runs on the VPS test step)")
class FirstFinishRaceTests(CommitTestCase):
    """Finding 6(2): two first-time finishes of one company (two tabs) -> one connection, no IntegrityError."""

    def test_two_tabs_finish_at_once(self) -> None:
        from django.core.cache import cache
        from rest_framework.test import APIClient

        from z_apps._testing import make_company

        cache.clear()
        crypto._cache.update(raw=None, keys=None)
        with drive_on(), fake_google() as g:
            g.unique_refresh = True
            company = make_company("race")
            token = company.owner_token

            def client() -> APIClient:
                c = APIClient()
                c.credentials(HTTP_AUTHORIZATION=f"Token {token}")
                return c

            from urllib.parse import parse_qs, urlsplit

            pendings = []
            for _ in range(2):
                state = parse_qs(urlsplit(client().post("/api/drive/connect/").json()["auth_url"]).query)["state"][0]
                where = APIClient().get("/api/drive/callback/", {"state": state, "code": "4/0c"})["Location"]
                pendings.append(parse_qs(urlsplit(where).query)["pending"][0])
            codes: list[int] = []
            errors: list[BaseException] = []

            def worker(pending: str) -> None:
                try:
                    codes.append(client().post("/api/drive/connect/finish/", {"pending": pending},
                                               format="json").status_code)
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)
                finally:
                    connection.close()

            threads = [threading.Thread(target=worker, args=(p,)) for p in pendings]
            for t in threads:
                t.start()
            for t in threads:
                t.join(20)
            self.assertEqual(errors, [])
            self.assertEqual(sorted(codes), [200, 200])
            self.assertEqual(DriveConnection.objects.filter(owner=company.owner).count(), 1)
            self.assertEqual(g.revoked, [])  # same account: nothing revoked
