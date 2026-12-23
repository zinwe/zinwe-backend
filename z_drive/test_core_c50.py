"""
Core C50 (2026-12-23, DECISIONS L82): every answer the row adds, pinned in one place with its exact wire shape.

1. `/relay/drive/` past 4 parallel Drive downloads per ticket or 100 per company (env `ZINWE_RELAY_DRIVE_PER_TICKET`
   / `ZINWE_RELAY_DRIVE_PER_COMPANY`): 429 `{"code": "relay_busy", "detail"}` with `Retry-After: 30`.
2. The relay answers 410 only when the broker answers 410 to `report: "missing"`; otherwise 502 with the "couldn't
   reach Google Drive" words.
3. The relay-only broker reply `/api/internal/drive/open/` carries `owner_id`; no client answer ever does.
4. Storage "Trash in Drive": 409 `not_ours` (a Picker import, a file Zinwe did not upload) and 409 `drive_file_shared`
   (another family uses that Drive id), each with its sentence; nothing changes.
5. Bulk move-to-Drive counts only files it really queued; a file already requested is left out with no `skipped` row.
6. Note files (v1.9) follow the team-chat files rule: no `team_chat` on the plan -> 403 `plan_feature`; the owner's
   "allow files" off -> the sharing-off 403. Same on the member routes of Z3b (F2) and on the notes files route.
Fakes only: the relay talks to a scripted broker / Google, Django to FakeGoogle.
"""
from __future__ import annotations

import asyncio
import os
import unittest
from typing import Any
from unittest import mock

from django.core.cache import cache
from django.test import override_settings

from z_chat import files
from z_chat.models import ChatFile, ChatSettings
from z_relay import tickets
from z_relay.app import Relay
from z_relay.drive import BrokerAnswer
from z_relay.test_relay import Call
from z_relay.test_relay_drive import DATA, FILE_ID, FakeDrive, FakeMedia, drive_ticket

from .storage import DRIVE_FILE_SHARED, NOT_OURS
from .test_review_wave12 import KEY, OPEN
from .test_storage import BULK, IMPORT, _StorageCase
from .test_uploads import DEVICE, MEMBER, OWNER

BUSY = {"code": "relay_busy", "detail": "Too many downloads at once. Try again in a minute."}
GOOGLE_DOWN = {"detail": "We couldn't reach Google Drive. Try again in a minute."}


# --- 1, 2: the relay ----------------------------------------------------------------------------------------------


class RelayAnswersTests(unittest.IsolatedAsyncioTestCase):
    def relay(self, **kw: Any) -> tuple[Relay, FakeDrive]:
        fake = FakeDrive()
        kw.setdefault("wait_seconds", 2)
        kw.setdefault("sender_timeout", 2)
        return Relay(drive_client=fake, **kw), fake

    async def get(self, relay: Relay, ticket: str) -> Call:
        return await Call(relay, "GET", f"/relay/drive/{FILE_ID}", ticket).result()

    async def hold(self, relay: Relay, ticket: str) -> Call:
        call = Call(relay, "GET", f"/relay/drive/{FILE_ID}", ticket)
        call.gate = asyncio.Event()
        await call.started.wait()
        return call

    def test_the_caps_default_to_4_and_100_and_follow_the_env(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ZINWE_RELAY_DRIVE_PER_TICKET", None)
            os.environ.pop("ZINWE_RELAY_DRIVE_PER_COMPANY", None)
            relay = Relay(drive_client=FakeDrive())
            self.assertEqual((relay.drive_per_ticket, relay.drive_per_company), (4, 100))
        with mock.patch.dict(os.environ, {"ZINWE_RELAY_DRIVE_PER_TICKET": "2", "ZINWE_RELAY_DRIVE_PER_COMPANY": "9"}):
            relay = Relay(drive_client=FakeDrive())
            self.assertEqual((relay.drive_per_ticket, relay.drive_per_company), (2, 9))

    async def test_past_the_ticket_cap_is_429_relay_busy_with_retry_after_30(self) -> None:
        relay, fake = self.relay(drive_per_ticket=2)
        ticket = drive_ticket()
        fake.media_answers = [FakeMedia(200, DATA, chunk=64 * 1024) for _ in range(2)]
        held = [await self.hold(relay, ticket) for _ in range(2)]
        r = await self.get(relay, ticket)
        self.assertEqual((r.status, r.headers.get("retry-after"), r.json()), (429, "30", BUSY))
        for call in held:
            call.gate.set()
            await call.result()

    async def test_past_the_company_cap_is_the_same_answer(self) -> None:
        relay, fake = self.relay(drive_per_company=1)
        fake.media_answers = [FakeMedia(200, DATA, chunk=64 * 1024)]
        first = await self.hold(relay, drive_ticket())
        r = await self.get(relay, drive_ticket(inline_type="application/pdf"))  # another ticket, same company
        self.assertEqual((r.status, r.headers.get("retry-after"), r.json()), (429, "30", BUSY))
        first.gate.set()
        await first.result()

    async def test_410_only_when_the_broker_says_410(self) -> None:
        relay, fake = self.relay()
        fake.media_answers = [FakeMedia(404)]
        fake.report_answer = BrokerAnswer(410, {"detail": "This file is no longer in Google Drive."})
        self.assertEqual((await self.get(relay, drive_ticket())).status, 410)
        for answer in (BrokerAnswer(200, {"missing": False}), BrokerAnswer(503, {}), BrokerAnswer(404, {})):
            relay, fake = self.relay()
            fake.media_answers = [FakeMedia(404)]
            fake.report_answer = answer
            r = await self.get(relay, drive_ticket())
            self.assertEqual((r.status, r.json()), (502, GOOGLE_DOWN), answer.status)


# --- 3-6: Django ----------------------------------------------------------------------------------------------------


@override_settings(ZINWE_INTERNAL_KEY=KEY)
class BrokerOwnerIdTests(_StorageCase):
    def test_the_broker_names_the_owner_and_no_client_answer_does(self) -> None:
        body = self.ready_on_group()
        ticket = tickets.make_drive(body["id"], body["size"], "x.pdf")
        r = self.client.post(OPEN, {"file_id": body["id"], "ticket": ticket}, content_type="application/json",
                             HTTP_X_ZINWE_INTERNAL=KEY)
        self.assertEqual((r.status_code, r.json()["owner_id"]), (200, self.owner.pk))
        for client, path in ((self.o, f"{OWNER}{body['id']}/"), (self.d, f"{DEVICE}{body['id']}/"),
                             (self.m, f"{MEMBER}{body['id']}/")):
            answer = client.get(path)
            self.assertEqual(answer.status_code, 200, path)
            self.assertNotIn("owner_id", answer.json(), path)
        self.assertNotIn("owner_id", self.o.post(f"{OWNER}{body['id']}/ticket/").json())


class TrashAnswersTests(_StorageCase):
    def picked(self, drive_id: str | None = None) -> str:
        drive_id = drive_id or f"1Picked{len(self.g.files):06d}xyz"
        self.g.files.setdefault(drive_id, {"id": drive_id, "name": "Brief.pdf", "mimeType": "application/pdf",
                                           "size": "2048", "trashed": False, "md5Checksum": "a" * 32,
                                           "owner_sub": self.g.sub})
        return drive_id

    def imported(self, group: Any, drive_id: str) -> str:
        r = self.o.post(IMPORT, {"drive_file_ids": [drive_id], "target": {"kind": "group", "id": group.pk}},
                        format="json")
        self.assertEqual(r.status_code, 201, r.content)
        file_id = r.json()[0]["id"]
        r = self.o.post(f"/api/chat/groups/{group.pk}/messages/", {"body": "", "file_id": file_id}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return file_id

    def trash(self, file_id: str) -> Any:
        return self.o.post(f"/api/storage/files/{file_id}/trash-in-drive/")

    def test_not_ours_and_drive_file_shared(self) -> None:
        imported = self.imported(self.group, self.picked())
        r = self.trash(imported)
        self.assertEqual((r.status_code, r.json()), (409, {"code": "not_ours", "detail": NOT_OURS}))
        self.assertEqual(NOT_OURS, "Zinwe didn't put this file in your Google Drive, so it stays there. Stop sharing "
                                   "it instead.")
        ours = self.ready_on_group()
        again = self.imported(self.ops, self.picked(self.row(ours["id"]).drive_file_id))
        for pk in (ours["id"], again):
            r = self.trash(pk)
            self.assertEqual((r.status_code, r.json()),
                             (409, {"code": "drive_file_shared", "detail": DRIVE_FILE_SHARED}))
        self.assertEqual(DRIVE_FILE_SHARED,
                         "Another file in Zinwe uses this Google Drive file. Stop sharing it instead.")
        self.assertEqual(self.g.trashed, [])
        for pk in (imported, ours["id"], again):
            self.assertIsNone(self.row(pk).stopped_at)  # nothing changes: Stop is the way


class BulkMoveCountTests(_StorageCase):
    def test_only_files_really_queued_are_counted(self) -> None:
        first = self.pc_on_group(name="a.pdf")
        r = self.o.post(BULK, {"ids": [first]}, format="json")
        self.assertEqual((r.status_code, r.json()), (200, {"requested": 1, "skipped": []}))
        second = self.pc_on_group(name="b.pdf")
        self.clear_events()
        r = self.o.post(BULK, {"ids": [first, second]}, format="json")
        self.assertEqual((r.status_code, r.json()), (200, {"requested": 1, "skipped": []}))  # `first` left out
        self.assertEqual(len(self.events("file.drive_job")), 1)
        self.assertEqual((self.row(first).drive_state, self.row(second).drive_state), ("requested", "requested"))


class NoteFilesPlanGateTests(_StorageCase):
    """C50 last sentence (L82 be-notes (1), option b)."""

    def setUp(self) -> None:
        super().setUp()
        note = self.m.post("/api/notes/", {"kind": "text", "title": "Site visit",
                                           "share": {"mode": "team", "can_edit": True}}, format="json")
        self.assertEqual(note.status_code, 201, note.content)
        self.note_id = note.json()["id"]
        self.target = {"kind": "note", "id": self.note_id}
        self.drive_file = self.ready_on_group()  # a ready Drive file Karan may open (he is in Design)

    def drop_team_chat(self) -> None:
        from z_auth.models import Plan

        plan = Plan.objects.get(code="businesses")
        plan.modules = [m for m in plan.modules if m != "team_chat"]
        plan.save(update_fields=["modules"])
        cache.clear()

    def calls(self) -> list[tuple[str, Any]]:
        return [
            ("member F2", lambda: self.reg(self.m, MEMBER, self.target)),
            ("owner register", lambda: self.reg(self.o, OWNER, self.target)),
            ("PC register", lambda: self.reg(self.d, DEVICE, self.target, local_ref="C:\\plan.pdf")),
            ("notes files, file_ref", lambda: self.m.post(f"/api/notes/{self.note_id}/files/",
                                                          {"file_ref": self.drive_file["id"]}, format="json")),
            ("drawing PNG", lambda: self.m.put(f"/api/notes/{self.note_id}/ink/", {
                "w": 10, "h": 10, "strokes": [], "thumb_b64": "/9j/4AAQ" + "A" * 40,
                "png_file_id": "7f0c1d2e-0000-4000-8000-000000000000"}, format="json")),
        ]

    def test_no_team_chat_is_plan_feature(self) -> None:
        self.drop_team_chat()
        for name, call in self.calls():
            with self.subTest(name):
                r = call()
                self.assertEqual((r.status_code, r.json().get("code")), (403, "plan_feature"), r.content)
        self.assertFalse(ChatFile.objects.filter(target_kind="note").exists())
        self.assertEqual(self.o.get(f"/api/notes/{self.note_id}/").status_code, 200)  # notes stay on every plan

    def test_allow_files_off_is_the_sharing_off_403(self) -> None:
        ChatSettings.objects.update_or_create(owner=self.owner, defaults={"allow_files": False})
        for name, call in self.calls():
            with self.subTest(name):
                r = call()
                self.assertEqual((r.status_code, r.json()), (403, {"detail": files.SHARING_OFF}), r.content)
        self.assertEqual(self.o.get(f"/api/notes/{self.note_id}/").json()["files"], [])
