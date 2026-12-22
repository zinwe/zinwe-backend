"""BD1 (NOTE-01, NOTE-02, BE-08): `/api/notes/` CRUD, sharing / audience, pins, search, tombstones, limits
(specs/v19.md §3, S5, S6)."""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.db import IntegrityError, transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_apps.models import AppVersionRule
from z_auth.models import User
from z_devices.models import Member

from . import services
from ._testing import NotesCase
from .access import audience
from .models import Note, NoteItem, NoteRemoval, NoteShare


class CreateReadTests(NotesCase):
    def test_owner_creates_a_text_note(self) -> None:
        body = self.make(self.owner, title="Lumen launch", body="Send the brief", client_id="n_owner_0001")
        self.assertEqual(body["kind"], "text")
        self.assertEqual(body["rev"], 1)
        self.assertEqual(body["created_by"], {"kind": "owner", "member_id": None, "name": "Ananya"})
        self.assertEqual(body["created_via"], "dashboard")
        self.assertEqual(body["share"], {"mode": "private", "owner": False, "member_ids": [], "can_edit": False})
        self.assertEqual(body["me"], {"mine": True, "can_edit": True, "pinned": False})
        self.assertFalse(body["deleted"])
        self.assertIsNone(body["secret"])
        for key in ("id", "title", "body", "items", "link", "ink", "files", "source", "client_id", "created_at",
                    "updated_at"):
            self.assertIn(key, body)

    def test_created_via_defaults_per_caller(self) -> None:
        self.assertEqual(self.make(self.device)["created_via"], "windows")
        self.assertEqual(self.make(self.member)["created_via"], "android")  # session platform android
        self.assertEqual(self.make(self.client_for("owner", app="extension/1.9.0 (chrome; 3)"))["created_via"],
                         "extension")
        self.assertEqual(self.make(self.owner, created_via="voice")["created_via"], "voice")
        response = self.owner.post("/api/notes/", {"kind": "text", "created_via": "fax"}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("created_via", response.json())

    def test_checklist_with_items(self) -> None:
        body = self.make(self.member, kind="checklist", title="Launch",
                         items=[{"text": "Send logo files", "done": True}, {"text": "Book the room"}])
        self.assertEqual([i["text"] for i in body["items"]], ["Send logo files", "Book the room"])
        self.assertTrue(body["items"][0]["done"])
        self.assertEqual(body["items"][0]["done_by"]["member_id"], self.karan.pk)
        self.assertIsNotNone(body["items"][0]["done_at"])
        self.assertIsNone(body["items"][1]["done_by"])

    def test_items_only_on_a_checklist(self) -> None:
        response = self.owner.post("/api/notes/", {"kind": "text", "items": [{"text": "x"}]}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("items", response.json())

    def test_retry_with_the_same_client_id_returns_the_note(self) -> None:
        for client in (self.owner, self.member):
            first = client.post("/api/notes/", {"kind": "text", "title": "Once", "client_id": "n_retry_001"},
                                format="json")
            again = client.post("/api/notes/", {"kind": "text", "title": "Twice", "client_id": "n_retry_001"},
                                format="json")
            self.assertEqual(first.status_code, 201)
            self.assertEqual(again.status_code, 200)
            self.assertEqual(again.json()["id"], first.json()["id"])
            self.assertEqual(again.json()["title"], "Once")
        # owner's and Karan's client ids live apart
        self.assertEqual(Note.objects.filter(client_id="n_retry_001").count(), 2)

    def test_retry_after_delete_returns_the_tombstone(self) -> None:
        note = self.make(self.owner, client_id="n_gone_0001")
        self.assertEqual(self.owner.delete(f"/api/notes/{note['id']}/").status_code, 204)
        again = self.owner.post("/api/notes/", {"kind": "text", "client_id": "n_gone_0001"}, format="json")
        self.assertEqual(again.status_code, 200)
        self.assertTrue(again.json()["deleted"])
        self.assertEqual(again.json()["id"], note["id"])

    def test_two_partial_constraints_keep_owner_and_member_rows_unique(self) -> None:
        Note.objects.create(owner=self.a.owner, kind="text", created_by_kind="owner", created_via="dashboard",
                            client_id="dup_client_1")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Note.objects.create(owner=self.a.owner, kind="text", created_by_kind="owner", created_via="dashboard",
                                client_id="dup_client_1")
        Note.objects.create(owner=self.a.owner, kind="text", created_by_kind="member", created_by_member=self.karan,
                            created_via="android", client_id="dup_client_1")
        with self.assertRaises(IntegrityError), transaction.atomic():
            Note.objects.create(owner=self.a.owner, kind="text", created_by_kind="member",
                                created_by_member=self.karan, created_via="android", client_id="dup_client_1")
        # blank client ids never collide
        for _ in range(2):
            Note.objects.create(owner=self.a.owner, kind="text", created_by_kind="owner", created_via="dashboard")

    def test_limits_and_plain_errors(self) -> None:
        cases = [
            ({"kind": "text", "title": "x" * 201}, "title"),
            ({"kind": "text", "body": "x" * 20_001}, "body"),
            ({"kind": "checklist", "items": [{"text": "a"}] * 201}, "items"),
            ({"kind": "checklist", "items": [{"text": "a" * 501}]}, "items"),
            ({"kind": "text", "client_id": "short"}, "client_id"),
            ({"kind": "text", "client_id": "has space here"}, "client_id"),
            ({"kind": "poem"}, "kind"),
            ({"kind": "link", "link": {"url": "javascript:alert(1)"}}, "link"),
            ({"kind": "link", "link": {"url": "data:text/html,hi"}}, "link"),
            ({"kind": "link", "link": {"url": "https://x.example/" + "a" * 2000}}, "link"),
            ({"kind": "text", "share": {"mode": "people", "member_ids": [self.b.member.pk]}}, "share"),
            ({"kind": "text", "share": {"mode": "people", "member_ids": []}}, "share"),
            ({"kind": "text", "source": "web"}, "source"),
        ]
        for body, field in cases:
            response = self.owner.post("/api/notes/", body, format="json")
            self.assertEqual(response.status_code, 400, (body, response.content))
            self.assertIn(field, response.json(), body)
        # the value is never echoed back
        response = self.owner.post("/api/notes/", {"kind": "link", "link": {"url": "javascript:PLANTED"}},
                                   format="json")
        self.assertNotIn(b"PLANTED", response.content)

    def test_5000_live_notes_per_creator(self) -> None:
        with mock.patch.object(services, "LIVE_NOTES_MAX", 2):
            self.make(self.member)
            self.make(self.member)
            response = self.member.post("/api/notes/", {"kind": "text"}, format="json")
            self.assertEqual(response.status_code, 400)
            self.make(self.owner)  # another creator still can

    def test_not_in_audience_is_404_on_every_route(self) -> None:
        note = self.make(self.owner, kind="checklist", items=[{"text": "a"}])
        item = note["items"][0]["id"]
        for client in (self.member, self.device, self.client_for("other"), self.client_for("other_owner")):
            self.assertEqual(client.get(f"/api/notes/{note['id']}/").status_code, 404)
            self.assertEqual(client.patch(f"/api/notes/{note['id']}/", {"title": "x"}, format="json").status_code,
                             404)
            self.assertEqual(client.delete(f"/api/notes/{note['id']}/").status_code, 404)
            self.assertEqual(client.post(f"/api/notes/{note['id']}/items/{item}/", {"done": True},
                                         format="json").status_code, 404)
            self.assertEqual(client.put(f"/api/notes/{note['id']}/state/", {"pinned": True},
                                        format="json").status_code, 404)
        self.assertEqual(self.owner.get("/api/notes/999999/").json(), {"detail": "Note not found."})

    def test_link_note_gets_a_server_made_icon(self) -> None:
        import base64
        import io

        from PIL import Image

        png = io.BytesIO()
        Image.new("RGBA", (300, 300), (242, 106, 10, 255)).save(png, format="PNG")
        uri = "data:image/png;base64," + base64.b64encode(png.getvalue()).decode()
        with mock.patch.object(services, "fetch_link_card", return_value={"title": "Lumen brief", "icon": uri}):
            body = self.make(self.member, kind="link", link={"url": "https://lumen.example/brief"})
        self.assertEqual(body["link"]["title"], "Lumen brief")
        self.assertEqual(body["link"]["site"], "lumen.example")
        self.assertTrue(body["link"]["icon"].startswith("data:image/png;base64,"))
        icon = base64.b64decode(body["link"]["icon"].split(",", 1)[1])
        self.assertLessEqual(len(icon), 8 * 1024)
        with Image.open(io.BytesIO(icon)) as img:
            self.assertEqual(img.format, "PNG")
            self.assertLessEqual(max(img.size), 64)

    def test_svg_and_broken_icons_are_refused(self) -> None:
        svg = "data:image/svg+xml;base64," + __import__("base64").b64encode(b"<svg/>").decode()
        self.assertIsNone(services.icon_png(svg))
        self.assertIsNone(services.icon_png("data:image/png;base64,bm90IGFuIGltYWdl"))
        self.assertIsNone(services.icon_png(""))
        with mock.patch.object(services, "fetch_link_card", return_value={"title": "T", "icon": svg}):
            body = self.make(self.owner, kind="link", link={"url": "https://x.example/", "title": "Mine"})
        self.assertIsNone(body["link"]["icon"])
        self.assertEqual(body["link"]["title"], "Mine")  # the client's words win

    def test_link_fetch_goes_through_the_d9_preview(self) -> None:
        from z_chat import preview

        answer = preview.Answer(200, {"title": "T", "site": "x.example", "icon": ""})
        with mock.patch.object(preview, "preview", return_value=answer) as fetch:
            self.make(self.owner, kind="link", link={"url": "https://x.example/a"})
        fetch.assert_called_once_with("https://x.example/a")
        with mock.patch.object(preview, "preview", side_effect=RuntimeError("down")):
            body = self.make(self.owner, kind="link", link={"url": "https://x.example/b"})
        self.assertIsNone(body["link"]["icon"])  # a failed fetch never stops a save

    def test_version_gate_covers_notes(self) -> None:
        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="1.9.0")
        client = self.client_for("member", app="zinwe/1.8.0 (android; 40)")
        response = client.get("/api/notes/")
        self.assertEqual(response.status_code, 426)
        self.assertEqual(response.json()["code"], "update_required")
        self.assertEqual(self.client_for("member", app="zinwe/1.9.0 (android; 41)").get("/api/notes/").status_code,
                         200)

    def test_session_cookie_is_never_a_credential(self) -> None:
        client = APIClient()
        client.force_login(self.a.owner)
        self.assertIn(client.get("/api/notes/").status_code, (401, 403))

    def test_staff_token_sees_only_its_own_account(self) -> None:
        self.make(self.owner, title="Company A only", share={"mode": "team"})
        staff = User.objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=staff).key}")
        self.assertEqual(client.get("/api/notes/").json()["results"], [])

    def test_consent_gate(self) -> None:
        from z_apps._testing import make_session

        _, token = make_session(self.karan, consent_version="", consent_at=None)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Member {token}")
        response = client.get("/api/notes/")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "consent_required")


class SharingTests(NotesCase):
    def ids(self, client: APIClient) -> set[int]:
        return {n["id"] for n in client.get("/api/notes/").json()["results"]}

    def test_private_member_note_is_never_the_owners(self) -> None:
        note = self.make(self.member, title="Mine only")
        self.assertIn(note["id"], self.ids(self.member))
        self.assertIn(note["id"], self.ids(self.device))  # Karan's PC is Karan
        self.assertNotIn(note["id"], self.ids(self.owner))
        self.assertNotIn(note["id"], self.ids(self.priya_client))
        self.assertEqual(self.owner.get(f"/api/notes/{note['id']}/").status_code, 404)
        self.assertEqual(audience(self.note(note["id"])), [f"m{self.karan.pk}"])

    def test_people_share_with_or_without_the_owner(self) -> None:
        to_priya = self.make(self.member, share={"mode": "people", "member_ids": [self.priya.pk]})
        self.assertIn(to_priya["id"], self.ids(self.priya_client))
        self.assertNotIn(to_priya["id"], self.ids(self.owner))
        both = self.make(self.member, share={"mode": "people", "owner": True, "member_ids": [self.priya.pk]})
        self.assertIn(both["id"], self.ids(self.owner))
        only_owner = self.make(self.member, share={"mode": "people", "owner": True})
        self.assertIn(only_owner["id"], self.ids(self.owner))
        self.assertNotIn(only_owner["id"], self.ids(self.priya_client))

    def test_team_share_reaches_everyone_now_and_later(self) -> None:
        note = self.make(self.priya_client, share={"mode": "team"})
        for client in (self.owner, self.member, self.device, self.priya_client):
            self.assertIn(note["id"], self.ids(client))
        self.assertNotIn(note["id"], self.ids(self.client_for("other")))
        later = Member.objects.create(owner=self.a.owner, name="Late Joiner", email="late@acme.in")
        self.assertIn(f"m{later.pk}", audience(self.note(note["id"])))

    def test_member_ids_only_for_the_creator(self) -> None:
        note = self.make(self.owner, share={"mode": "people", "member_ids": [self.karan.pk, self.priya.pk]})
        self.assertEqual(note["share"]["member_ids"], sorted([self.karan.pk, self.priya.pk]))
        seen = self.member.get(f"/api/notes/{note['id']}/").json()
        self.assertEqual(seen["share"]["member_ids"], [])
        self.assertTrue(seen["share"]["shared_with_me"])
        self.assertFalse(seen["me"]["mine"])
        self.assertFalse(seen["me"]["can_edit"])

    def test_read_only_unless_can_edit(self) -> None:
        note = self.make(self.owner, kind="checklist", items=[{"text": "a"}],
                         share={"mode": "people", "member_ids": [self.karan.pk]})
        url = f"/api/notes/{note['id']}/"
        response = self.member.patch(url, {"title": "Changed"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "read_only")
        tick = self.member.post(f"{url}items/{note['items'][0]['id']}/", {"done": True}, format="json")
        self.assertEqual(tick.status_code, 403)
        self.owner.patch(url, {"share": {"mode": "people", "member_ids": [self.karan.pk], "can_edit": True}},
                         format="json")
        self.assertEqual(self.member.patch(url, {"title": "Changed"}, format="json").status_code, 200)
        self.assertEqual(self.member.post(f"{url}items/{note['items'][0]['id']}/", {"done": True},
                                          format="json").status_code, 200)

    def test_only_the_creator_changes_sharing_or_deletes(self) -> None:
        note = self.make(self.owner, share={"mode": "team", "can_edit": True})
        url = f"/api/notes/{note['id']}/"
        response = self.member.patch(url, {"share": {"mode": "private"}}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json(), {"code": "not_creator",
                                           "detail": "Only the person who made this note can change who sees it."})
        self.assertEqual(self.member.delete(url).status_code, 403)
        self.assertEqual(self.member.patch(url, {"title": "Editors may edit"}, format="json").status_code, 200)

    def test_removed_member_loses_access_at_once(self) -> None:
        note = self.make(self.owner, share={"mode": "people", "member_ids": [self.priya.pk]})
        self.assertEqual(self.priya_client.get(f"/api/notes/{note['id']}/").status_code, 200)
        Member.objects.filter(pk=self.priya.pk).update(is_active=False)
        self.assertNotIn(f"m{self.priya.pk}", audience(self.note(note["id"])))
        # the session itself is refused now (member_inactive); the device path too
        self.assertEqual(self.priya_client.get(f"/api/notes/{note['id']}/").status_code, 401)

    def test_member_moved_to_another_company_drops_out(self) -> None:
        note = self.make(self.owner, share={"mode": "team"})
        Member.objects.filter(pk=self.priya.pk).update(owner=self.b.owner)
        self.assertNotIn(f"m{self.priya.pk}", audience(self.note(note["id"])))

    def test_left_members_shared_notes_stay_and_the_owner_manages_them(self) -> None:
        shared = self.make(self.priya_client, title="Handover", share={"mode": "people", "member_ids": [self.karan.pk]})
        private = self.make(self.priya_client, title="Diary")
        Member.objects.filter(pk=self.priya.pk).update(is_active=False)
        ids = self.ids(self.owner)
        self.assertIn(shared["id"], ids)
        self.assertNotIn(private["id"], ids)  # never the owner's, even after leaving
        url = f"/api/notes/{shared['id']}/"
        self.assertEqual(self.owner.patch(url, {"title": "Handover (kept)"}, format="json").status_code, 200)
        self.assertEqual(self.owner.patch(url, {"share": {"mode": "team"}}, format="json").status_code, 200)
        self.assertEqual(self.member.delete(url).status_code, 403)
        self.assertEqual(self.owner.delete(url).status_code, 204)
        self.assertEqual(self.owner.delete(f"/api/notes/{private['id']}/").status_code, 404)

    def test_unshare_leaves_a_removal_tombstone_for_syncs(self) -> None:
        note = self.make(self.owner, share={"mode": "people", "member_ids": [self.karan.pk, self.priya.pk]})
        since = (timezone.now() - timedelta(minutes=1)).isoformat()
        self.owner.patch(f"/api/notes/{note['id']}/", {"share": {"mode": "people", "member_ids": [self.priya.pk]}},
                         format="json")
        self.assertTrue(NoteRemoval.objects.filter(note_id=note["id"], subject=f"m{self.karan.pk}").exists())
        sync = self.member.get("/api/notes/", {"changed_since": since}).json()["results"]
        gone = [n for n in sync if n["id"] == note["id"]]
        self.assertEqual(len(gone), 1)
        self.assertTrue(gone[0]["deleted"])
        self.assertEqual(gone[0]["reason"], "unshared")
        self.assertNotIn("title", gone[0])
        # shared again: the old tombstone goes
        self.owner.patch(f"/api/notes/{note['id']}/", {"share": {"mode": "team"}}, format="json")
        self.assertFalse(NoteRemoval.objects.filter(note_id=note["id"], subject=f"m{self.karan.pk}").exists())


class EditTests(NotesCase):
    def test_if_rev_conflict(self) -> None:
        note = self.make(self.owner, title="A")
        url = f"/api/notes/{note['id']}/"
        ok = self.owner.patch(url, {"title": "B", "if_rev": 1}, format="json")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["rev"], 2)
        clash = self.owner.patch(url, {"title": "C", "if_rev": 1}, format="json")
        self.assertEqual(clash.status_code, 409)
        self.assertEqual(clash.json()["code"], "conflict")
        self.assertEqual(clash.json()["note"]["title"], "B")

    def test_items_replace_keeps_ticks_by_id(self) -> None:
        note = self.make(self.owner, kind="checklist", items=[{"text": "a", "done": True}, {"text": "b"}],
                         share={"mode": "team", "can_edit": True})
        a, b = note["items"]
        body = self.member.patch(f"/api/notes/{note['id']}/", {"items": [
            {"id": b["id"], "text": "b2"}, {"id": a["id"], "text": "a"}, {"text": "c", "done": True}]},
            format="json").json()
        self.assertEqual([i["text"] for i in body["items"]], ["b2", "a", "c"])
        self.assertEqual([i["done"] for i in body["items"]], [False, True, True])
        self.assertEqual(body["items"][1]["done_by"]["kind"], "owner")  # Karan didn't tick it
        self.assertEqual(body["items"][2]["done_by"]["member_id"], self.karan.pk)
        self.assertEqual(NoteItem.objects.filter(note_id=note["id"]).count(), 3)
        foreign = self.member.patch(f"/api/notes/{note['id']}/", {"items": [{"id": 10**9, "text": "x"}]},
                                    format="json").json()
        self.assertEqual([i["text"] for i in foreign["items"]], ["x"])  # an unknown id is a new item

    def test_two_people_tick_without_conflict(self) -> None:
        note = self.make(self.owner, kind="checklist", items=[{"text": "a"}, {"text": "b"}],
                         share={"mode": "team", "can_edit": True})
        a, b = (i["id"] for i in note["items"])
        r1 = self.member.post(f"/api/notes/{note['id']}/items/{a}/", {"done": True}, format="json")
        r2 = self.priya_client.post(f"/api/notes/{note['id']}/items/{b}/", {"done": True}, format="json")
        self.assertEqual((r1.status_code, r2.status_code), (200, 200))
        self.assertEqual([i["done"] for i in r2.json()["items"]], [True, True])
        self.assertEqual(r2.json()["rev"], 3)
        self.assertEqual(self.member.post(f"/api/notes/{note['id']}/items/{10**9}/", {"done": True},
                                          format="json").status_code, 404)
        self.assertEqual(self.member.post(f"/api/notes/{note['id']}/items/{a}/", {"done": "yes"},
                                          format="json").status_code, 400)

    def test_pins_are_per_person(self) -> None:
        note = self.make(self.owner, share={"mode": "team"})
        other = self.make(self.owner, share={"mode": "team"})
        response = self.member.put(f"/api/notes/{note['id']}/state/", {"pinned": True}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["pinned"], True)
        self.assertEqual(set(response.json()), {"note_id", "pinned", "updated_at"})
        mine = self.member.get("/api/notes/").json()["results"]
        self.assertEqual(mine[0]["id"], note["id"])  # my pinned first
        self.assertTrue(mine[0]["me"]["pinned"])
        theirs = self.owner.get("/api/notes/").json()["results"]
        self.assertEqual(theirs[0]["id"], other["id"])  # newest first for the owner, no pin
        self.assertFalse(any(n["me"]["pinned"] for n in theirs))
        self.assertEqual([n["id"] for n in self.member.get("/api/notes/", {"pinned": "1"}).json()["results"]],
                         [note["id"]])
        self.assertEqual(self.note(note["id"]).rev, 1)  # a pin is not a change of the note

    def test_delete_is_soft_and_blanks_the_text(self) -> None:
        note = self.make(self.owner, kind="checklist", title="Gone soon", body="words", items=[{"text": "a"}])
        self.assertEqual(self.owner.delete(f"/api/notes/{note['id']}/").status_code, 204)
        row = self.note(note["id"])
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual((row.title, row.body, row.search_text), ("", "", ""))
        self.assertFalse(NoteItem.objects.filter(note=row).exists())
        self.assertEqual(self.owner.get(f"/api/notes/{note['id']}/").status_code, 404)
        self.assertNotIn(note["id"], {n["id"] for n in self.owner.get("/api/notes/").json()["results"]})


class ListTests(NotesCase):
    def test_search_scope_and_kind(self) -> None:
        a = self.make(self.owner, title="Invoice for Lumen", share={"mode": "team"})
        b = self.make(self.member, kind="checklist", title="Trip", items=[{"text": "Pack the INVOICE folder"}])
        self.make(self.member, title="Nothing here")
        link_card = {"title": "", "icon": ""}
        with mock.patch.object(services, "fetch_link_card", return_value=link_card):
            c = self.make(self.member, kind="link", link={"url": "https://invoices.example/x"})
        found = {n["id"] for n in self.member.get("/api/notes/", {"q": "invoice"}).json()["results"]}
        self.assertEqual(found, {a["id"], b["id"], c["id"]})
        mine = {n["id"] for n in self.member.get("/api/notes/", {"q": "invoice", "scope": "mine"}).json()["results"]}
        self.assertEqual(mine, {b["id"], c["id"]})
        shared = self.member.get("/api/notes/", {"q": "invoice", "scope": "shared"}).json()["results"]
        self.assertEqual({n["id"] for n in shared}, {a["id"]})
        links = self.member.get("/api/notes/", {"kind": "link"}).json()["results"]
        self.assertEqual([n["id"] for n in links], [c["id"]])
        for bad in ({"q": "x"}, {"q": "x" * 101}, {"scope": "everyone"}, {"kind": "poem"}, {"limit": "many"},
                    {"cursor": "nope"}, {"changed_since": "yesterday"}):
            self.assertEqual(self.member.get("/api/notes/", bad).status_code, 400, bad)

    def test_keyset_cursor_walks_every_note_once(self) -> None:
        made = [self.make(self.owner, title=f"N{i}")["id"] for i in range(7)]
        self.owner.put(f"/api/notes/{made[2]}/state/", {"pinned": True}, format="json")
        seen, cursor, stamps = [], None, set()
        while True:
            params = {"limit": 3, **({"cursor": cursor} if cursor else {})}
            page = self.owner.get("/api/notes/", params).json()
            seen += [n["id"] for n in page["results"]]
            stamps.add(page["server_time"])
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(seen[0], made[2])
        self.assertEqual(sorted(seen), sorted(made))
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(len(stamps), 1)  # one server_time per walk

    def test_server_time_is_ten_seconds_back(self) -> None:
        page = self.owner.get("/api/notes/").json()
        from django.utils.dateparse import parse_datetime

        lag = timezone.now() - parse_datetime(page["server_time"])
        self.assertGreaterEqual(lag, timedelta(seconds=10))
        self.assertLess(lag, timedelta(seconds=30))

    def test_changed_since_adds_tombstones_and_refuses_old_syncs(self) -> None:
        keep = self.make(self.owner, title="Keep", share={"mode": "team"})
        gone = self.make(self.owner, title="Gone", share={"mode": "team"})
        since = timezone.now().isoformat()
        self.owner.delete(f"/api/notes/{gone['id']}/")
        full = {n["id"] for n in self.member.get("/api/notes/").json()["results"]}
        self.assertEqual(full, {keep["id"]})
        sync = {n["id"]: n for n in self.member.get("/api/notes/", {"changed_since": since}).json()["results"]}
        self.assertTrue(sync[gone["id"]]["deleted"])
        self.assertEqual(sync[gone["id"]]["reason"], "deleted")
        self.assertNotIn(keep["id"], sync)  # older than changed_since
        old = (timezone.now() - timedelta(days=91)).isoformat()
        response = self.member.get("/api/notes/", {"changed_since": old})
        self.assertEqual(response.status_code, 400)
        self.assertIn("changed_since", response.json())

    def test_sync_pages_through_notes_then_removals(self) -> None:
        notes = [self.make(self.owner, share={"mode": "people", "member_ids": [self.karan.pk]})["id"]
                 for _ in range(3)]
        since = (timezone.now() - timedelta(seconds=5)).isoformat()
        for note_id in notes:
            self.owner.patch(f"/api/notes/{note_id}/", {"share": {"mode": "private"}}, format="json")
        self.make(self.owner, share={"mode": "team"})
        seen, cursor = [], None
        while True:
            params = {"changed_since": since, "limit": 2, **({"cursor": cursor} if cursor else {})}
            page = self.member.get("/api/notes/", params).json()
            seen += page["results"]
            cursor = page["next_cursor"]
            if not cursor:
                break
        removed = sorted(n["id"] for n in seen if n.get("reason") == "unshared")
        self.assertEqual(removed, sorted(notes))
        self.assertEqual(len([n for n in seen if not n["deleted"]]), 1)

    def test_list_answers_in_a_fixed_number_of_queries(self) -> None:
        for i in range(3):
            self.make(self.owner, kind="checklist", items=[{"text": "a"}, {"text": "b"}], share={"mode": "team"})
        with self.assertNumQueries(5):
            self.member.get("/api/notes/")
        for i in range(10):
            self.make(self.owner, kind="checklist", items=[{"text": "a"}, {"text": "b"}], share={"mode": "team"})
        with self.assertNumQueries(5):
            self.member.get("/api/notes/")


@override_settings(ZINWE_LIVE_DEFAULT="off")
class LiveOffTests(NotesCase):
    def test_notes_work_with_live_off(self) -> None:
        from z_live.models import LiveEvent

        note = self.make(self.owner, share={"mode": "team"})
        self.assertEqual(self.member.get(f"/api/notes/{note['id']}/").status_code, 200)
        self.assertFalse(LiveEvent.objects.filter(type__startswith="note.").exists())


class ShareRowsTests(NotesCase):
    def test_share_rows_follow_the_mode(self) -> None:
        note = self.make(self.owner, share={"mode": "people", "member_ids": [self.karan.pk, self.priya.pk]})
        self.assertEqual(NoteShare.objects.filter(note_id=note["id"]).count(), 2)
        self.owner.patch(f"/api/notes/{note['id']}/", {"share": {"mode": "team"}}, format="json")
        self.assertEqual(NoteShare.objects.filter(note_id=note["id"]).count(), 0)
        body = self.owner.get(f"/api/notes/{note['id']}/").json()
        self.assertEqual(body["share"]["mode"], "team")
        self.assertTrue(body["share"]["owner"])
