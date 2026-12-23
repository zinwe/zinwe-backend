"""
Z4b, Django side (FILE-04; spec v18 §3.7.3, §3.14): the relay's loopback broker `POST /api/internal/drive/open/`.

- the internal key, compared in constant time; no key configured = every call refused; no credential is ever read
  (an owner or member token does not help), never `REMOTE_ADDR`, never the version gate;
- the ticket (scope `drive`, its file id) AND the file are checked again at download time: a file stopped after the
  ticket was made fails;
- the answer (token + Drive id, never cached), `force_refresh`, the Drive refusals;
- `report: "missing"`: confirmed with Google, then `drive_state = missing` + G3 → 410;
- bytes per company per day with one alert line; the token never reaches a log.
"""
from __future__ import annotations

import logging
from typing import Any

from django.core.cache import cache
from django.test import override_settings

from z_chat import files
from z_relay import tickets

from .google import GoogleError
from .internal import count_bytes
from .models import DriveConnection
from .test_uploads import OWNER, _Case

OPEN = "/api/internal/drive/open/"
KEY = "test-internal-key-0123456789abcdef"


@override_settings(ZINWE_INTERNAL_KEY=KEY)
class BrokerTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.file = self.ready_owner_file()
        self.post_group(self.file["id"])
        self.ticket = tickets.make_drive(self.file["id"], self.file["size"], self.file["name"], "Ananya",
                                         "application/pdf")

    def call(self, body: dict[str, Any] | None = None, key: str | None = KEY, **extra: Any) -> Any:
        headers = {"HTTP_X_ZINWE_INTERNAL": key} if key is not None else {}
        payload = {"file_id": self.file["id"], "ticket": self.ticket} if body is None else body
        return self.client.post(OPEN, payload, content_type="application/json", **headers, **extra)

    def test_the_answer(self) -> None:
        r = self.call({"file_id": self.file["id"], "ticket": self.ticket, "length": 81234})
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        row = self.row(self.file["id"])
        self.assertEqual(set(body), {"access_token", "drive_file_id", "size", "name", "inline_type", "first_name",
                                     "owner_id"})
        self.assertEqual(body["owner_id"], self.owner.pk)  # the relay's per-company cap key
        self.assertTrue(body["access_token"].startswith("ya29."))
        self.assertEqual((body["drive_file_id"], body["size"], body["name"]), (row.drive_file_id, 81234,
                                                                              "invoice-1142.pdf"))
        self.assertEqual(body["inline_type"], "application/pdf")
        self.assertEqual(r["Cache-Control"], "no-store")
        # force_refresh asks Google for a fresh token.
        refreshes = self.g.names().count("refresh")
        r2 = self.call({"file_id": self.file["id"], "ticket": self.ticket, "force_refresh": True})
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(self.g.names().count("refresh"), refreshes + 1)
        self.assertNotEqual(r2.json()["access_token"], body["access_token"])

    def test_the_key(self) -> None:
        self.assertEqual(self.call(key=None).status_code, 403)
        self.assertEqual(self.call(key="wrong").status_code, 403)
        self.assertEqual(self.call(key="").status_code, 403)
        with override_settings(ZINWE_INTERNAL_KEY=""):
            self.assertEqual(self.call(key="").status_code, 403)   # no key configured: nobody gets in
            self.assertEqual(self.call(key=KEY).status_code, 403)
        # A credential never stands in for the key, and the answer never leaks the reason.
        for auth in (f"Token {self.c.owner_token}", f"Member {self.c.member_token}", f"Device {self.c.device_token}"):
            r = self.call(key=None, HTTP_AUTHORIZATION=auth)
            self.assertEqual((r.status_code, r.json()), (403, {"detail": "Forbidden."}), auth)
        # No reliance on where the call comes from.
        self.assertEqual(self.call(key=None, REMOTE_ADDR="127.0.0.1").status_code, 403)

    def test_the_ticket_is_checked_again(self) -> None:
        get_ticket = tickets.make_get(self.file["id"], 81234, "x.pdf", "d1")
        self.assertEqual(self.call({"file_id": self.file["id"], "ticket": get_ticket}).status_code, 403)
        other = tickets.make_drive("00000000-0000-0000-0000-000000000001", 1, "x")
        self.assertEqual(self.call({"file_id": self.file["id"], "ticket": other}).status_code, 403)
        self.assertEqual(self.call({"file_id": "nope", "ticket": self.ticket}).status_code, 403)
        self.assertEqual(self.call({"file_id": self.file["id"], "ticket": 7}).status_code, 403)
        self.assertEqual(self.call({"file_id": self.file["id"], "ticket": self.ticket + "x"}).status_code, 403)

    def test_a_file_stopped_after_the_ticket_fails(self) -> None:
        files.stop(self.row(self.file["id"]))
        r = self.call()
        self.assertEqual(r.status_code, 410)
        self.assertNotIn("access_token", r.json())

    def test_drive_refusals(self) -> None:
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        r = self.call()
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_disconnected"))
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.CONNECTED)
        self.g.refresh_errors.append(GoogleError("invalid_grant", 400))
        r = self.call({"file_id": self.file["id"], "ticket": self.ticket, "force_refresh": True})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_broken"))
        self.assertEqual(DriveConnection.objects.get(owner=self.owner).state, DriveConnection.State.BROKEN)
        r = self.call()  # broken now: the next download is refused before Google is asked
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_disconnected"))

    def test_a_not_ready_file(self) -> None:
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.CONNECTED)
        uploading = self.owner_file()
        self.post_group_pending(uploading["id"])
        t = tickets.make_drive(uploading["id"], 81234, "x.pdf")
        r = self.call({"file_id": uploading["id"], "ticket": t})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_not_ready"))

    def post_group_pending(self, file_id: str) -> None:
        """An owner-browser file may sit on a line while it uploads (a holder serves it meanwhile)."""
        from z_chat.models import ChatFile

        ChatFile.objects.filter(pk=file_id).update(holder=f"b{self.owner.pk}.br-7f3a9c21e5")
        self.assertEqual(self.post_group(file_id).status_code, 201)

    def test_report_missing(self) -> None:
        row = self.row(self.file["id"])
        # Still in Drive: nothing changes.
        r = self.call({"file_id": self.file["id"], "ticket": self.ticket, "report": "missing"})
        self.assertEqual((r.status_code, r.json()), (200, {"missing": False}))
        self.assertEqual(self.row(self.file["id"]).drive_state, "ready")
        # Google can't be asked: not confirmed, nothing changes.
        self.g.get_error = GoogleError("server_error", 503)
        r = self.call({"file_id": self.file["id"], "ticket": self.ticket, "report": "missing"})
        self.assertEqual((r.status_code, r.json()), (200, {"missing": False}))
        # Gone from Drive: missing (shown as gone), G3 to the line's audience, 410.
        del self.g.files[row.drive_file_id]
        self.clear_events()
        r = self.call({"file_id": self.file["id"], "ticket": self.ticket, "report": "missing"})
        self.assertEqual((r.status_code, r.json()["detail"]), (410, "This file isn't in Google Drive any more."))
        f = self.row(self.file["id"])
        self.assertEqual((f.drive_state, files.state(f)), ("missing", "gone"))
        self.assertIsNotNone(f.state_at)
        edited = self.events("chat.message.edited")
        self.assertTrue(edited)
        self.assertEqual({e.data["line"]["file"]["state"] for e in edited}, {"gone"})
        self.assertEqual(self.call().status_code, 410)  # and it stays shut
        self.assertEqual(self.o.post(f"{OWNER}{self.file['id']}/ticket/").status_code, 410)

    def test_a_trashed_file_is_missing_too(self) -> None:
        self.g.files[self.row(self.file["id"]).drive_file_id]["trashed"] = True
        r = self.call({"file_id": self.file["id"], "ticket": self.ticket, "report": "missing"})
        self.assertEqual(r.status_code, 410)

    def test_the_token_never_reaches_a_log(self) -> None:
        with self.assertLogs("zinwe", level="DEBUG") as logs:
            logging.getLogger("zinwe.drive").debug("marker")
            r = self.call()
            self.g.files.clear()
            self.call({"file_id": self.file["id"], "ticket": self.ticket, "report": "missing"})
        token = r.json()["access_token"]
        self.assertTrue(any("marker" in line for line in logs.output))
        self.assertFalse(any(token in line or "ya29." in line for line in logs.output), logs.output)


class ByteCountTests(_Case):
    def test_bytes_per_company_per_day_with_one_alert_line(self) -> None:
        cache.clear()
        with override_settings(ZINWE_DRIVE_RELAY_ALERT_BYTES=1000), self.assertLogs("zinwe.drive", "WARNING") as logs:
            self.assertEqual(count_bytes(self.owner.pk, 600), 600)
            self.assertEqual(count_bytes(self.owner.pk, 600), 1200)   # crosses the alert: one line
            self.assertEqual(count_bytes(self.owner.pk, 600), 1800)   # already over: no new line
            self.assertEqual(count_bytes(self.other.owner.pk, 10), 10)
        self.assertEqual(len(logs.output), 1)
        self.assertIn(f"owner {self.owner.pk}", logs.output[0])
        self.assertEqual(count_bytes(self.owner.pk, "x"), 0)
        self.assertEqual(count_bytes(self.owner.pk, -5), 0)
