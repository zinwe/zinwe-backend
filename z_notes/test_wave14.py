"""
Wave 14 be-int19 review fixes (FILE-05, NOTE-05; specs/v19.md §6, DECISIONS L69(a)):

1. Removing a note's file (or replacing a drawing's PNG) stops its `file_ref` copies elsewhere only when the SENDER
   does it; another editor stops the note's row only (`stopped_by` "owner" for the owner, as a task's file removal).
2. Deleting a note stamps the v1.8 fields on its files: `state_at` = the delete, `stopped_by` = "sender".
5. A Drive upload registered while the owner could read the note can't land on it once it went private (or dropped
   the owner): the attach answers 400 `wrong_target`, registering again `private_note`, and no new upload session.
7. Pinned until the lead decides: note files kept in Drive are not on the owner's Storage page or in file search.
9. `IsNotStaff` lives in `z_devices.authentication` (no feature app imports another's views for it).
"""
from __future__ import annotations

from typing import Any

from z_chat import files
from z_chat import services as chat
from z_chat.models import ChatFile

from .models import NoteFile
from .test_drive_files import MEMBER, OWNER, _Case
from .test_media import b64, ink_body, JPEG

PNG = {"name": "drawing.png", "size": 4096, "mime": "image/png"}


class _Wave14(_Case):
    def note_file(self, client: Any = None, prefix: str = MEMBER) -> tuple[dict[str, Any], ChatFile]:
        """A team note anyone may edit, with one Drive file Karan (or `client`) sent to it."""
        client = client or self.m
        note = self.note(self.o, {"mode": "team", "can_edit": True})
        body = self.uploaded(client, prefix, self.target(note))
        r = self.attach(client, note["id"], file_id=body["id"])
        self.assertEqual(r.status_code, 200, r.content)
        return note, ChatFile.objects.get(pk=body["id"])

    def copy_to_group(self, original: ChatFile) -> ChatFile:
        """The owner shares the note's file again in a group (the From Drive picker, `file_ref`)."""
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk])
        r = self.o.post(f"/api/chat/groups/{group.pk}/messages/", {"body": "", "file_ref": str(original.pk)},
                        format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return ChatFile.objects.get(reuse_of=original)


class RemoveKeepsOtherCopiesTests(_Wave14):
    def test_an_editor_who_isnt_the_sender_stops_only_the_notes_row(self) -> None:
        note, original = self.note_file()
        copy = self.copy_to_group(original)
        r = self.p.delete(f"/api/notes/{note['id']}/files/{original.pk}/")
        self.assertEqual(r.status_code, 200, r.content)
        original.refresh_from_db()
        copy.refresh_from_db()
        self.assertIsNotNone(original.stopped_at)
        self.assertEqual(original.stopped_by, files.STOPPED_BY_SENDER)
        self.assertIsNone(copy.stopped_at)  # the group's copy is still shared
        self.assertEqual(files.state(copy), files.STATE_OK)
        self.assertEqual(self.m.post(f"{MEMBER}{copy.pk}/ticket/").status_code, 200)

    def test_the_owner_removing_a_members_file_stops_only_that_row_as_owner(self) -> None:
        note, original = self.note_file()
        copy = self.copy_to_group(original)
        self.assertEqual(self.o.delete(f"/api/notes/{note['id']}/files/{original.pk}/").status_code, 200)
        original.refresh_from_db()
        copy.refresh_from_db()
        self.assertEqual((original.stopped_by, copy.stopped_at), (files.STOPPED_BY_OWNER, None))

    def test_the_sender_removing_it_still_stops_every_copy(self) -> None:
        note, original = self.note_file()
        copy = self.copy_to_group(original)
        self.assertEqual(self.m.delete(f"/api/notes/{note['id']}/files/{original.pk}/").status_code, 200)
        copy.refresh_from_db()
        self.assertIsNotNone(copy.stopped_at)
        self.assertEqual(copy.stopped_by, files.STOPPED_BY_SENDER)

    def test_replacing_a_drawing_keeps_the_old_pngs_copies_when_another_editor_does_it(self) -> None:
        note = self.note(self.o, {"mode": "team", "can_edit": True})
        reg = self.m.post(MEMBER, {**PNG, "target": self.target(note)}, format="json")
        self.assertEqual(reg.status_code, 201, reg.content)
        png_id = reg.json()["id"]
        drive_id = self.g.complete_upload(reg.json()["upload"]["session_url"])
        self.assertEqual(self.m.post(f"{MEMBER}{png_id}/drive/done/", {"drive_file_id": drive_id},
                                     format="json").status_code, 200)
        r = self.m.put(f"/api/notes/{note['id']}/ink/", ink_body(png_file_id=png_id), format="json")
        self.assertEqual(r.status_code, 200, r.content)
        png = ChatFile.objects.get(pk=png_id)
        copy = self.copy_to_group(png)
        r = self.p.put(f"/api/notes/{note['id']}/ink/", ink_body(thumb_b64=b64(JPEG)), format="json")
        self.assertEqual(r.status_code, 200, r.content)
        png.refresh_from_db()
        copy.refresh_from_db()
        self.assertIsNotNone(png.stopped_at)
        self.assertIsNone(copy.stopped_at)


class DeleteStampsTests(_Wave14):
    def test_deleting_a_note_stamps_state_at_and_stopped_by(self) -> None:
        note = self.team_note()
        body = self.uploaded(self.m, MEMBER, self.target(note))
        self.assertEqual(self.attach(self.m, note["id"], file_id=body["id"]).status_code, 200)
        before = ChatFile.objects.get(pk=body["id"]).state_at
        self.assertEqual(self.m.delete(f"/api/notes/{note['id']}/").status_code, 204)
        row = ChatFile.objects.get(pk=body["id"])
        self.assertIsNotNone(row.stopped_at)
        self.assertEqual((row.state_at, row.stopped_by, row.thumb), (row.stopped_at, "sender", None))
        self.assertNotEqual(row.state_at, before)
        self.assertEqual(self.m.get(f"{MEMBER}{row.pk}/").status_code, 404)  # the note is gone: nothing leaks


class WentPrivateTests(_Wave14):
    def go_private(self, note: dict[str, Any], client: Any = None) -> None:
        r = (client or self.m).patch(f"/api/notes/{note['id']}/", {"share": {"mode": "private"}}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_a_drive_upload_cant_land_on_a_note_that_went_private(self) -> None:
        note = self.team_note()
        body = self.uploaded(self.m, MEMBER, self.target(note))
        self.go_private(note)
        r = self.attach(self.m, note["id"], file_id=body["id"])
        self.assertEqual((r.status_code, r.json()), (400, {"code": "wrong_target", "detail": files.WRONG_TARGET}))
        self.assertFalse(NoteFile.objects.exists())
        self.assertIsNone(ChatFile.objects.get(pk=body["id"]).attached_at)  # left to the unattached clean-up
        r = self.reg(self.m, MEMBER, self.target(note))
        self.assertEqual((r.status_code, r.json()["reason"]), (403, "private_note"))

    def test_dropping_the_owner_from_a_people_note_counts_too(self) -> None:
        note = self.note(self.m, {"mode": "people", "member_ids": [self.priya.pk], "owner": True, "can_edit": True})
        body = self.uploaded(self.m, MEMBER, self.target(note))
        r = self.m.patch(f"/api/notes/{note['id']}/",
                         {"share": {"mode": "people", "member_ids": [self.priya.pk], "owner": False}}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        r = self.attach(self.m, note["id"], file_id=body["id"])
        self.assertEqual((r.status_code, r.json()["code"]), (400, "wrong_target"))

    def test_no_new_upload_session_after_the_note_went_private(self) -> None:
        note = self.team_note()
        body = self.uploaded(self.m, MEMBER, self.target(note), done=False)
        self.go_private(note)
        r = self.m.post(f"{MEMBER}{body['id']}/drive/session/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "not_movable"))

    def test_a_new_session_still_works_while_the_owner_reads_the_note(self) -> None:
        note = self.team_note()
        body = self.uploaded(self.m, MEMBER, self.target(note), done=False)
        r = self.m.post(f"{MEMBER}{body['id']}/drive/session/")
        self.assertEqual(r.status_code, 200, r.content)

    def test_a_drawing_png_in_drive_cant_land_on_a_note_that_went_private(self) -> None:
        note = self.team_note()
        reg = self.m.post(MEMBER, {**PNG, "target": self.target(note)}, format="json")
        self.assertEqual(reg.status_code, 201, reg.content)
        drive_id = self.g.complete_upload(reg.json()["upload"]["session_url"])
        self.assertEqual(self.m.post(f"{MEMBER}{reg.json()['id']}/drive/done/", {"drive_file_id": drive_id},
                                     format="json").status_code, 200)
        self.go_private(note)
        r = self.m.put(f"/api/notes/{note['id']}/ink/", ink_body(png_file_id=reg.json()["id"]), format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (400, "wrong_target"))

    def test_a_file_ref_copy_still_goes_on_a_private_note(self) -> None:
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk])
        body = self.uploaded(self.o, OWNER, {"kind": "group", "id": group.pk})
        self.assertEqual(self.o.post(f"/api/chat/groups/{group.pk}/messages/", {"body": "", "file_id": body["id"]},
                                     format="json").status_code, 201)
        private = self.note(self.m)
        self.assertEqual(self.attach(self.m, private["id"], file_ref=body["id"]).status_code, 200)

    def test_a_pc_kept_file_still_goes_on_a_note_that_went_private(self) -> None:
        from z_drive.models import DriveConnection

        note = self.team_note()
        # A PC registration the rules send to Drive is a Drive upload: it is refused like a phone's.
        headed = self.reg(self.d, "/api/devices/chat/files/", self.target(note), local_ref="C:\\Docs\\a.pdf")
        self.assertEqual((headed.status_code, headed.json()["store"]), (201, "drive"), headed.content)
        # A file kept on the PC (here: Drive not connected when it was registered) never touches Drive: it attaches.
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        kept = self.reg(self.d, "/api/devices/chat/files/", self.target(note), local_ref="C:\\Docs\\b.pdf")
        self.assertEqual((kept.status_code, kept.json()["store"]), (201, "pc"), kept.content)
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.CONNECTED)
        self.go_private(note)
        r = self.attach(self.d, note["id"], file_id=headed.json()["id"])
        self.assertEqual((r.status_code, r.json()["code"]), (400, "wrong_target"))
        r = self.attach(self.d, note["id"], file_id=kept.json()["id"])
        self.assertEqual(r.status_code, 200, r.content)


class NoteFilesOffStorageTests(_Wave14):
    """Wave 14 finding 7 (be-int19 Q4), pinned until the lead decides for v1.9: Storage and the owner's file search
    list group lines, admin chats and tasks only, so a note's Drive file is on neither, even on a note the owner
    reads. The owner's Trash in Drive of an original still stops every note copy (`stop_family`)."""

    def test_a_note_file_is_not_on_storage_or_in_owner_search(self) -> None:
        note, row = self.note_file(self.o, OWNER)
        self.assertIsNone(row.reuse_of_id)
        # A control: the same kind of file on a group line IS listed and found.
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk])
        line = self.uploaded(self.o, OWNER, {"kind": "group", "id": group.pk})
        self.assertEqual(self.o.post(f"/api/chat/groups/{group.pk}/messages/", {"body": "", "file_id": line["id"]},
                                     format="json").status_code, 201)
        listed = [r["file"]["id"] for r in self.o.get("/api/storage/files/").json()["results"]]
        self.assertEqual(listed, [line["id"]])
        found = [r["file"]["id"] for r in self.o.get("/api/chat/files/search/", {"q": "site"}).json()["results"]]
        self.assertEqual(found, [line["id"]])
        self.assertEqual(self.o.post(f"{OWNER}{row.pk}/ticket/").status_code, 200)  # still opens from the note


class IsNotStaffHomeTests(_Wave14):
    def test_is_not_staff_lives_beside_is_owner(self) -> None:
        import inspect

        from z_devices import authentication
        from z_drive import views as drive_views
        from z_voice import views as voice_views

        self.assertIs(drive_views.IsNotStaff, authentication.IsNotStaff)
        self.assertIs(voice_views.IsNotStaff, authentication.IsNotStaff)
        self.assertNotIn("z_drive.views", inspect.getsource(voice_views))
