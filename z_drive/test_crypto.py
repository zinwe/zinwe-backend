"""
Z1 (BE-05, spec v18 §3.1, §3.4, §10.1 "Crypto"): the token cipher, key ids and rotation, Drive off without a key,
the logging redaction, the models kept out of the Django admin, and the migrations.
"""
from __future__ import annotations

import io
import logging

from django.contrib import admin
from django.core.management import CommandError, call_command
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings

from z_apps._testing import make_company

from . import crypto, logredact
from ._testing import DRIVE_SETTINGS, KEYS_ONE, KEYS_ONLY_NEW, KEYS_ROTATED
from .config import drive_enabled
from .models import DriveConnection, DriveGrant, DriveRules


def fresh() -> None:
    crypto._cache.update(raw=None, keys=None)


class CipherTests(SimpleTestCase):
    def setUp(self) -> None:
        fresh()
        self.addCleanup(fresh)

    def test_round_trip_with_a_fresh_nonce_each_write(self) -> None:
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=KEYS_ONE):
            aad = crypto.conn_aad(7, "refresh_token")
            a, b = crypto.encrypt("1//refresh-abc", aad), crypto.encrypt("1//refresh-abc", aad)
            self.assertNotEqual(a, b)  # a new nonce every time
            self.assertEqual(crypto.decrypt(a, aad), "1//refresh-abc")
            self.assertEqual(crypto.decrypt(memoryview(b), aad), "1//refresh-abc")
            self.assertTrue(a.startswith(b"v1\x02k1"))
            self.assertEqual(crypto.key_id_of(a), "k1")
            self.assertNotIn(b"refresh-abc", a)

    def test_a_blob_moved_to_another_row_or_field_does_not_open(self) -> None:
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=KEYS_ONE):
            blob = crypto.encrypt("1//refresh-abc", crypto.conn_aad(7, "refresh_token"))
            for aad in (crypto.conn_aad(8, "refresh_token"), crypto.conn_aad(7, "access_token"),
                        crypto.grant_aad(7, "pending_refresh")):
                with self.assertRaises(crypto.CryptoError):
                    crypto.decrypt(blob, aad)
            damaged = blob[:-1] + bytes([blob[-1] ^ 1])
            with self.assertRaises(crypto.CryptoError):
                crypto.decrypt(damaged, crypto.conn_aad(7, "refresh_token"))
            for junk in (b"", b"v1", b"xx\x02k1" + b"0" * 40, None):
                with self.assertRaises(crypto.CryptoError):
                    crypto.decrypt(junk, crypto.conn_aad(7, "refresh_token"))
        with self.assertRaises(ValueError):
            crypto.conn_aad(7, "password")

    def test_a_key_id_that_is_not_configured_fails(self) -> None:
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=KEYS_ONE):
            blob = crypto.encrypt("ya29.secret", crypto.conn_aad(1, "access_token"))
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=KEYS_ONLY_NEW):
            with self.assertRaises(crypto.CryptoError) as caught:
                crypto.decrypt(blob, crypto.conn_aad(1, "access_token"))
            self.assertNotIn("ya29", str(caught.exception))

    def test_the_first_key_writes_and_every_key_reads(self) -> None:
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=KEYS_ONE):
            old = crypto.encrypt("1//x", crypto.conn_aad(1, "refresh_token"))
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=KEYS_ROTATED):
            new = crypto.encrypt("1//y", crypto.conn_aad(1, "refresh_token"))
            self.assertEqual(crypto.key_id_of(new), "k2")
            self.assertEqual(crypto.decrypt(old, crypto.conn_aad(1, "refresh_token")), "1//x")
            self.assertTrue(crypto.needs_rotation(old))
            self.assertFalse(crypto.needs_rotation(new))

    def test_malformed_or_missing_keys_mean_no_keys(self) -> None:
        material = KEYS_ONE.split(":", 1)[1]
        bad = ["k1", "k1:", "k1:not-base64!", "k1:QUJD", f"bad id!:{material}", f"{KEYS_ONE},{KEYS_ONE}"]
        for raw in bad:
            fresh()
            with override_settings(ZINWE_DRIVE_TOKEN_KEYS=raw), self.assertLogs("zinwe.drive", "ERROR") as logs:
                self.assertIsNone(crypto.keys(), raw)
                with self.assertRaises(crypto.CryptoError):
                    crypto.encrypt("x", crypto.conn_aad(1, "refresh_token"))
            # The log says the value can't be read, never the value itself.
            self.assertFalse(any(material[:12] in line for line in logs.output), raw)
        fresh()
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=""):
            self.assertIsNone(crypto.keys())


class DriveOffTests(SimpleTestCase):
    """Fail closed (v18 §3.3): any missing piece = Drive off."""

    def setUp(self) -> None:
        fresh()
        self.addCleanup(fresh)

    def test_every_missing_piece_turns_drive_off(self) -> None:
        with override_settings(**DRIVE_SETTINGS):
            self.assertTrue(drive_enabled())
        for name, value in (("ZINWE_DRIVE_TOKEN_KEYS", ""), ("ZINWE_DRIVE_TOKEN_KEYS", "k1:short"),
                            ("ZINWE_DRIVE_CLIENT_ID", ""), ("ZINWE_DRIVE_CLIENT_SECRET", ""),
                            ("ZINWE_DRIVE_REDIRECT_URI", ""), ("ZINWE_DRIVE_ENABLED", False)):
            fresh()
            with override_settings(**{**DRIVE_SETTINGS, name: value}), self.assertNoLogs("zinwe.drive", "CRITICAL"):
                self.assertFalse(drive_enabled(), name)

    def test_the_local_default_is_off(self) -> None:
        # No Drive env in the test settings: nothing configured, nothing on.
        self.assertFalse(drive_enabled())


class RotationTests(TestCase):
    def setUp(self) -> None:
        fresh()
        self.addCleanup(fresh)
        self.c = make_company("acme")

    def _rows(self) -> tuple[DriveConnection, DriveGrant]:
        owner = self.c.owner
        conn = DriveConnection.objects.create(owner=owner, google_sub="s", key_id="k1")
        conn.refresh_token_enc = crypto.encrypt("1//refresh", crypto.conn_aad(owner.pk, "refresh_token"))
        conn.access_token_enc = crypto.encrypt("ya29.access", crypto.conn_aad(owner.pk, "access_token"))
        conn.save()
        grant = DriveGrant.objects.create(owner=owner, state_hash="a" * 64)
        grant.verifier_enc = crypto.encrypt("verifier", crypto.grant_aad(grant.pk, "verifier"))
        grant.pending_refresh_enc = crypto.encrypt("1//parked", crypto.grant_aad(grant.pk, "pending_refresh"))
        grant.save()
        return conn, grant

    def test_rotation_reencrypts_every_blob_with_the_first_key(self) -> None:
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=KEYS_ONE):
            conn, grant = self._rows()
        fresh()
        out = io.StringIO()
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=KEYS_ROTATED):
            call_command("rotate_drive_keys", stdout=out)
        self.assertIn("re-encrypted 4 blob(s) on 1 connection(s) and 1 grant(s); 0 could not be read", out.getvalue())
        self.assertNotIn("refresh", out.getvalue().replace("re-encrypted", ""))
        fresh()
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=KEYS_ONLY_NEW):  # the old key dropped: everything still opens
            conn.refresh_from_db()
            grant.refresh_from_db()
            self.assertEqual(conn.key_id, "k2")
            self.assertEqual(crypto.decrypt(conn.refresh_token_enc, crypto.conn_aad(conn.pk, "refresh_token")),
                             "1//refresh")
            self.assertEqual(crypto.decrypt(conn.access_token_enc, crypto.conn_aad(conn.pk, "access_token")),
                             "ya29.access")
            self.assertEqual(crypto.decrypt(grant.verifier_enc, crypto.grant_aad(grant.pk, "verifier")), "verifier")
            self.assertEqual(crypto.decrypt(grant.pending_refresh_enc,
                                            crypto.grant_aad(grant.pk, "pending_refresh")), "1//parked")
            # A second run has nothing to do.
            fresh()
            out = io.StringIO()
            call_command("rotate_drive_keys", stdout=out)
            self.assertIn("re-encrypted 0 blob(s)", out.getvalue())

    def test_a_blob_of_a_missing_key_is_kept_and_reported(self) -> None:
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=KEYS_ONE):
            conn, _ = self._rows()
        before = bytes(DriveConnection.objects.get(pk=conn.pk).refresh_token_enc)
        fresh()
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=f"k3:{KEYS_ONLY_NEW.split(':', 1)[1]}"), \
                self.assertRaises(CommandError):
            call_command("rotate_drive_keys", stdout=io.StringIO())
        self.assertEqual(bytes(DriveConnection.objects.get(pk=conn.pk).refresh_token_enc), before)

    def test_no_key_no_rotation(self) -> None:
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=""), self.assertRaises(CommandError):
            call_command("rotate_drive_keys", stdout=io.StringIO())


class RedactionTests(SimpleTestCase):
    """v18 §3.4: each pattern is replaced, the rest of the record is kept, nothing is dropped."""

    SECRETS = {
        "access token": "GET files with ya29.a0AfB_byC-xyz.123 ok",
        "refresh token": "refresh 1//0gLkq-Abc_def.9 done",
        "session url": "PUT https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=ADPycd-x1 x",
        "code in a url": 'GET /api/drive/callback/?state=s1&code=4/0AeaY-code_1 200',
        "code first": "GET /api/drive/callback/?code=4/0AeaY-abc&state=s 302",
        "json tokens": '{"access_token": "abc.def", "refresh_token":"r-1", "id_token" : "eyJ.x.y", "scope": "openid"}',
        "pending": "GET /app/storage?drive=finish&pending=kq3-Zz_9 200",
    }

    def test_each_pattern_is_redacted_and_the_rest_kept(self) -> None:
        out = {k: logredact.redact(v) for k, v in self.SECRETS.items()}
        self.assertEqual(out["access token"], "GET files with [redacted] ok")
        self.assertEqual(out["refresh token"], "refresh [redacted] done")
        self.assertEqual(out["session url"], "PUT https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable"
                                             "&upload_id=[redacted] x")
        self.assertEqual(out["code in a url"], "GET /api/drive/callback/?state=s1&code=[redacted] 200")
        self.assertEqual(out["code first"], "GET /api/drive/callback/?code=[redacted]&state=s 302")
        self.assertEqual(out["json tokens"], '{"access_token": "[redacted]", "refresh_token":"[redacted]", '
                                             '"id_token" : "[redacted]", "scope": "openid"}')
        self.assertEqual(out["pending"], "GET /app/storage?drive=finish&pending=[redacted] 200")
        # Unrelated text is untouched, the redaction is idempotent.
        for text in ("postcode=110078", "barcode: 1234", "the code is fine", "decode=1"):
            self.assertEqual(logredact.redact(text), text)
        for text in out.values():
            self.assertEqual(logredact.redact(text), text)

    def test_every_logger_and_handler_gets_redacted_records(self) -> None:
        # A logger with its own handler that doesn't propagate (like uvicorn's access log), with args.
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(name)s %(message)s"))
        log = logging.getLogger("z_drive.test.access")
        log.addHandler(handler)
        log.propagate = False
        log.setLevel(logging.INFO)
        try:
            log.info('%s - "%s %s HTTP/1.1" %d', "127.0.0.1", "GET",
                     "/api/drive/callback/?state=abc&code=4/0Secret-code", 302)
            log.info("token %s", b'{"access_token": "ya29.bytes"}')
            try:
                raise ValueError("refresh 1//0gTrace-token failed")
            except ValueError:
                log.exception("google said %r", {"refresh_token": "1//dict-token"})
        finally:
            log.removeHandler(handler)
        text = stream.getvalue()
        self.assertIn('127.0.0.1 - "GET /api/drive/callback/?state=abc&code=[redacted] HTTP/1.1" 302', text)
        for secret in ("4/0Secret-code", "ya29.bytes", "1//0gTrace-token", "1//dict-token"):
            self.assertNotIn(secret, text)
        self.assertIn("ValueError: refresh [redacted] failed", text)  # the traceback is kept, redacted
        self.assertIn("google said", text)

    def test_the_root_logger_carries_the_filter(self) -> None:
        self.assertTrue(any(isinstance(f, logredact.RedactFilter) for f in logging.getLogger().filters))
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "ya29.abc %s", ("1//def",), None)
        self.assertTrue(logredact.RedactFilter().filter(record))  # never dropped
        self.assertEqual(record.getMessage(), "[redacted] [redacted]")

    def test_settings_put_the_filter_on_the_handlers(self) -> None:
        from django.conf import settings

        self.assertEqual(settings.LOGGING["filters"]["redact"]["()"], "z_drive.logredact.RedactFilter")
        for name in ("console", "ops_errors"):
            self.assertIn("redact", settings.LOGGING["handlers"][name]["filters"])


class ModelTests(TestCase):
    def test_no_drive_model_and_no_chat_file_in_the_django_admin(self) -> None:
        from z_chat.models import ChatFile

        for model in (DriveConnection, DriveGrant, DriveRules, ChatFile):
            self.assertFalse(admin.site.is_registered(model), model.__name__)

    def test_defaults_and_chat_file_columns(self) -> None:
        from z_chat.models import ChatFile

        c = make_company("acme")
        rules = DriveRules.objects.create(owner=c.owner)
        self.assertEqual((rules.mode, rules.rules, rules.version),
                         ("drive", [{"kinds": ["video"], "over_mb": 100, "then": "pc"}], 1))
        # v1.7 code inserting a chat file without the v1.8 columns gets the database defaults.
        with connection.cursor() as cur:
            cur.execute("SELECT store, drive_state, drive_file_id, drive_sub, drive_md5, drive_sessions, stopped_by, "
                        "target_kind FROM z_chat_chatfile WHERE 1=0")
        row = ChatFile.objects.create(owner=c.owner, name="a.pdf", size=1)
        row.refresh_from_db()
        self.assertEqual((row.store, row.drive_state, row.drive_sessions, row.stopped_by, row.target_kind,
                          row.target_id, row.target_personal, row.reuse_of, row.state_at),
                         ("pc", "", 0, "", "", None, None, None, None))
        names = {f.name for f in ChatFile._meta.get_fields()}
        self.assertTrue({"store", "drive_state", "drive_file_id", "drive_sub", "drive_md5", "drive_uploaded_at",
                         "drive_sessions", "state_at", "stopped_by", "target_kind", "target_id", "target_personal",
                         "reuse_of"} <= names)

    def test_migrations_are_additive_and_chained(self) -> None:
        from django.db.migrations.loader import MigrationLoader

        loader = MigrationLoader(None, ignore_no_migrations=True)
        drive = loader.disk_migrations[("z_drive", "0001_initial")]
        self.assertEqual(drive.dependencies, [("z_auth", "__first__")])  # the swappable user model only
        chat = loader.disk_migrations[("z_chat", "0006_chatfile_drive")]
        self.assertEqual(chat.dependencies, [("z_chat", "0005_chatfile_task")])
        self.assertEqual({type(op).__name__ for op in chat.operations}, {"AddField", "AddIndex"})
        # Only one leaf per app (R2 also runs makemigrations --check).
        self.assertEqual(len(loader.graph.leaf_nodes("z_chat")), 1)
        self.assertEqual(len(loader.graph.leaf_nodes("z_drive")), 1)

    def test_str_never_names_the_google_account(self) -> None:
        c = make_company("acme")
        conn = DriveConnection.objects.create(owner=c.owner, google_email="ananya@kitecrest.in")
        self.assertNotIn("@", str(conn))
