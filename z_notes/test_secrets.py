"""
Secret card routes (specs/v19.md §4.1, §4.5–§4.8; BD3b, NOTE-03, BE-08): create / change, reveal with its log row in
the same transaction, `Cache-Control: no-store`, the unlock rule (S7), the extension refusal, the per-person reveal
limits, expiry (410 before the job, wiped by it), view-once, the log, 90-day tombstones, secrets off, and the S3
planted-value sweep (logs, SQL, live rows, mail, every table, admin).
"""
from __future__ import annotations

import json
import logging
from datetime import timedelta
from unittest import mock

from django.apps import apps
from django.contrib import admin
from django.core import mail, serializers
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from z_live.models import LiveEvent

from . import crypto, jobs
from ._testing import NotesCase
from .models import CompanyKey, Note, NoteRemoval, SecretCard, SecretReveal

PLANTED = "Hunter2-Planted!"
PC_APP = "windows/1.9.0 (windows; 1)"


class _Capture(logging.Handler):
    """Every log record of the run, formatted with its traceback (the "test log" S3 greps)."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.lines: list[str] = []
        self.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(self.format(record) + " " + repr(record.__dict__.get("args")))


class SecretRoutesTests(NotesCase):
    def reveal(self, client, note_id: int, **body):  # type: ignore[no-untyped-def]
        body.setdefault("purpose", "show")
        return client.post(f"/api/notes/{note_id}/secret/reveal/", body, format="json")

    # --- create / change -----------------------------------------------------------------------------------------

    def test_create_keeps_the_values_sealed(self) -> None:
        body = self.secret()
        self.assertNotIn(PLANTED, json.dumps(body))
        self.assertEqual(body["secret"]["field_names"], ["username", "password", "url", "notes"])
        self.assertNotIn("fields", body["secret"])
        card = SecretCard.objects.get(note_id=body["id"])
        self.assertNotIn(PLANTED.encode(), bytes(card.blob))
        self.assertEqual(card.site, "bank.example")
        self.assertEqual(self.note(body["id"]).search_text.strip().lower(), "bank login")
        self.assertEqual(self.owner.get(f"/api/notes/?q=Hunter2").json()["results"], [])

    def test_security_codes_and_size_are_refused_without_echoing_values(self) -> None:
        bad = self.owner.post("/api/notes/", {"kind": "secret", "title": "Visa", "secret": {
            "type": "card", "fields": {"number": "4111111111111111", "cvv": "987"}}}, format="json")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("3-digit", json.dumps(bad.json()))
        self.assertNotIn("987", bad.content.decode())
        big = self.owner.post("/api/notes/", {"kind": "secret", "title": "Big", "secret": {
            "type": "login", "fields": {"username": "u" * 2000, "password": "p" * 2000, "url": "x" * 2000,
                                        "notes": PLANTED * 100}}}, format="json")
        self.assertEqual(big.status_code, 400)
        self.assertNotIn(PLANTED, big.content.decode())
        self.assertFalse(SecretCard.objects.exists())

    def test_card_hint_is_the_last_four_digits(self) -> None:
        body = self.make(self.owner, kind="secret", title="Visa", secret={
            "type": "card", "fields": {"number": "4111 1111 1111 1234", "name": "A", "expiry": "12/29"}})
        self.assertEqual(SecretCard.objects.get(note_id=body["id"]).hint, "1234")

    def test_creator_changes_some_fields_and_others_are_kept(self) -> None:
        note = self.secret(share={"mode": "team"})
        put = self.owner.put(f"/api/notes/{note['id']}/secret/", {"fields": {"password": "N3w-Value!"},
                                                                   "expires": "7d"}, format="json")
        self.assertEqual(put.status_code, 200, put.content)
        self.assertNotIn("N3w-Value!", put.content.decode())
        self.assertEqual(put.json()["rev"], note["rev"] + 1)
        fields = self.reveal(self.owner, note["id"]).json()["fields"]
        self.assertEqual((fields["password"], fields["username"]), ("N3w-Value!", "ananya@acme.in"))
        card = SecretCard.objects.get(note_id=note["id"])
        self.assertAlmostEqual((card.expires_at - timezone.now()).total_seconds(), 7 * 86400, delta=60)
        refused = self.client_for("member", app=PC_APP).put(f"/api/notes/{note['id']}/secret/",
                                                           {"fields": {"password": "x"}}, format="json")
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["code"], "not_creator")

    # --- reveal --------------------------------------------------------------------------------------------------

    def test_reveal_answers_no_store_and_logs_in_the_same_transaction(self) -> None:
        note = self.secret()
        response = self.reveal(self.owner, note["id"], purpose="copy", field="password")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        body = response.json()
        self.assertEqual(body["fields"], {"password": PLANTED})
        self.assertEqual((body["hide_after_s"], body["clear_clipboard_after_s"]), (30, 30))
        row = SecretReveal.objects.get(pk=body["reveal_id"])
        self.assertEqual((row.purpose, row.field, row.actor_kind, row.note_id), ("copy", "password", "owner",
                                                                                  note["id"]))
        all_fields = self.reveal(self.owner, note["id"]).json()["fields"]
        self.assertEqual(set(all_fields), {"username", "password", "url", "notes"})

    def test_no_log_row_means_no_answer(self) -> None:
        note = self.secret()
        with mock.patch.object(SecretReveal.objects, "create", side_effect=RuntimeError("disk full")):
            response = self.reveal(self.owner, note["id"])
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "secrets_off")
        self.assertNotIn(PLANTED, response.content.decode())
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertFalse(SecretReveal.objects.exists())

    def test_bad_bodies(self) -> None:
        note = self.secret()
        for body in ({"purpose": "print"}, {"purpose": "show", "field": "pin"},
                     {"purpose": "show", "unlock": "face"}):
            self.assertEqual(self.reveal(self.owner, note["id"], **body).status_code, 400, body)
        self.assertFalse(SecretReveal.objects.exists())

    def test_android_unlock_none_is_refused_s7(self) -> None:
        note = self.secret(share={"mode": "team"})
        phone = self.member  # session platform android
        refused = self.reveal(phone, note["id"], unlock="none")
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["code"], "unlock_required")
        self.assertEqual(self.reveal(phone, note["id"]).status_code, 403)  # unlock left out = none
        self.assertEqual(self.reveal(phone, note["id"], unlock="biometric").status_code, 200)
        owner_phone = self.client_for("owner", app="zinwe_business/1.9.0 (android; 50)")
        self.assertEqual(self.reveal(owner_phone, note["id"], unlock="none").status_code, 403)
        self.assertEqual(self.reveal(owner_phone, note["id"], unlock="device_pin").status_code, 200)
        self.assertEqual(self.reveal(self.device, note["id"], unlock="none").status_code, 200)  # a PC is no phone
        self.assertEqual(SecretReveal.objects.count(), 3)

    def test_android_header_on_a_web_session_counts(self) -> None:
        from z_apps._testing import make_session

        _, web = make_session(self.karan, app="web", platform="web")
        note = self.secret(share={"mode": "team"})
        client = self.client_for("owner")
        client.credentials(HTTP_AUTHORIZATION=f"Member {web}", HTTP_X_ZINWE_APP="zinwe/1.9.0 (android; 41)")
        self.assertEqual(self.reveal(client, note["id"], unlock="none").status_code, 403)
        plain = self.client_for("owner")
        plain.credentials(HTTP_AUTHORIZATION=f"Member {web}")
        self.assertEqual(self.reveal(plain, note["id"], unlock="none").status_code, 200)

    def test_extension_never_creates_or_reveals(self) -> None:
        note = self.secret(share={"mode": "team"})
        ext = self.client_for("owner", app="extension/1.9.0 (chrome; 3)")
        create = ext.post("/api/notes/", {"kind": "secret", "title": "x", "secret": {
            "type": "password", "fields": {"password": PLANTED}}}, format="json")
        self.assertEqual(create.status_code, 403)
        self.assertEqual(create.json()["code"], "extension_secret")
        self.assertEqual(self.reveal(ext, note["id"]).status_code, 403)
        from z_apps._testing import make_session

        _, ext_session = make_session(self.karan, app="extension", platform="chrome")
        member_ext = self.client_for("owner")
        member_ext.credentials(HTTP_AUTHORIZATION=f"Member {ext_session}")
        self.assertEqual(self.reveal(member_ext, note["id"], unlock="biometric").status_code, 403)
        self.assertEqual(member_ext.put(f"/api/notes/{note['id']}/secret/", {"fields": {"password": "x"}},
                                        format="json").status_code, 403)
        self.assertFalse(SecretReveal.objects.exists())

    def test_outside_the_audience_is_404(self) -> None:
        private = self.secret()  # owner's private card
        for client in (self.client_for("member", app=PC_APP), self.client_for("other"),
                       self.client_for("other_owner")):
            self.assertEqual(self.reveal(client, private["id"], unlock="biometric").status_code, 404)
            self.assertEqual(client.get(f"/api/notes/{private['id']}/secret/log/").status_code, 404)
            self.assertEqual(client.put(f"/api/notes/{private['id']}/secret/", {"fields": {"password": "x"}},
                                        format="json").status_code, 404)
        text = self.make(self.owner, title="plain")
        self.assertEqual(self.reveal(self.owner, text["id"]).status_code, 404)

    def test_reveal_limits_are_per_person(self) -> None:
        note = self.secret(share={"mode": "team"})
        cache.clear()
        for _ in range(10):
            self.assertEqual(self.reveal(self.owner, note["id"]).status_code, 200)
        limited = self.reveal(self.owner, note["id"])
        self.assertEqual(limited.status_code, 429)
        self.assertNotIn(PLANTED, limited.content.decode())
        self.assertEqual(self.reveal(self.device, note["id"]).status_code, 200)  # Karan has his own bucket

    def test_hourly_limit_is_shared_by_a_members_pc_and_phone(self) -> None:
        from .views import SecretRevealHourly

        note = self.secret(share={"mode": "team"})
        cache.clear()
        with mock.patch.dict(SecretRevealHourly.THROTTLE_RATES, {"secret_reveal": "3/hour"}):
            self.assertEqual(self.reveal(self.device, note["id"]).status_code, 200)
            self.assertEqual(self.reveal(self.device, note["id"]).status_code, 200)
            self.assertEqual(self.reveal(self.member, note["id"], unlock="biometric").status_code, 200)
            self.assertEqual(self.reveal(self.member, note["id"], unlock="biometric").status_code, 429)
            self.assertEqual(self.reveal(self.priya_client, note["id"], unlock="biometric").status_code, 200)

    # --- expiry, view-once, delete -------------------------------------------------------------------------------

    def test_expired_card_is_410_before_the_job_and_wiped_by_it(self) -> None:
        note = self.secret(share={"mode": "team"}, secret={"type": "password", "fields": {"password": PLANTED},
                                                           "expires": "1h"})
        SecretCard.objects.filter(note_id=note["id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
        gone = self.reveal(self.owner, note["id"])
        self.assertEqual(gone.status_code, 410)
        self.assertEqual(gone.json()["code"], "secret_expired")
        self.assertEqual(self.owner.get(f"/api/notes/{note['id']}/").status_code, 410)
        self.assertNotIn(note["id"], [n["id"] for n in self.owner.get("/api/notes/").json()["results"]])
        self.assertIsNotNone(SecretCard.objects.get(note_id=note["id"]).blob)
        LiveEvent.objects.all().delete()
        result = jobs.run()
        self.assertEqual(result.wiped, 1)
        card = SecretCard.objects.get(note_id=note["id"])
        self.assertIsNone(card.blob)
        self.assertIsNotNone(card.wiped_at)
        self.assertIsNotNone(self.note(note["id"]).deleted_at)
        removed = self.live_rows(type="note.removed")
        self.assertTrue(removed)
        self.assertTrue(all(r.data.get("reason") == "expired" for r in removed))
        self.assertEqual(jobs.run().wiped, 0)  # idempotent
        self.assertIn("wiped", result.summary())

    def test_view_once_goes_ten_minutes_after_someone_else_looks(self) -> None:
        note = self.secret(share={"mode": "team"}, secret={"type": "password", "fields": {"password": PLANTED},
                                                           "after_view": True})
        self.reveal(self.owner, note["id"])  # the creator looking does not start the clock
        self.assertIsNone(SecretCard.objects.get(note_id=note["id"]).first_view_at)
        LiveEvent.objects.all().delete()
        self.assertEqual(self.reveal(self.device, note["id"]).status_code, 200)
        self.assertIsNotNone(SecretCard.objects.get(note_id=note["id"]).first_view_at)
        announced = len(self.live_rows(type="note.upsert"))
        self.assertGreaterEqual(announced, 1)
        self.reveal(self.device, note["id"])
        self.assertEqual(len(self.live_rows(type="note.upsert")), announced)  # only the first view announces it
        self.assertEqual(jobs.run().wiped, 0)
        self.assertEqual(jobs.run(timezone.now() + timedelta(minutes=11)).wiped, 1)
        self.assertIsNone(SecretCard.objects.get(note_id=note["id"]).blob)

    def test_log_creator_sees_all_others_their_own_and_after_delete(self) -> None:
        note = self.secret(share={"mode": "team"})
        self.reveal(self.owner, note["id"])
        self.reveal(self.device, note["id"])
        self.reveal(self.priya_client, note["id"], unlock="biometric")
        log = self.owner.get(f"/api/notes/{note['id']}/secret/log/")
        self.assertEqual(log["Cache-Control"], "no-store")
        self.assertEqual(len(log.json()), 3)
        mine = self.priya_client.get(f"/api/notes/{note['id']}/secret/log/").json()
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["by"]["member_id"], self.priya.pk)
        self.assertNotIn(PLANTED, json.dumps(log.json()))
        self.assertEqual(self.owner.delete(f"/api/notes/{note['id']}/").status_code, 204)
        self.assertEqual(len(self.owner.get(f"/api/notes/{note['id']}/secret/log/").json()), 3)
        self.assertEqual(self.priya_client.get(f"/api/notes/{note['id']}/secret/log/").status_code, 404)
        self.assertIsNone(SecretCard.objects.get(note_id=note["id"]).blob)
        # 89 days later the creator still reads it; past 90 days the job drops the tombstone and its rows.
        Note.objects.filter(pk=note["id"]).update(deleted_at=timezone.now() - timedelta(days=89))
        jobs.run()
        self.assertEqual(len(self.owner.get(f"/api/notes/{note['id']}/secret/log/").json()), 3)
        Note.objects.filter(pk=note["id"]).update(deleted_at=timezone.now() - timedelta(days=91))
        result = jobs.run()
        self.assertEqual((result.tombstones, result.reveals), (1, 3))
        self.assertFalse(Note.objects.filter(pk=note["id"]).exists())
        self.assertFalse(SecretReveal.objects.exists())

    def test_jobs_prune_old_removals_and_year_old_reveals(self) -> None:
        note = self.make(self.owner, title="t", share={"mode": "team"})
        self.owner.patch(f"/api/notes/{note['id']}/", {"share": {"mode": "private"}}, format="json")
        self.assertTrue(NoteRemoval.objects.exists())
        NoteRemoval.objects.update(at=timezone.now() - timedelta(days=91))
        card = self.secret()
        self.reveal(self.owner, card["id"])
        SecretReveal.objects.update(at=timezone.now() - timedelta(days=366))
        result = jobs.run()
        self.assertEqual((result.removals, result.reveals), (2, 1))  # Karan and Priya each lost it
        self.assertFalse(NoteRemoval.objects.exists())

    def test_run_jobs_lists_the_notes_job(self) -> None:
        from z_main.management.commands.run_jobs import JOBS

        self.assertIn(("notes clean-up", jobs.run), JOBS)

    # --- secrets off ---------------------------------------------------------------------------------------------

    def test_missing_keys_file_answers_503(self) -> None:
        note = self.secret()
        with override_settings(ZINWE_SECRET_KEKS_FILE=self.keys_dir + "/missing.json"):
            crypto.reset()
            create = self.owner.post("/api/notes/", {"kind": "secret", "title": "x", "secret": {
                "type": "password", "fields": {"password": PLANTED}}}, format="json")
            self.assertEqual(create.status_code, 503)
            self.assertEqual(create.json()["code"], "secrets_off")
            self.assertEqual(self.reveal(self.owner, note["id"]).status_code, 503)
            self.assertEqual(self.owner.get(f"/api/notes/{note['id']}/").status_code, 200)  # the rest still works
        crypto.reset()
        self.assertEqual(self.reveal(self.owner, note["id"]).status_code, 200)
        self.assertEqual(Note.objects.filter(kind="secret").count(), 1)
        self.assertFalse(SecretReveal.objects.filter(note_id=note["id"]).count() != 1)


class PlantedValueSweepTests(NotesCase):
    """S3: a planted value goes through every path (create, change, reveal, failures, delete, expiry) and is then
    looked for everywhere it must never be."""

    def test_planted_value_is_nowhere(self) -> None:
        capture = _Capture()
        # Every logger, not just the root: Django's own loggers (django.request ...) do not always propagate.
        loggers = [logging.getLogger()] + [logging.getLogger(name) for name in list(logging.root.manager.loggerDict)]
        levels = [lg.level for lg in loggers]
        for lg in loggers:
            lg.addHandler(capture)
            lg.setLevel(logging.DEBUG)
        bodies: list[str] = []
        try:
            with CaptureQueriesContext(connection) as queries:
                note = self.secret(share={"mode": "team"})
                bodies.append(json.dumps(note))
                for client in (self.owner, self.member, self.device, self.priya_client):
                    bodies.append(client.get("/api/notes/").content.decode())
                    bodies.append(client.get(f"/api/notes/{note['id']}/").content.decode())
                    bodies.append(client.get(f"/api/notes/?q={PLANTED[:6]}").content.decode())
                put = self.owner.put(f"/api/notes/{note['id']}/secret/", {"fields": {"notes": PLANTED + " 2"}},
                                     format="json")
                bodies.append(put.content.decode())
                bodies.append(self.owner.post("/api/notes/", {"kind": "secret", "title": "bad", "secret": {
                    "type": "password", "fields": {"password": PLANTED, "cvv": "123"}}},
                    format="json").content.decode())
                bodies.append(self.owner.put(f"/api/notes/{note['id']}/secret/", {"fields": {"pin": PLANTED}},
                                             format="json").content.decode())
                ok = self.device.post(
                    f"/api/notes/{note['id']}/secret/reveal/", {"purpose": "show"}, format="json")
                self.assertIn(PLANTED, ok.content.decode())  # the one place it may be: the reveal answer
                with mock.patch.object(SecretReveal.objects, "create", side_effect=RuntimeError("x")):
                    bodies.append(self.owner.post(f"/api/notes/{note['id']}/secret/reveal/", {"purpose": "copy"},
                                                  format="json").content.decode())
                # Unhandled failures inside decrypt and seal: a 500 whose logged traceback must not carry values.
                crashing = self.client_for("owner")
                crashing.raise_request_exception = False
                with mock.patch.object(crypto, "_open_bytes", side_effect=ValueError("boom")):
                    bodies.append(crashing.post(f"/api/notes/{note['id']}/secret/reveal/", {"purpose": "show"},
                                                format="json").content.decode())
                with mock.patch.object(crypto, "_seal_bytes", side_effect=ValueError("boom")):
                    bodies.append(crashing.post("/api/notes/", {"kind": "secret", "title": "y", "secret": {
                        "type": "password", "fields": {"password": PLANTED}}}, format="json").content.decode())
                with mock.patch("z_notes.events.note_upsert", side_effect=RuntimeError("live down")):
                    crashed = crashing.post("/api/notes/", {"kind": "secret", "title": "z", "secret": {
                        "type": "password", "fields": {"password": PLANTED}}}, format="json")
                self.assertEqual(crashed.status_code, 500)  # a real traceback in the log, values hidden
                bodies.append(crashed.content.decode())
                cache.clear()
                for _ in range(11):
                    last = self.owner.post(f"/api/notes/{note['id']}/secret/reveal/", {"purpose": "show"},
                                           format="json")
                self.assertEqual(last.status_code, 429)
                bodies.append(last.content.decode())
                bodies.append(self.owner.get(f"/api/notes/{note['id']}/secret/log/").content.decode())
                expiring = self.secret(share={"mode": "team"}, title="Short one",
                                       secret={"type": "key", "fields": {"key": PLANTED}, "expires": "1h"})
                jobs.run(timezone.now() + timedelta(hours=2))
                self.assertIsNone(SecretCard.objects.get(note_id=expiring["id"]).blob)
                self.owner.delete(f"/api/notes/{note['id']}/")
        finally:
            for lg, level in zip(loggers, levels):
                lg.removeHandler(capture)
                lg.setLevel(level)

        self.assertTrue(capture.lines, "nothing was logged: the sweep would prove nothing")
        self.assertTrue(any("Service Unavailable" in line for line in capture.lines))
        self.assertTrue(any("Internal Server Error" in line and "Traceback" in line for line in capture.lines))
        for line in capture.lines:
            self.assertNotIn(PLANTED, line)
        for body in bodies:
            self.assertNotIn(PLANTED, body)
        for q in queries.captured_queries:
            self.assertNotIn(PLANTED, q["sql"])
        for message in mail.outbox:
            self.assertNotIn(PLANTED, message.subject + message.body + json.dumps(
                [str(a) for a in message.alternatives]))
        self.assertTrue(LiveEvent.objects.exists())
        # Every row of every table, the encrypted blobs included (they hold only ciphertext).
        for model in apps.get_models():
            if not model._meta.managed or model._meta.proxy:
                continue
            dump = serializers.serialize("json", model._default_manager.all())
            self.assertNotIn(PLANTED, dump, model._meta.label)
            self.assertNotIn(PLANTED[:9], dump, model._meta.label)
        for model in (Note, SecretCard, SecretReveal, CompanyKey):
            self.assertNotIn(model, admin.site._registry)
        for card in SecretCard.objects.exclude(blob=None):
            self.assertNotIn(PLANTED.encode(), bytes(card.blob))
        self.assertNotIn(PLANTED, repr(crypto.keyring()))
