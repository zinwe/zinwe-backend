"""
Wave-12 review fixes for be-drive Z4b-Z9 (FILE-04, FILE-03, CHAT-05):

- the broker's `report: "missing"`: a rate-limit 403 (or any 403 that doesn't mean "no access") is never proof the
  file is gone; a confirmed loss marks EVERY row on that Drive id (original + copies), so Storage, search and
  `file_ref` agree (findings 1, 2, 10);
- bulk move-to-Drive counts only files it really asked for (finding 4);
- a copy whose original the owner can't see is its own Storage row, and the owner's Stop on it stops only that copy
  (finding 5);
- trash in Drive only trashes Zinwe's own upload of this family: an imported Picker file -> 409 `not_ours`, a Drive id
  another family uses -> 409 `drive_file_shared` (finding 8);
- `file_ref` never copies an unattached registration (finding 11);
- the owner's search and drive-jobs routes take the owner's Token only: never a cookie, never staff (findings 6, 13).
"""
from __future__ import annotations

import uuid
from typing import Any

from django.contrib.auth import get_user_model
from django.test import override_settings
from rest_framework.authtoken.models import Token

from z_chat.models import ChatFile
from z_relay import tickets

from .google import GoogleError
from .internal import confirmed_gone
from .test_storage import BULK, IMPORT, LIST, SUMMARY, _StorageCase
from .test_uploads import OWNER

OPEN = "/api/internal/drive/open/"
KEY = "test-internal-key-0123456789abcdef"


def ref_line(case: Any, group: Any, ref: str) -> Any:
    return case.o.post(f"/api/chat/groups/{group.pk}/messages/", {"body": "", "file_ref": ref}, format="json")


@override_settings(ZINWE_INTERNAL_KEY=KEY)
class MissingReportTests(_StorageCase):
    def report(self, file_id: str, size: int) -> Any:
        ticket = tickets.make_drive(file_id, size, "x.pdf")
        return self.client.post(OPEN, {"file_id": file_id, "ticket": ticket, "report": "missing"},
                                content_type="application/json", HTTP_X_ZINWE_INTERNAL=KEY)

    def test_only_no_access_reasons_count_as_gone(self) -> None:
        self.assertTrue(confirmed_gone(GoogleError("not_found", 404)))
        self.assertTrue(confirmed_gone(GoogleError("forbidden", 403, "insufficientFilePermissions")))
        self.assertTrue(confirmed_gone(GoogleError("forbidden", 403, "appNotAuthorizedToFile")))
        for reason in ("userRateLimitExceeded", "rateLimitExceeded", "dailyLimitExceeded", "quotaExceeded", ""):
            self.assertFalse(confirmed_gone(GoogleError("forbidden", 403, reason)), reason)
        self.assertFalse(confirmed_gone(GoogleError("server_error", 503)))

    def test_a_rate_limited_check_never_marks_a_file_missing(self) -> None:
        design = self.ready_on_group()
        for reason in ("userRateLimitExceeded", "rateLimitExceeded", "somethingNew"):
            self.g.get_error = GoogleError("forbidden", 403, reason)
            r = self.report(design["id"], design["size"])
            self.assertEqual((r.status_code, r.json()), (200, {"missing": False}), reason)
            self.assertEqual(self.row(design["id"]).drive_state, "ready")
        # The file still opens: the broker answers a token for the next download.
        ticket = tickets.make_drive(design["id"], design["size"], "x.pdf")
        r = self.client.post(OPEN, {"file_id": design["id"], "ticket": ticket}, content_type="application/json",
                             HTTP_X_ZINWE_INTERNAL=KEY)
        self.assertEqual(r.status_code, 200)

    def test_a_no_access_403_is_missing(self) -> None:
        design = self.ready_on_group()
        self.g.get_error = GoogleError("forbidden", 403, "insufficientFilePermissions")
        self.assertEqual(self.report(design["id"], design["size"]).status_code, 410)
        self.assertEqual(self.row(design["id"]).drive_state, "missing")

    def test_every_row_on_the_drive_id_turns_gone(self) -> None:
        design = self.ready_on_group()
        r = ref_line(self, self.ops, design["id"])
        self.assertEqual(r.status_code, 201, r.content)
        copy = r.json()["file"]["id"]
        other = self.ready_on_group()  # another Drive file: untouched
        self.assertEqual(self.list()["results"][-1]["file"]["state"], "ok")
        del self.g.files[self.row(design["id"]).drive_file_id]
        self.clear_events()
        # The receiver downloaded the COPY; the original turns gone with it.
        self.assertEqual(self.report(copy, design["size"]).status_code, 410)
        for pk in (design["id"], copy):
            self.assertEqual(self.row(pk).drive_state, "missing", pk)
        self.assertEqual(self.row(other["id"]).drive_state, "ready")
        edited = {e.data["line"]["file"]["id"] for e in self.events("chat.message.edited")}
        self.assertEqual(edited, {design["id"], copy})  # G3 for each line
        # Storage: the row shows gone, and it no longer counts as a file that opens.
        rows = {row["file"]["id"]: row["file"]["state"] for row in self.list()["results"]}
        self.assertEqual(rows[design["id"]], "gone")
        self.assertEqual(self.listed(state="gone"), [design["id"]])
        summary = self.o.get(SUMMARY).json()
        self.assertEqual(summary["totals"]["files"], 1)
        # Owner search and file_ref stop offering it.
        found = [row["file"]["id"] for row in self.o.get(f"{OWNER}search/").json()["results"]]
        self.assertNotIn(design["id"], found)
        self.assertNotIn(copy, found)
        r = ref_line(self, self.group, design["id"])
        self.assertEqual((r.status_code, list(r.json())), (400, ["file_ref"]))


class BulkMoveTests(_StorageCase):
    def test_a_retry_reports_nothing_new(self) -> None:
        a = self.pc_on_group(name="a.pdf")
        self.clear_events()
        r = self.o.post(BULK, {"ids": [a]}, format="json")
        self.assertEqual(r.json(), {"requested": 1, "skipped": []})
        r = self.o.post(BULK, {"ids": [a]}, format="json")
        self.assertEqual((r.status_code, r.json()), (200, {"requested": 0, "skipped": []}))
        self.assertEqual(len(self.events("file.drive_job")), 1)  # no second job announced either
        self.assertEqual(self.row(a).drive_state, "requested")


class HiddenOriginalTests(_StorageCase):
    def copy_with_hidden_original(self) -> tuple[str, str]:
        """The owner posts a Drive file in Design and re-posts it in Ops; the Design line is older than the plan's
        chat history (chat_floor): the original is no longer owner-visible, the Ops copy still is."""
        from datetime import timedelta
        from unittest import mock

        from django.utils import timezone

        from z_chat.models import ChatMessage

        body = self.owner_file({"kind": "group", "id": self.group.pk})
        self.assertEqual(self.finish_upload(self.o, OWNER, body).status_code, 200)
        r = self.o.post(f"/api/chat/groups/{self.group.pk}/messages/", {"body": "", "file_id": body["id"]},
                        format="json")
        line_id = r.json()["id"]
        copy = ref_line(self, self.ops, body["id"]).json()["file"]["id"]
        now = timezone.now()
        ChatMessage.objects.filter(pk=line_id).update(created_at=now - timedelta(days=100))
        self.enterContext(mock.patch("z_chat.services.chat_floor", lambda *a, **k: now - timedelta(days=30)))
        return body["id"], copy

    def test_the_copy_is_its_own_row_and_agrees_with_search(self) -> None:
        root, copy = self.copy_with_hidden_original()
        self.assertEqual(self.listed(), [copy])
        row = self.list()["results"][0]
        self.assertEqual(row["place"], {"kind": "group", "id": self.ops.pk, "name": "Ops"})
        self.assertEqual(row["file"]["state"], "ok")
        self.assertEqual(self.listed(chat=f"g{self.ops.pk}"), [copy])
        self.assertEqual(self.o.get(SUMMARY).json()["totals"]["files"], 1)
        found = [r["file"]["id"] for r in self.o.get(f"{OWNER}search/").json()["results"]]
        self.assertEqual(found, [copy])  # the owner's search shows the same file
        # A copy whose original IS visible is still never its own row.
        visible = self.ready_on_group()
        other_copy = ref_line(self, self.ops, visible["id"]).json()["file"]["id"]
        self.assertNotIn(other_copy, self.listed())
        self.assertEqual(self.o.post(f"/api/storage/files/{other_copy}/stop/").status_code, 404)
        self.assertNotEqual(root, copy)

    def test_the_owners_stop_on_it_stops_only_that_copy(self) -> None:
        root, copy = self.copy_with_hidden_original()
        r = self.o.post(f"/api/storage/files/{copy}/stop/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.row(copy).stopped_by, "owner")
        self.assertIsNone(self.row(root).stopped_at)  # never the hidden original
        # Moving it is not a thing: it is already in Drive.
        r = self.o.post(f"/api/storage/files/{copy}/move-to-drive/")
        self.assertEqual(r.status_code, 409)


class NarrowTrashTests(_StorageCase):
    def test_a_copy_left_after_its_originals_line_was_deleted_can_still_be_trashed(self) -> None:
        # Deleting a line deletes its file row (files.drop); the copy becomes an original (reuse_of SET NULL) while
        # the Drive file still names the deleted row. Still Zinwe's own upload of this company: it may be trashed.
        body = self.owner_file({"kind": "group", "id": self.group.pk})
        self.assertEqual(self.finish_upload(self.o, OWNER, body).status_code, 200)
        line_id = self.o.post(f"/api/chat/groups/{self.group.pk}/messages/", {"body": "", "file_id": body["id"]},
                              format="json").json()["id"]
        copy = ref_line(self, self.ops, body["id"]).json()["file"]["id"]
        drive_id = self.row(copy).drive_file_id
        self.assertIn(self.o.delete(f"/api/chat/groups/{self.group.pk}/messages/{line_id}/").status_code, (200, 204))
        self.assertFalse(ChatFile.objects.filter(pk=body["id"]).exists())
        self.assertIsNone(self.row(copy).reuse_of_id)
        self.assertEqual(self.listed(), [copy])
        r = self.o.post(f"/api/storage/files/{copy}/trash-in-drive/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.g.trashed, [drive_id])
        # Another company's Zinwe upload (appProperties name another owner) is never ours.
        other = self.ready_on_group()
        self.g.files[self.row(other["id"]).drive_file_id]["appProperties"]["zinwe_owner"] = "999999"
        r = self.o.post(f"/api/storage/files/{other['id']}/trash-in-drive/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "not_ours"))
        # A live row of this company named by the Drive file but outside this family: never ours either.
        third = self.ready_on_group()
        self.g.files[self.row(third["id"]).drive_file_id]["appProperties"]["zinwe_file"] = copy
        r = self.o.post(f"/api/storage/files/{third['id']}/trash-in-drive/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "not_ours"))
        self.assertEqual(self.g.trashed, [drive_id])

    def picked(self, drive_id: str | None = None) -> str:
        drive_id = drive_id or f"1Picked{len(self.g.files):06d}xyz"
        self.g.files.setdefault(drive_id, {"id": drive_id, "name": "Brief.pdf", "mimeType": "application/pdf",
                                           "size": "2048", "trashed": False, "md5Checksum": "a" * 32,
                                           "owner_sub": self.g.sub})
        return drive_id

    def imported_on(self, group: Any, drive_id: str) -> str:
        target = {"kind": "group", "id": group.pk}
        r = self.o.post(IMPORT, {"drive_file_ids": [drive_id], "target": target}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        file_id = r.json()[0]["id"]
        r = self.o.post(f"/api/chat/groups/{group.pk}/messages/", {"body": "", "file_id": file_id}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return file_id

    def test_an_imported_file_is_never_trashed(self) -> None:
        file_id = self.imported_on(self.group, self.picked())
        r = self.o.post(f"/api/storage/files/{file_id}/trash-in-drive/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "not_ours"))
        self.assertEqual(self.g.trashed, [])
        self.assertNotIn("trash_file", self.g.names())
        self.assertIsNone(self.row(file_id).stopped_at)
        # Stop still works for it.
        self.assertEqual(self.o.post(f"/api/storage/files/{file_id}/stop/").status_code, 200)

    def test_a_drive_id_another_family_uses_is_never_trashed(self) -> None:
        design = self.ready_on_group()
        drive_id = self.row(design["id"]).drive_file_id
        imported = self.imported_on(self.ops, self.picked(drive_id))  # the owner picked Zinwe's own upload
        self.assertEqual(self.row(imported).drive_file_id, drive_id)
        for pk in (design["id"], imported):
            r = self.o.post(f"/api/storage/files/{pk}/trash-in-drive/")
            self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_file_shared"), pk)
            self.assertIsNone(self.row(pk).stopped_at)
        self.assertEqual(self.g.trashed, [])
        # Once the other family is stopped, Zinwe's own upload may go to the bin.
        self.assertEqual(self.o.post(f"/api/storage/files/{imported}/stop/").status_code, 200)
        r = self.o.post(f"/api/storage/files/{design['id']}/trash-in-drive/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.g.trashed, [drive_id])

    def test_a_check_that_fails_changes_nothing(self) -> None:
        design = self.ready_on_group()
        self.g.get_error = GoogleError("server_error", 503)
        r = self.o.post(f"/api/storage/files/{design['id']}/trash-in-drive/")
        self.assertEqual((r.status_code, r.json()["code"]), (503, "drive_unreachable"))
        self.assertIsNone(self.row(design["id"]).stopped_at)
        self.assertEqual(self.g.trashed, [])

    def test_a_file_already_in_the_bin_is_only_stopped(self) -> None:
        design = self.ready_on_group()
        self.g.files[self.row(design["id"]).drive_file_id]["trashed"] = True
        r = self.o.post(f"/api/storage/files/{design['id']}/trash-in-drive/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotIn("trash_file", self.g.names())
        self.assertIsNotNone(self.row(design["id"]).stopped_at)


class UnattachedRefTests(_StorageCase):
    def test_file_ref_never_copies_an_unattached_registration(self) -> None:
        body = self.owner_file({"kind": "group", "id": self.ops.pk})
        self.assertEqual(self.finish_upload(self.o, OWNER, body).status_code, 200)
        row = self.row(body["id"])
        self.assertIsNone(row.attached_at)
        self.assertEqual((row.store, row.drive_state), ("drive", "ready"))
        before = ChatFile.objects.count()
        r = ref_line(self, self.ops, body["id"])
        unknown = ref_line(self, self.ops, str(uuid.uuid4()))
        self.assertEqual((r.status_code, r.json()), (400, unknown.json()))  # same answer as not found
        self.assertEqual(ChatFile.objects.count(), before)
        # Picker imports are unattached too until posted.
        self.g.files["1PickedLoose0001x"] = {"id": "1PickedLoose0001x", "name": "a.pdf", "mimeType": "application/pdf",
                                             "size": "10", "trashed": False, "owner_sub": self.g.sub}
        imported = self.o.post(IMPORT, {"drive_file_ids": ["1PickedLoose0001x"],
                                        "target": {"kind": "group", "id": self.ops.pk}}, format="json").json()[0]
        self.assertEqual(ref_line(self, self.ops, imported["id"]).status_code, 400)
        # Once attached, it can be shared again.
        self.assertEqual(self.o.post(f"/api/chat/groups/{self.ops.pk}/messages/", {"body": "", "file_id": body["id"]},
                                     format="json").status_code, 201)
        self.assertEqual(ref_line(self, self.group, body["id"]).status_code, 201)


class TokenOnlyRouteTests(_StorageCase):
    def test_search_and_drive_jobs_refuse_staff_and_cookies(self) -> None:
        staff = get_user_model().objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True)
        staff_api = self.api(Token.objects.create(user=staff).key)
        paths = (f"{OWNER}search/", f"{OWNER}drive-jobs/?browser_id=br-7f3a9c21e5")
        for path in paths:
            self.assertEqual(self.o.get(path).status_code, 200, path)
            self.assertIn(staff_api.get(path).status_code, (401, 403), path)
            self.assertIn(self.d.get(path).status_code, (401, 403), path)
            self.assertIn(self.m.get(path).status_code, (401, 403), path)
        self.client.force_login(self.owner)
        for path in paths:
            self.assertIn(self.client.get(path).status_code, (401, 403), path)
        self.assertEqual(self.client.get(LIST).status_code in (401, 403), True)
