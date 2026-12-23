"""
BD5b (FILE-05, specs/v19.md §6): note files through the v1.8 Drive path, for callers that can't hold a file (a phone,
member web, the member's extension, the owner's extension), with the be-drive member routes F1–F8.

- register with `target {"kind": "note", "id"}` on the member, PC and owner prefixes: the caller must be able to add
  files to that note (audience, editable, not a Secret card), else 404; a note the owner can't read is DR7 for notes
  (DECISIONS L69(a)): its new files stay on a PC (`private_note`);
- the v1.8 attach rules on `POST /api/notes/<id>/files/` (400 `wrong_target`, 409 `upload_not_done`), and a file ready
  in Drive has no 30-day end (DR10);
- `file_ref` on a note (the From Drive picker): a copy row of a ready Drive file the caller may open;
- the owner's extension (not a browser holder) sends through Drive only; the Picker import can target a note.
Google is the fake (`DriveCase`); nothing here talks to Google.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.utils import timezone

from z_apps._testing import make_session
from z_chat import files
from z_chat import services as chat
from z_chat.models import ChatFile
from z_devices.models import Member
from z_drive._testing import DriveCase
from z_drive.models import DriveConnection
from z_live.models import LiveEvent

from .models import NoteFile

OWNER = "/api/chat/files/"
DEVICE = "/api/devices/chat/files/"
MEMBER = "/api/member/chat/files/"
PDF = {"name": "site-plan.pdf", "size": 81234, "mime": "application/pdf"}
EXTENSION = "extension/1.9.0 (chrome; 3)"


class _Case(DriveCase):
    def setUp(self) -> None:
        super().setUp()
        self.connect()
        self.karan = self.c.member
        self.priya = Member.objects.create(owner=self.owner, name="Priya Nair", email="priya@acme.in")
        _, self.priya_token = make_session(self.priya)
        self.o = self.owner_api()
        self.m = self.api(self.c.member_token, "Member")
        self.d = self.api(self.c.device_token, "Device")
        self.p = self.api(self.priya_token, "Member")

    def note(self, client: Any, share: dict[str, Any] | None = None, **body: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {"kind": "text", "title": "Site visit", **body}
        if share is not None:
            payload["share"] = share
        r = client.post("/api/notes/", payload, format="json")
        self.assertIn(r.status_code, (200, 201), r.content)
        return r.json()

    def team_note(self, client: Any = None) -> dict[str, Any]:
        return self.note(client or self.m, {"mode": "team", "can_edit": True})

    def reg(self, client: Any, prefix: str, target: Any, **extra: Any) -> Any:
        return client.post(prefix, {**PDF, "target": target, **extra}, format="json")

    def uploaded(self, client: Any, prefix: str, target: Any, done: bool = True) -> dict[str, Any]:
        r = self.reg(client, prefix, target)
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual(body["store"], "drive")
        if done:
            drive_id = self.g.complete_upload(body["upload"]["session_url"])
            r = client.post(f"{prefix}{body['id']}/drive/done/", {"drive_file_id": drive_id}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
        return body

    def attach(self, client: Any, note_id: int, **body: Any) -> Any:
        return client.post(f"/api/notes/{note_id}/files/", body, format="json")

    @staticmethod
    def target(note: dict[str, Any]) -> dict[str, Any]:
        return {"kind": "note", "id": note["id"]}


class PhoneNoteFileTests(_Case):
    def test_a_phone_sends_a_file_to_a_team_note_through_drive(self) -> None:
        note = self.team_note()
        body = self.uploaded(self.m, MEMBER, self.target(note), done=False)
        row = ChatFile.objects.get(pk=body["id"])
        self.assertEqual((row.holder, row.target_kind, row.target_id), ("", "note", note["id"]))
        session = self.g.sessions[body["upload"]["session_url"]]
        self.assertEqual(session["metadata"]["parents"], [DriveConnection.objects.get(owner=self.owner).chat_folder_id])
        # Not in Drive yet: the attach waits (v1.8 attach rules).
        r = self.attach(self.m, note["id"], file_id=body["id"])
        self.assertEqual((r.status_code, r.json()["code"]), (409, "upload_not_done"))
        drive_id = self.g.complete_upload(body["upload"]["session_url"])
        self.assertEqual(self.m.post(f"{MEMBER}{body['id']}/drive/done/", {"drive_file_id": drive_id},
                                     format="json").status_code, 200)
        LiveEvent.objects.all().delete()
        r = self.attach(self.m, note["id"], file_id=body["id"])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([f["id"] for f in r.json()["files"]], [body["id"]])
        row.refresh_from_db()
        self.assertIsNotNone(row.attached_at)
        self.assertIsNone(row.expires_at)  # ready in Drive: no 30-day end (DR10, "Drive files follow v1.8")
        self.assertTrue(NoteFile.objects.filter(note_id=note["id"], file_id=row.pk).exists())
        self.assertTrue(LiveEvent.objects.filter(type="note.upsert", recipient=f"o{self.owner.pk}").exists())
        # The note's audience opens it from Drive on every route; nothing waits for a PC.
        self.assertEqual(self.o.post(f"{OWNER}{row.pk}/ticket/").status_code, 200)
        self.assertEqual(self.p.post(f"{MEMBER}{row.pk}/ticket/").status_code, 200)
        self.assertEqual(self.d.get(f"{DEVICE}{row.pk}/").json()["store"], "drive")

    def test_the_sender_still_stops_a_file_from_the_phone_after_losing_the_note(self) -> None:
        """BD5a review finding 9 on the member routes too (F6): who shared a file can always stop it, while F3 / F4 /
        F5 stay with the note's audience."""
        note = self.note(self.o, {"mode": "team", "can_edit": True})
        body = self.uploaded(self.m, MEMBER, self.target(note))
        self.assertEqual(self.attach(self.m, note["id"], file_id=body["id"]).status_code, 200)
        r = self.o.patch(f"/api/notes/{note['id']}/", {"share": {"mode": "private"}}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        for path, method in ((f"{MEMBER}{body['id']}/", "get"), (f"{MEMBER}{body['id']}/ticket/", "post"),
                             (f"{MEMBER}{body['id']}/thumb/", "get")):
            self.assertEqual(getattr(self.m, method)(path).status_code, 404, path)
        r = self.m.post(f"{MEMBER}{body['id']}/stop/")
        self.assertEqual((r.status_code, r.json()["state"]), (200, "stopped"), r.content)
        self.assertEqual(self.p.post(f"{MEMBER}{body['id']}/stop/").status_code, 404)  # not hers, not her note

    def test_a_ready_note_file_is_never_pruned(self) -> None:
        note = self.team_note()
        body = self.uploaded(self.m, MEMBER, self.target(note))
        self.assertEqual(self.attach(self.m, note["id"], file_id=body["id"]).status_code, 200)
        files.prune_chat_files(now=timezone.now() + timedelta(days=files.FILE_KEEP_DAYS + 5))
        row = ChatFile.objects.get(pk=body["id"])
        self.assertIsNone(row.deleted_at)
        self.assertEqual(files.state(row), files.STATE_OK)

    def test_a_file_registered_for_another_place_is_wrong_target(self) -> None:
        first, second = self.team_note(), self.team_note()
        body = self.uploaded(self.m, MEMBER, self.target(first))
        r = self.attach(self.m, second["id"], file_id=body["id"])
        self.assertEqual((r.status_code, r.json()["code"]), (400, "wrong_target"))
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk])
        for_group = self.uploaded(self.m, MEMBER, {"kind": "group", "id": group.pk})
        r = self.attach(self.m, first["id"], file_id=for_group["id"])
        self.assertEqual((r.status_code, r.json()["code"]), (400, "wrong_target"))
        self.assertFalse(NoteFile.objects.exists())
        # And a note-bound file can't be posted in a chat line instead (here from Karan's PC: same sender).
        r = self.d.post(f"/api/devices/chat/{group.pk}/messages/", {"body": "", "file_id": body["id"]}, format="json")
        self.assertEqual((r.status_code, r.json().get("code")), (400, "wrong_target"))

    def test_note_targets_the_caller_cant_add_files_to_are_404(self) -> None:
        owner_private = self.note(self.o)  # the owner's own note: no member reads it
        read_only = self.note(self.o, {"mode": "people", "member_ids": [self.karan.pk], "can_edit": False})
        other_company = self.note(self.api(self.other.owner_token))
        for note in (owner_private, read_only, other_company):
            with self.subTest(note=note["title"], id=note["id"]):
                self.assertEqual(self.reg(self.m, MEMBER, self.target(note)).status_code, 404)
        self.assertEqual(self.reg(self.m, MEMBER, {"kind": "note", "id": 999999}).status_code, 404)
        for bad in ({"kind": "note"}, {"kind": "note", "id": "7"}, {"kind": "note", "id": 0}):
            r = self.reg(self.m, MEMBER, bad)
            self.assertEqual((r.status_code, list(r.json())), (400, ["target"]), bad)
        r = self.reg(self.m, MEMBER, self.target(self.team_note()), name="setup.exe", mime="")
        self.assertEqual((r.status_code, r.json()), (400, {"name": ["This type of file can't go in a note."]}))
        self.assertFalse(ChatFile.objects.exists())

    def test_a_secret_card_is_never_a_file_target(self) -> None:
        from z_notes.models import Note

        note = self.team_note()
        Note.objects.filter(pk=note["id"]).update(kind=Note.Kind.SECRET)
        self.assertEqual(self.reg(self.m, MEMBER, self.target(note)).status_code, 404)

    def test_without_drive_a_phone_still_gets_files_need_pc(self) -> None:
        note = self.team_note()
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        r = self.reg(self.m, MEMBER, self.target(note))
        self.assertEqual((r.status_code, r.json()["code"], r.json()["reason"]), (403, "files_need_pc", "no_drive"))
        r = self.attach(self.m, note["id"], file_id="7f0c1d2e-0000-4000-8000-000000000000")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "files_need_pc"))


class PrivateNoteTests(_Case):
    """DECISIONS L69(a): a note the owner can't read follows DR7 like a private task: new files never go to Drive."""

    def test_a_private_or_people_only_note_keeps_new_files_on_the_pc(self) -> None:
        private = self.note(self.m)
        people = self.note(self.m, {"mode": "people", "member_ids": [self.priya.pk], "can_edit": True})
        with_owner = self.note(self.m, {"mode": "people", "member_ids": [self.priya.pk], "owner": True,
                                        "can_edit": True})
        for note in (private, people):
            with self.subTest(note=note["id"]):
                r = self.reg(self.m, MEMBER, self.target(note))
                self.assertEqual((r.status_code, r.json()["code"], r.json()["reason"]),
                                 (403, "files_need_pc", "private_note"))
                self.assertEqual(r.json()["detail"], "Files on a private note stay on your PC.")
                r = self.reg(self.d, DEVICE, self.target(note), local_ref="C:\\Docs\\site-plan.pdf")
                self.assertEqual((r.status_code, r.json()["store"]), (201, "pc"), r.content)
        r = self.reg(self.m, MEMBER, self.target(with_owner))
        self.assertEqual((r.status_code, r.json()["store"]), (201, "drive"))
        self.assertFalse(self.g.sessions.keys() - {r.json()["upload"]["session_url"]})  # one session, the shared note
        files_block = self.m.get(MEMBER).json()["drive"]
        self.assertIn("private_note", files_block["never_drive"])

    def test_a_pc_file_on_a_private_note_is_attached_as_before(self) -> None:
        private = self.note(self.m)
        r = self.reg(self.d, DEVICE, self.target(private), local_ref="C:\\Docs\\site-plan.pdf")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.attach(self.d, private["id"], file_id=r.json()["id"]).status_code, 200)
        row = ChatFile.objects.get(pk=r.json()["id"])
        self.assertIsNotNone(row.expires_at)  # a PC file keeps the 30-day rule
        self.assertEqual(self.o.post(f"{OWNER}{row.pk}/ticket/").status_code, 404)  # never the owner's


class FileRefTests(_Case):
    """The From Drive picker on a note (v18 §3.8 reserved `note`; L69(a): the one way onto a private note from a
    phone)."""

    def group_drive_file(self) -> ChatFile:
        group = chat.create_group(self.owner, "Design", "", [self.karan.pk])
        body = self.uploaded(self.o, OWNER, {"kind": "group", "id": group.pk})
        r = self.o.post(f"/api/chat/groups/{group.pk}/messages/", {"body": "", "file_id": body["id"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return ChatFile.objects.get(pk=body["id"])

    def test_a_ready_drive_file_goes_on_a_private_note_as_a_copy(self) -> None:
        original = self.group_drive_file()
        private = self.note(self.m)
        r = self.attach(self.m, private["id"], file_ref=str(original.pk))
        self.assertEqual(r.status_code, 200, r.content)
        copy = ChatFile.objects.get(reuse_of=original)
        self.assertEqual([f["id"] for f in r.json()["files"]], [str(copy.pk)])
        self.assertEqual((copy.holder, copy.store, copy.drive_state, copy.drive_file_id, copy.by_member_id),
                         ("", files.STORE_DRIVE, files.DRIVE_READY, original.drive_file_id, self.karan.pk))
        self.assertEqual((copy.target_kind, copy.target_id, copy.expires_at), ("note", private["id"], None))
        self.assertIsNotNone(copy.attached_at)
        self.assertEqual(self.m.post(f"{MEMBER}{copy.pk}/ticket/").status_code, 200)
        self.assertEqual(self.o.post(f"{OWNER}{copy.pk}/ticket/").status_code, 404)  # a private note: never the owner
        self.assertEqual(self.o.post(f"{OWNER}{original.pk}/ticket/").status_code, 200)  # the group's own copy

    def test_the_sender_stopping_the_original_stops_the_note_copy(self) -> None:
        original = self.group_drive_file()
        note = self.team_note()
        self.assertEqual(self.attach(self.m, note["id"], file_ref=str(original.pk)).status_code, 200)
        LiveEvent.objects.all().delete()
        self.assertEqual(self.o.post(f"{OWNER}{original.pk}/stop/").status_code, 200)
        copy = ChatFile.objects.get(reuse_of=original)
        self.assertIsNotNone(copy.stopped_at)
        upserts = LiveEvent.objects.filter(type="note.upsert", recipient=f"m{self.karan.pk}")
        self.assertTrue(any((e.data or {}).get("reason") == "file_state" for e in upserts))

    def test_refusals(self) -> None:
        original = self.group_drive_file()
        note = self.team_note()
        r = self.attach(self.m, note["id"], file_ref=str(original.pk), file_id=str(original.pk))
        self.assertEqual((r.status_code, list(r.json())), (400, ["file_ref"]))
        r = self.attach(self.m, note["id"], file_ref="7f0c1d2e-0000-4000-8000-000000000000")
        self.assertEqual((r.status_code, list(r.json())), (400, ["file_ref"]))
        r = self.attach(self.m, note["id"], file_ref="not-a-uuid")
        self.assertEqual((r.status_code, list(r.json())), (400, ["file_ref"]))
        # Priya can't open the group's file: same 400 as an unknown id (nothing leaks).
        r = self.attach(self.p, note["id"], file_ref=str(original.pk))
        self.assertEqual((r.status_code, list(r.json())), (400, ["file_ref"]))
        pc = ChatFile.objects.create(owner=self.owner, by_member=self.karan, name="a.pdf", size=10, kind="document",
                                     holder="d1", attached_at=timezone.now(),
                                     expires_at=timezone.now() + timedelta(days=30))
        # Karan's own unplaced file: he may open it (own file), but it lives on a PC.
        r = self.attach(self.m, note["id"], file_ref=str(pc.pk))
        self.assertEqual((r.status_code, r.json()["code"]), (400, "file_ref_not_drive"))
        self.assertFalse(NoteFile.objects.exists())
        self.assertEqual(ChatFile.objects.filter(reuse_of__isnull=False).count(), 0)  # every refusal rolled back


class OwnerExtensionTests(_Case):
    """The owner's extension is not a browser holder (§6): its note files go through Drive only."""

    def ext(self) -> Any:
        client = self.owner_api()
        client.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}", HTTP_X_ZINWE_APP=EXTENSION)
        return client

    def test_the_owners_extension_attaches_a_drive_upload(self) -> None:
        note = self.note(self.o)
        ext = self.ext()
        body = self.uploaded(ext, OWNER, self.target(note))
        self.assertEqual(ChatFile.objects.get(pk=body["id"]).holder, "")
        r = self.attach(ext, note["id"], file_id=body["id"])
        self.assertEqual(r.status_code, 200, r.content)

    def test_without_drive_the_extension_gets_files_need_pc(self) -> None:
        note = self.note(self.o)
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        r = self.attach(self.ext(), note["id"], file_id="7f0c1d2e-0000-4000-8000-000000000000")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "files_need_pc"))
        # The dashboard tab is a holder: it gets past the holder check (to the claim's 400).
        r = self.attach(self.o, note["id"], file_id="7f0c1d2e-0000-4000-8000-000000000000")
        self.assertEqual((r.status_code, list(r.json())), (400, ["file_id"]))

    def test_the_picker_import_can_target_a_note(self) -> None:
        note = self.note(self.o)
        drive_id = "1Picked000001xyz"
        self.g.files[drive_id] = {"id": drive_id, "name": "Brief.pdf", "mimeType": "application/pdf", "size": "2048",
                                  "trashed": False, "md5Checksum": "a" * 32, "owner_sub": self.g.sub}
        r = self.o.post("/api/storage/import-drive/", {"drive_file_ids": [drive_id], "target": self.target(note)},
                        format="json")
        self.assertEqual(r.status_code, 201, r.content)
        file_id = r.json()[0]["id"]
        self.assertEqual(self.attach(self.o, note["id"], file_id=file_id).status_code, 200)
        self.assertIsNone(ChatFile.objects.get(pk=file_id).expires_at)
