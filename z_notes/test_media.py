"""Drawings and files in notes (specs/v19.md §5, §6; NOTE-04, NOTE-05; BD4, BD5a)."""
from __future__ import annotations

import base64
from datetime import timedelta
from typing import Any
from unittest import mock

from django.utils import timezone

from z_chat import files
from z_chat.models import ChatFile
from z_devices.models import Device

from ._testing import NotesCase
from .media import (FILE_LINKS_PER_NOTE, FILES_PER_NOTE, INK_MAX_BYTES, INK_MAX_POINTS, INK_MAX_SIDE,
                    INK_MAX_STROKES, parse_strokes)
from .models import NoteFile, NoteInk
from .services import NoteRefused

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 120
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 64


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def stroke(points: list[list[Any]] | None = None, **kw: Any) -> dict[str, Any]:
    body = {"c": "#111111", "s": 3, "t": "pen", "p": points or [[1, 2, 0.5, 0], [3, 4, 0.75, 16]]}
    body.update(kw)
    return body


def ink_body(**kw: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"w": 300, "h": 200, "strokes": [stroke()], "thumb_b64": b64(JPEG)}
    body.update(kw)
    return body


class MediaCase(NotesCase):
    def pc_file(self, member: Any = None, name: str = "plan.pdf", kind: str = "document", **kw: Any) -> ChatFile:
        """A registration made by a PC (`d<id>`) or, with member=None, by the owner's dashboard tab."""
        if member is None:
            holder = f"b{self.a.owner.pk}.tab1"
        else:
            holder = f"d{Device.objects.filter(member=member).first().pk}"
        return ChatFile.objects.create(owner=self.a.owner, by_member=member, name=name, size=1200, kind=kind,
                                       holder=holder, **kw)

    def put_ink(self, client: Any, note_id: int, **kw: Any) -> Any:
        return client.put(f"/api/notes/{note_id}/ink/", ink_body(**kw), format="json")

    def add_file(self, client: Any, note_id: int, f: ChatFile | str) -> Any:
        file_id = str(f.pk) if isinstance(f, ChatFile) else f
        return client.post(f"/api/notes/{note_id}/files/", {"file_id": file_id}, format="json")

    def shared_with_karan(self, can_edit: bool = True) -> dict[str, Any]:
        return self.make(self.owner, title="Site visit",
                         share={"mode": "people", "member_ids": [self.karan.pk], "can_edit": can_edit})


# --- BD4: ink ---------------------------------------------------------------------------------------------------------


class StrokeJsonTests(MediaCase):
    def test_clean_v1_from_a_list_or_the_whole_object(self) -> None:
        body = parse_strokes(300, 200, [stroke(c="#abcdef", p=[[0, 0, 0.123, 0], [300, 200, 1, 5]])])
        self.assertEqual(body["v"], 1)
        self.assertEqual((body["w"], body["h"], body["bg"]), (300, 200, "#FFFFFF"))
        self.assertEqual(body["strokes"][0]["c"], "#ABCDEF")
        self.assertEqual(body["strokes"][0]["p"][0], [0, 0, 0.12, 0])
        whole = parse_strokes(300, 200, {"v": 1, "w": 300, "h": 200, "bg": "#fafafa", "strokes": [stroke()]})
        self.assertEqual(whole["bg"], "#FAFAFA")

    def test_every_limit_is_a_400_on_its_field(self) -> None:
        bad: list[tuple[Any, Any, Any, str]] = [
            (0, 200, [], "w"), (INK_MAX_SIDE + 1, 200, [], "w"), (300, "200", [], "h"), (True, 200, [], "w"),
            (300, 200, {"v": 2, "strokes": []}, "strokes"),
            (300, 200, {"v": 1, "w": 301, "strokes": []}, "strokes"),
            (300, 200, {"v": 1, "strokes": [], "extra": 1}, "strokes"),
            (300, 200, {"v": 1, "bg": "white", "strokes": []}, "strokes"),
            (300, 200, "not a list", "strokes"),
            (300, 200, [stroke()] * (INK_MAX_STROKES + 1), "strokes"),
            (300, 200, [stroke(c="red")], "strokes"),
            (300, 200, [stroke(s=0)], "strokes"), (300, 200, [stroke(s=65)], "strokes"),
            (300, 200, [stroke(t="eraser")], "strokes"),
            (300, 200, [stroke(p=[])], "strokes"),
            (300, 200, [stroke(p=[[1, 2, 0.5]])], "strokes"),
            (300, 200, [stroke(p=[[301, 2, 0.5, 0]])], "strokes"),
            (300, 200, [stroke(p=[[1.5, 2, 0.5, 0]])], "strokes"),
            (300, 200, [stroke(p=[[1, 2, 1.5, 0]])], "strokes"),
            (300, 200, [stroke(p=[[1, 2, 0.5, -1]])], "strokes"),
            (300, 200, [{"c": "#111111", "s": 3, "p": [[1, 1, 0, 0]], "x": 1}], "strokes"),
            (300, 200, [stroke(p=[[1, 1, 0.5, 0]] * (INK_MAX_POINTS + 1))], "strokes"),
        ]
        for w, h, raw, field in bad:
            with self.subTest(w=w, h=h, raw=str(raw)[:60]):
                with self.assertRaises(NoteRefused) as caught:
                    parse_strokes(w, h, raw)
                self.assertEqual(caught.exception.field, field)

    def test_the_edge_is_inside_and_the_size_is_measured_after_cleaning(self) -> None:
        """Review finding 6, the two readings written down in `parse_strokes`."""
        edge = parse_strokes(300, 200, [stroke(p=[[300, 200, 1, 0], [0, 0, 0, 1]])])
        self.assertEqual(edge["strokes"][0]["p"][0], [300, 200, 1.0, 0])
        long_pressure = [[i % 300, i % 200, 0.123456789012345, i % 1000] for i in range(10_000)]
        import json

        self.assertGreater(len(json.dumps(long_pressure, separators=(",", ":"))), INK_MAX_BYTES)  # as sent
        clean = parse_strokes(300, 200, [stroke(p=long_pressure)])  # as kept: pressure at 2 decimals, under 256 KB
        self.assertLessEqual(len(json.dumps(clean, separators=(",", ":"))), INK_MAX_BYTES)

    def test_too_many_bytes_is_refused(self) -> None:
        big = [stroke(p=[[4000, 4000, 0.55, 599_999]] * 4000) for _ in range(5)]
        with self.assertRaises(NoteRefused) as caught:
            parse_strokes(4096, 4096, big)
        self.assertIn("too big", caught.exception.message)


class InkApiTests(MediaCase):
    def test_put_get_and_thumb(self) -> None:
        note = self.make(self.owner, title="Sketch")
        response = self.put_ink(self.owner, note["id"])
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["rev"], note["rev"] + 1)
        self.assertEqual(body["ink"]["w"], 300)
        self.assertTrue(body["ink"]["has_strokes"])
        self.assertIsNone(body["ink"]["png"])
        self.assertEqual(body["ink"]["thumb_url"], f"/api/notes/{note['id']}/ink/thumb/")

        strokes = self.owner.get(f"/api/notes/{note['id']}/ink/")
        self.assertEqual(strokes.status_code, 200)
        self.assertEqual(strokes.json()["v"], 1)
        self.assertEqual(strokes["Cache-Control"], "private, no-cache")

        thumb = self.owner.get(f"/api/notes/{note['id']}/ink/thumb/")
        self.assertEqual(thumb.status_code, 200)
        self.assertEqual(thumb["Content-Type"], "image/jpeg")
        self.assertEqual(thumb["X-Content-Type-Options"], "nosniff")
        self.assertEqual(thumb.content, JPEG)

        rows = self.live_rows(type="note.upsert", ref=f"note:{note['id']}")
        self.assertEqual(rows[-1].data["reason"], "ink")

    def test_webp_thumb_and_a_second_put_replaces(self) -> None:
        note = self.make(self.owner)
        self.put_ink(self.owner, note["id"])
        response = self.put_ink(self.owner, note["id"], strokes=[], thumb_b64=b64(WEBP))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["ink"]["has_strokes"])
        self.assertEqual(NoteInk.objects.filter(note_id=note["id"]).count(), 1)
        self.assertEqual(self.owner.get(f"/api/notes/{note['id']}/ink/thumb/")["Content-Type"], "image/webp")

    def test_bad_thumb_is_a_400(self) -> None:
        note = self.make(self.owner)
        for thumb in (None, "", "%%%", b64(b"\x89PNG\r\n\x1a\n" + b"\x00" * 20), b64(b"\xff\xd8\xff" + b"\x00" * 41_000), 5):
            with self.subTest(thumb=str(thumb)[:20]):
                response = self.put_ink(self.owner, note["id"], thumb_b64=thumb)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("thumb_b64", response.json())
        self.assertFalse(NoteInk.objects.exists())

    def test_no_drawing_is_404_with_its_own_message(self) -> None:
        note = self.make(self.owner)
        response = self.owner.get(f"/api/notes/{note['id']}/ink/")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["detail"], "This note has no drawing.")
        self.assertEqual(self.owner.get(f"/api/notes/{note['id']}/ink/thumb/").status_code, 404)

    def test_audience_read_only_and_secret(self) -> None:
        note = self.shared_with_karan(can_edit=False)
        self.put_ink(self.owner, note["id"])
        # Karan reads it, but may not change it.
        self.assertEqual(self.member.get(f"/api/notes/{note['id']}/ink/").status_code, 200)
        refused = self.put_ink(self.member, note["id"])
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["code"], "read_only")
        # Priya and the other company never see it: 404 before the body is read.
        for client in (self.priya_client, self.client_for("other"), self.client_for("other_owner")):
            self.assertEqual(client.get(f"/api/notes/{note['id']}/ink/").status_code, 404)
            self.assertEqual(client.get(f"/api/notes/{note['id']}/ink/thumb/").status_code, 404)
            self.assertEqual(client.put(f"/api/notes/{note['id']}/ink/", "junk", format="json").status_code, 404)
        secret = self.secret()
        response = self.put_ink(self.owner, secret["id"])
        self.assertEqual(response.status_code, 400)
        self.assertIn("kind", response.json())

    def test_png_file_is_claimed_attached_and_replaced(self) -> None:
        note = self.make(self.owner)
        png = self.pc_file(None, name="drawing.png", kind="image")
        response = self.put_ink(self.owner, note["id"], png_file_id=str(png.pk))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["ink"]["png"]["id"], str(png.pk))
        png.refresh_from_db()
        self.assertIsNotNone(png.attached_at)
        self.assertIsNotNone(png.expires_at)
        # The same id again keeps it; a new one stops the old.
        self.assertEqual(self.put_ink(self.owner, note["id"], png_file_id=str(png.pk)).status_code, 200)
        png.refresh_from_db()
        self.assertIsNone(png.stopped_at)
        second = self.pc_file(None, name="drawing2.png", kind="image")
        self.assertEqual(self.put_ink(self.owner, note["id"], png_file_id=str(second.pk)).status_code, 200)
        png.refresh_from_db()
        self.assertIsNotNone(png.stopped_at)
        # None drops the PNG; the strokes stay.
        self.assertEqual(self.put_ink(self.owner, note["id"]).status_code, 200)
        second.refresh_from_db()
        self.assertIsNotNone(second.stopped_at)
        self.assertIsNone(NoteInk.objects.get(note_id=note["id"]).png_file_id)

    def test_png_must_be_a_png_and_the_callers_own(self) -> None:
        note = self.make(self.owner)
        pdf = self.pc_file(None, name="drawing.pdf")
        self.assertIn("png_file_id", self.put_ink(self.owner, note["id"], png_file_id=str(pdf.pk)).json())
        karans = self.pc_file(self.karan, name="drawing.png", kind="image")
        self.assertIn("png_file_id", self.put_ink(self.owner, note["id"], png_file_id=str(karans.pk)).json())
        self.assertIn("png_file_id", self.put_ink(self.owner, note["id"], png_file_id="nope").json())
        self.assertFalse(NoteInk.objects.exists())

    def test_member_session_png_needs_a_pc(self) -> None:
        note = self.make(self.member)
        response = self.put_ink(self.member, note["id"], png_file_id=str(self.pc_file(self.karan, name="d.png",
                                                                                       kind="image").pk))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "files_need_pc")
        # Strokes alone are fine from a phone.
        self.assertEqual(self.put_ink(self.member, note["id"]).status_code, 200)


# --- BD5a: files ------------------------------------------------------------------------------------------------------


class NoteFilesTests(MediaCase):
    def test_owner_dashboard_adds_and_removes(self) -> None:
        note = self.make(self.owner)
        f = self.pc_file(None)
        response = self.add_file(self.owner, note["id"], f)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual([x["id"] for x in body["files"]], [str(f.pk)])
        self.assertEqual(body["files"][0]["added_by"]["kind"], "owner")
        f.refresh_from_db()
        self.assertIsNotNone(f.attached_at)
        self.assertIsNone(f.chat_line_id)
        self.assertEqual(self.live_rows(type="note.upsert", ref=f"note:{note['id']}")[-1].data["reason"], "file_added")
        # The same registration can't go in twice.
        self.assertEqual(self.add_file(self.owner, note["id"], f).status_code, 400)

        gone = self.owner.delete(f"/api/notes/{note['id']}/files/{f.pk}/")
        self.assertEqual(gone.status_code, 200, gone.content)
        self.assertEqual(gone.json()["files"], [])
        f.refresh_from_db()
        self.assertIsNotNone(f.stopped_at)
        reasons = [r.data["reason"] for r in self.live_rows(type="note.upsert", ref=f"note:{note['id']}")]
        self.assertEqual(reasons.count("file_removed"), 1)
        self.assertEqual(reasons.count("file_state"), 0)  # unlinked first: the stop sends no second event
        again = self.owner.delete(f"/api/notes/{note['id']}/files/{f.pk}/")
        self.assertEqual(again.status_code, 404)
        self.assertEqual(again.json()["detail"], "That file isn't in this note.")
        self.assertEqual(self.owner.delete(f"/api/notes/{note['id']}/files/not-a-uuid/").status_code, 404)

    def test_member_pc_adds_to_a_shared_note(self) -> None:
        note = self.shared_with_karan()
        f = self.pc_file(self.karan)
        response = self.add_file(self.device, note["id"], f)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(NoteFile.objects.get(file=f).added_by_member_id, self.karan.pk)

    def test_who_cannot_hold_files(self) -> None:
        mine = self.make(self.member)
        response = self.add_file(self.member, mine["id"], self.pc_file(self.karan))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "files_need_pc")
        owners = self.make(self.owner)
        ext = self.client_for("owner", app="extension/1.9.0 (chrome)")
        response = self.add_file(ext, owners["id"], self.pc_file(None))
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()["code"], "files_need_pc")
        # Once the company sends files through Google Drive (v1.8 BD5b), a phone may.
        with mock.patch("z_apps.services.files_send", return_value="drive"):
            self.assertEqual(self.add_file(self.member, mine["id"], self.pc_file(self.karan)).status_code, 200)

    def test_refusals(self) -> None:
        note = self.make(self.owner)
        self.assertIn("file_id", self.add_file(self.owner, note["id"], "").json())
        self.assertIn("file_id", self.add_file(self.owner, note["id"], "nope").json())
        risky = self.pc_file(None, name="setup.exe", kind="other")
        self.assertEqual(self.add_file(self.owner, note["id"], risky).json()["file_id"],
                         ["This type of file can't go in a note."])
        old = self.pc_file(None)
        ChatFile.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(hours=2))
        self.assertEqual(self.add_file(self.owner, note["id"], old).status_code, 400)
        karans = self.pc_file(self.karan)
        self.assertEqual(self.add_file(self.owner, note["id"], karans).status_code, 400)
        secret = self.secret()
        self.assertIn("kind", self.add_file(self.owner, secret["id"], self.pc_file(None)).json())
        self.assertFalse(NoteFile.objects.exists())

    def test_read_only_and_outsiders(self) -> None:
        note = self.shared_with_karan(can_edit=False)
        f = self.pc_file(None)
        self.add_file(self.owner, note["id"], f)
        refused = self.add_file(self.device, note["id"], self.pc_file(self.karan))
        self.assertEqual(refused.status_code, 403)
        self.assertEqual(refused.json()["code"], "read_only")
        self.assertEqual(self.member.delete(f"/api/notes/{note['id']}/files/{f.pk}/").status_code, 403)
        self.assertEqual(self.priya_client.delete(f"/api/notes/{note['id']}/files/{f.pk}/").status_code, 404)
        self.assertEqual(self.client_for("other_owner").post(
            f"/api/notes/{note['id']}/files/", {"file_id": str(f.pk)}, format="json").status_code, 404)

    def test_twenty_usable_files_at_most(self) -> None:
        note = self.make(self.owner)
        made = [self.pc_file(None, name=f"f{i}.pdf") for i in range(FILES_PER_NOTE)]
        for f in made:
            self.assertEqual(self.add_file(self.owner, note["id"], f).status_code, 200)
        full = self.add_file(self.owner, note["id"], self.pc_file(None, name="one-more.pdf"))
        self.assertEqual(full.status_code, 400)
        self.assertIn("file_id", full.json())
        # A stopped file no longer counts.
        files.stop(ChatFile.objects.get(pk=made[0].pk))
        self.assertEqual(self.add_file(self.owner, note["id"], self.pc_file(None, name="n.pdf")).status_code, 200)


    def test_dead_links_make_room_so_a_note_never_lists_more_than_the_cap(self) -> None:
        """Review findings 5 / 12: stopped / lost / old files stay listed, but a note holds at most
        FILE_LINKS_PER_NOTE links: the oldest dead ones leave when a new file needs the room; usable ones never."""
        note = self.make(self.owner)
        now = timezone.now()
        keep = self.pc_file(None, name="keep.pdf")
        self.assertEqual(self.add_file(self.owner, note["id"], keep).status_code, 200)
        dead = []
        for i in range(FILE_LINKS_PER_NOTE - 1):
            f = self.pc_file(None, name=f"dead{i}.pdf", attached_at=now, stopped_at=now)
            dead.append(NoteFile.objects.create(note_id=note["id"], file=f, added_by_kind="owner",
                                                added_at=now + timedelta(seconds=i)))
        self.assertEqual(NoteFile.objects.filter(note_id=note["id"]).count(), FILE_LINKS_PER_NOTE)
        for name in ("new1.pdf", "new2.pdf"):
            self.assertEqual(self.add_file(self.owner, note["id"], self.pc_file(None, name=name)).status_code, 200)
        links = NoteFile.objects.filter(note_id=note["id"])
        self.assertEqual(links.count(), FILE_LINKS_PER_NOTE)
        self.assertTrue(links.filter(file=keep).exists())  # usable: never dropped
        self.assertFalse(links.filter(pk__in=[dead[0].pk, dead[1].pk]).exists())  # the oldest dead ones left
        self.assertTrue(links.filter(pk=dead[2].pk).exists())
        body = self.owner.get(f"/api/notes/{note['id']}/").json()
        self.assertEqual(len(body["files"]), FILE_LINKS_PER_NOTE)


class NoteFileAccessTests(MediaCase):
    def test_only_the_notes_audience_may_download(self) -> None:
        note = self.shared_with_karan()
        f = self.pc_file(self.karan)
        self.add_file(self.device, note["id"], f)
        f.refresh_from_db()
        self.assertTrue(files.owner_may_get(self.a.owner, f))
        self.assertTrue(files.member_may_get(self.karan, f))
        self.assertFalse(files.member_may_get(self.priya, f))
        self.assertFalse(files.owner_may_get(self.b.owner, f))
        self.assertFalse(files.member_may_get(self.b.member, f))
        # Shared with Priya instead: she gets it, and Karan (the sender) loses it with the note.
        self.owner.patch(f"/api/notes/{note['id']}/", {"share": {"mode": "people", "member_ids": [self.priya.pk]}},
                         format="json")
        f.refresh_from_db()
        self.assertTrue(files.member_may_get(self.priya, f))
        self.assertFalse(files.member_may_get(self.karan, f))

    def test_the_sender_can_still_stop_and_report_their_file_after_losing_the_note(self) -> None:
        """Review finding 9 (S5/BD5a): the owner re-shares the note from Karan to Priya. Karan's file still sits on
        his PC and is served to the note's audience, so he must keep Stop (and his PC the holder PATCH), while
        reading it (FileJSON GET, ticket, thumb) stays with the audience."""
        note = self.shared_with_karan()
        f = self.pc_file(self.karan, thumb=JPEG)
        self.assertEqual(self.add_file(self.device, note["id"], f).status_code, 200)
        self.owner.patch(f"/api/notes/{note['id']}/", {"share": {"mode": "people", "member_ids": [self.priya.pk]}},
                         format="json")
        route = f"/api/devices/chat/files/{f.pk}/"
        self.assertEqual(self.device.get(route).status_code, 404)
        self.assertEqual(self.device.post(route + "ticket/").status_code, 404)
        self.assertEqual(self.device.get(route + "thumb/").status_code, 404)
        sha = "a" * 64
        patched = self.device.patch(route, {"sha256": sha}, format="json")
        self.assertEqual(patched.status_code, 200, patched.content)
        stopped = self.device.post(route + "stop/")
        self.assertEqual(stopped.status_code, 200, stopped.content)
        self.assertEqual(stopped.json()["state"], "stopped")
        f.refresh_from_db()
        self.assertIsNotNone(f.stopped_at)
        self.assertEqual(f.sha256, sha)
        rows = self.live_rows(type="note.upsert", ref=f"note:{note['id']}", data__reason="file_state")
        self.assertTrue(rows)  # Priya's copy shows it stopped
        # Not the sender: Priya's PC-less session and another member's PC still get nothing beyond the audience.
        self.assertFalse(files.is_sender(f, self.a.owner, self.priya))

    def test_the_owner_can_stop_their_own_file_in_a_note_that_left_them(self) -> None:
        note = self.make(self.device, share={"mode": "people", "owner": True, "can_edit": True})
        f = self.pc_file(None)
        added = self.add_file(self.owner, note["id"], f)
        self.assertEqual(added.status_code, 200, added.content)
        unshared = self.device.patch(f"/api/notes/{note['id']}/", {"share": {"mode": "private"}}, format="json")
        self.assertEqual(unshared.status_code, 200, unshared.content)
        route = f"/api/chat/files/{f.pk}/"
        f.refresh_from_db()
        self.assertFalse(files.owner_may_get(self.a.owner, f))
        self.assertEqual(self.owner.get(route).status_code, 404)
        self.assertEqual(self.owner.post(route + "ticket/").status_code, 404)
        gone = self.owner.patch(route, {"gone": True}, format="json")
        self.assertEqual(gone.status_code, 200, gone.content)
        self.assertEqual(self.owner.post(route + "stop/").status_code, 200)
        # A member's file is never the owner's to stop, in or out of a note.
        karans = self.pc_file(self.karan)
        self.assertEqual(self.owner.post(f"/api/chat/files/{karans.pk}/stop/").status_code, 404)

    def test_a_private_note_keeps_its_file_from_the_owner(self) -> None:
        note = self.make(self.device)
        f = self.pc_file(self.karan)
        self.assertEqual(self.add_file(self.device, note["id"], f).status_code, 200)
        f.refresh_from_db()
        self.assertTrue(files.member_may_get(self.karan, f))
        self.assertFalse(files.owner_may_get(self.a.owner, f))

    def test_drawing_png_follows_the_note_too(self) -> None:
        note = self.make(self.owner)
        png = self.pc_file(None, name="d.png", kind="image")
        self.put_ink(self.owner, note["id"], png_file_id=str(png.pk))
        png.refresh_from_db()
        self.assertTrue(files.owner_may_get(self.a.owner, png))
        self.assertFalse(files.member_may_get(self.karan, png))

    def test_deleting_the_note_stops_its_files(self) -> None:
        note = self.make(self.owner)
        f = self.pc_file(None)
        png = self.pc_file(None, name="d.png", kind="image")
        self.add_file(self.owner, note["id"], f)
        self.put_ink(self.owner, note["id"], png_file_id=str(png.pk))
        self.assertEqual(self.owner.delete(f"/api/notes/{note['id']}/").status_code, 204)
        for row in (f, png):
            row.refresh_from_db()
            self.assertIsNotNone(row.stopped_at)
            self.assertIsNone(row.thumb)
        self.assertFalse(files.owner_may_get(self.a.owner, f))  # the link stays; a deleted note has no audience
        self.assertFalse(NoteInk.objects.filter(note_id=note["id"]).exists())

    def test_a_stop_or_an_old_file_sends_note_upsert(self) -> None:
        note = self.shared_with_karan()
        f = self.pc_file(self.karan)
        self.add_file(self.device, note["id"], f)
        before = note["rev"] + 1
        files.stop(ChatFile.objects.get(pk=f.pk))  # the sender stops sharing from the PC
        rows = self.live_rows(type="note.upsert", ref=f"note:{note['id']}")
        self.assertEqual(rows[-1].data["reason"], "file_state")
        self.assertEqual(rows[-1].data["rev"], before + 1)

        g = self.pc_file(self.karan, name="other.pdf")
        self.add_file(self.device, note["id"], g)
        count = len(self.live_rows(type="note.upsert", ref=f"note:{note['id']}", data__reason="file_state"))
        files.prune_chat_files(now=timezone.now() + timedelta(days=files.FILE_KEEP_DAYS + 1))
        after = self.live_rows(type="note.upsert", ref=f"note:{note['id']}", data__reason="file_state")
        self.assertGreater(len(after), count)
        body = self.owner.get(f"/api/notes/{note['id']}/").json()
        states = {x["id"]: x["state"] for x in body["files"]}
        self.assertEqual(states[str(g.pk)], "old")
        self.assertEqual(states[str(f.pk)], "stopped")


class MediaRouteTests(MediaCase):
    def test_old_app_gets_426_and_no_token_401(self) -> None:
        from z_apps.models import AppVersionRule

        note = self.make(self.member)
        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="1.9.0")
        old = self.client_for("member", app="zinwe/1.8.0 (android; 40)")
        for path in (f"/api/notes/{note['id']}/ink/", f"/api/notes/{note['id']}/ink/thumb/"):
            self.assertEqual(old.get(path).status_code, 426)
        self.assertEqual(old.post(f"/api/notes/{note['id']}/files/", {}, format="json").status_code, 426)
        from rest_framework.test import APIClient

        anon = APIClient()
        self.assertEqual(anon.get(f"/api/notes/{note['id']}/ink/").status_code, 401)
        self.assertEqual(anon.post(f"/api/notes/{note['id']}/files/", {}, format="json").status_code, 401)


class NoteFilesPlanGateTests(MediaCase):
    """Review findings 1 / 11, OPEN for the lead: today a note's FILES ride on the chat file rules, so they need the
    plan's team chat module and the owner's "allow files" switch (registration, PC download routes), while notes
    themselves are on every plan (v19 §2). Every plan has team chat today (z_auth 0022), so this only bites when staff
    take the module off a plan. Pinned as it is, so the lead's choice (own gate, or a documented 403) is visible."""

    def drop_team_chat(self) -> None:
        from django.core.cache import cache

        from z_auth.models import Plan

        plan = Plan.objects.get(code="businesses")
        plan.modules = [m for m in plan.modules if m != "team_chat"]
        plan.save(update_fields=["modules"])
        cache.clear()

    def test_without_team_chat_notes_work_and_their_files_are_plan_feature(self) -> None:
        note = self.shared_with_karan()
        f = self.pc_file(self.karan, thumb=JPEG)
        self.assertEqual(self.add_file(self.device, note["id"], f).status_code, 200)
        self.drop_team_chat()
        self.assertEqual(self.owner.get(f"/api/notes/{note['id']}/").status_code, 200)  # notes: every plan
        self.assertEqual(self.make(self.device, title="Still works")["title"], "Still works")
        for client, path in ((self.device, "/api/devices/chat/files/"), (self.owner, "/api/chat/files/")):
            with self.subTest(path=path):
                r = client.post(path, {"name": "a.pdf", "size": 10, "local_ref": "C:/a.pdf",
                                       "browser_id": "tab1"}, format="json")
                self.assertEqual((r.status_code, r.json()["code"]), (403, "plan_feature"))
        r = self.device.post(f"/api/devices/chat/files/{f.pk}/ticket/")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "plan_feature"))

    def test_the_owner_switching_files_off_stops_new_note_files(self) -> None:
        from z_chat.models import ChatSettings

        ChatSettings.objects.update_or_create(owner=self.a.owner, defaults={"allow_files": False})
        r = self.device.post("/api/devices/chat/files/", {"name": "a.pdf", "size": 10, "local_ref": "C:/a.pdf"},
                             format="json")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["detail"], files.SHARING_OFF)
