"""
core C48(a) (DECISIONS L76(2)): `POST /api/drive/connect/peek/ {pending}` -> `{google_email}` of a parked grant this
owner started; consumes nothing; 404 `not_your_pending` for anything else (the same answer every time).
"""
from __future__ import annotations

import json
from datetime import timedelta

from django.utils import timezone

from ._testing import DriveCase
from .models import DriveGrant


class PeekTests(DriveCase):
    def test_peek_shows_the_account_and_consumes_nothing(self) -> None:
        pending = self.pending()
        r = self.owner_api().post("/api/drive/connect/peek/", {"pending": pending}, format="json")
        self.assertEqual((r.status_code, r.json()), (200, {"google_email": "ananya@kitecrest.in"}))
        self.assertEqual(self.owner_api().post("/api/drive/connect/peek/", {"pending": pending},
                                               format="json").status_code, 200)
        self.assertNotIn("revoke", self.g.names())
        self.assertEqual(self.finish(pending).status_code, 200)  # still finishable
        r = self.owner_api().post("/api/drive/connect/peek/", {"pending": pending}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (404, "not_your_pending"))  # finished now

    def test_peek_refuses_anything_else_the_same_way(self) -> None:
        pending = self.pending()
        other = self.api(self.other.owner_token)
        answers = [other.post("/api/drive/connect/peek/", {"pending": pending}, format="json"),
                   self.owner_api().post("/api/drive/connect/peek/", {"pending": "nope"}, format="json"),
                   self.owner_api().post("/api/drive/connect/peek/", {}, format="json")]
        for r in answers:
            self.assertEqual((r.status_code, r.json()["code"]), (404, "not_your_pending"))
        self.assertEqual(len({json.dumps(r.json()) for r in answers}), 1)
        DriveGrant.objects.update(pending_expires_at=timezone.now() - timedelta(seconds=1))
        r = self.owner_api().post("/api/drive/connect/peek/", {"pending": pending}, format="json")
        self.assertEqual(r.status_code, 404)

    def test_only_the_owners_token(self) -> None:
        for token, kind in ((self.c.member_token, "Member"), (self.c.device_token, "Device")):
            r = self.api(token, kind).post("/api/drive/connect/peek/", {"pending": "x"}, format="json")
            self.assertIn(r.status_code, (401, 403))
