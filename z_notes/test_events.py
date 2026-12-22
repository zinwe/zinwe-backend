"""BD2 (NOTE-01, BE-01): `note.upsert` / `note.removed` / `note.state` live events, the Secret card cut, scrubs and
the guards (d) audience and (e) `fields` key (specs/v19.md §7, S5)."""
from __future__ import annotations

from django.db import transaction

from z_live.publish import LiveRuleBroken, emit

from . import events
from ._testing import NotesCase
from .access import audience
from .models import Note


class UpsertTests(NotesCase):
    def test_recipients_are_the_audience_and_data_is_the_rest_shape(self) -> None:
        note = self.make(self.owner, title="Plan", share={"mode": "people", "member_ids": [self.karan.pk]})
        rows = self.live_rows(type="note.upsert", ref=f"note:{note['id']}")
        self.assertEqual(sorted(r.recipient for r in rows), sorted([f"o{self.a.owner.pk}", f"m{self.karan.pk}"]))
        for row in rows:
            self.assertEqual(row.data["note_id"], note["id"])
            self.assertEqual(row.data["rev"], 1)
            self.assertEqual(row.data["reason"], "created")
            self.assertEqual(row.data["actor"], {"kind": "owner", "member_id": None, "name": "Ananya"})
            self.assertFalse(row.fetch)
        karan_row = next(r for r in rows if r.recipient == f"m{self.karan.pk}")
        rest = self.member.get(f"/api/notes/{note['id']}/").json()
        self.assertEqual(karan_row.data["note"], rest)  # the event never shows more than REST
        owner_row = next(r for r in rows if r.recipient.startswith("o"))
        self.assertEqual(owner_row.data["note"]["share"]["member_ids"], [self.karan.pk])

    def test_private_member_note_never_reaches_the_owner(self) -> None:
        note = self.make(self.member, title="Mine")
        self.assertEqual([r.recipient for r in self.live_rows(ref=f"note:{note['id']}")], [f"m{self.karan.pk}"])

    def test_edit_tick_and_share_reasons(self) -> None:
        note = self.make(self.owner, kind="checklist", items=[{"text": "a"}], share={"mode": "team", "can_edit": True})
        url = f"/api/notes/{note['id']}/"
        self.member.patch(url, {"title": "B"}, format="json")
        self.member.post(f"{url}items/{note['items'][0]['id']}/", {"done": True}, format="json")
        self.owner.patch(url, {"share": {"mode": "team", "can_edit": False}}, format="json")
        reasons = [r.data["reason"] for r in self.live_rows(type="note.upsert", recipient=f"m{self.priya.pk}")]
        self.assertEqual(reasons, ["created", "edited", "ticked", "shared"])
        revs = [r.data["rev"] for r in self.live_rows(type="note.upsert", recipient=f"m{self.priya.pk}")]
        self.assertEqual(revs, [1, 2, 3, 4])

    def test_secret_note_events_are_always_cut(self) -> None:
        note = self.secret(share={"mode": "team"})
        rows = self.live_rows(type="note.upsert", ref=f"note:{note['id']}")
        self.assertGreaterEqual(len(rows), 3)
        for row in rows:
            self.assertTrue(row.fetch)
            self.assertEqual(row.data, {"note_id": note["id"], "rev": 1, "title": "Bank login"})

    def test_big_notes_are_cut_to_ids(self) -> None:
        note = self.make(self.owner, body="x" * 17_000, share={"mode": "team"})
        for row in self.live_rows(type="note.upsert", ref=f"note:{note['id']}"):
            self.assertTrue(row.fetch)
            self.assertEqual(row.data, {"note_id": note["id"], "rev": 1})

    def test_state_goes_to_the_viewer_only(self) -> None:
        note = self.make(self.owner, share={"mode": "team"})
        self.member.put(f"/api/notes/{note['id']}/state/", {"pinned": True}, format="json")
        rows = self.live_rows(type="note.state")
        self.assertEqual([r.recipient for r in rows], [f"m{self.karan.pk}"])
        self.assertEqual(set(rows[0].data), {"note_id", "pinned", "updated_at"})
        self.assertTrue(rows[0].data["pinned"])


class RemovedTests(NotesCase):
    def test_delete_tells_the_audience_and_scrubs_earlier_rows(self) -> None:
        note = self.make(self.owner, title="Salary list", body="secret-ish words", share={"mode": "team"})
        self.owner.delete(f"/api/notes/{note['id']}/")
        removed = self.live_rows(type="note.removed")
        self.assertEqual(sorted(r.recipient for r in removed),
                         sorted([f"o{self.a.owner.pk}", f"m{self.karan.pk}", f"m{self.priya.pk}"]))
        self.assertEqual(removed[0].data, {"note_id": note["id"], "rev": 2, "reason": "deleted"})
        for row in self.live_rows(type="note.upsert", ref=f"note:{note['id']}"):
            self.assertIsNone(row.data["note"])
        self.assertNotIn("Salary list", str([r.data for r in self.live_rows()]))

    def test_secret_title_is_scrubbed_on_delete(self) -> None:
        note = self.secret(share={"mode": "team"})
        self.owner.delete(f"/api/notes/{note['id']}/")
        for row in self.live_rows(type="note.upsert", ref=f"note:{note['id']}"):
            self.assertEqual(row.data["title"], "")

    def test_unshare_removes_and_scrubs_only_for_those_who_lost_it(self) -> None:
        note = self.make(self.owner, title="Bonus plan",
                         share={"mode": "people", "member_ids": [self.karan.pk, self.priya.pk]})
        self.owner.patch(f"/api/notes/{note['id']}/", {"share": {"mode": "people", "member_ids": [self.priya.pk]}},
                         format="json")
        removed = self.live_rows(type="note.removed")
        self.assertEqual([r.recipient for r in removed], [f"m{self.karan.pk}"])
        self.assertEqual(removed[0].data["reason"], "unshared")
        karan_rows = self.live_rows(type="note.upsert", recipient=f"m{self.karan.pk}")
        self.assertTrue(all(r.data["note"] is None for r in karan_rows))
        priya_rows = self.live_rows(type="note.upsert", recipient=f"m{self.priya.pk}")
        self.assertTrue(all(r.data["note"] is not None for r in priya_rows))
        self.assertEqual(priya_rows[-1].data["reason"], "shared")


class GuardTests(NotesCase):
    def test_guard_d_raises_for_a_row_outside_the_audience(self) -> None:
        note = self.make(self.member, title="Mine")
        row = Note.objects.get(pk=note["id"])
        with self.assertRaises(LiveRuleBroken), transaction.atomic():
            events.note_upsert(row, "edited", None, subjects=[f"o{self.a.owner.pk}"])
        with self.assertRaises(LiveRuleBroken), transaction.atomic():
            events.note_state(row, f"m{self.priya.pk}", True, row.updated_at)
        self.assertEqual(audience(row), [f"m{self.karan.pk}"])

    def test_guard_e_raises_on_a_fields_key_anywhere(self) -> None:
        for data in ({"fields": {"password": "x"}}, {"note": {"secret": {"fields": ["password"]}}},
                     {"list": [{"fields": 1}]}):
            with self.assertRaises(LiveRuleBroken), transaction.atomic():
                emit(self.a.owner.pk, "note.upsert", [f"o{self.a.owner.pk}"], lambda _s, d=data: d, ref="note:1")

    def test_guard_e_in_production_drops_the_row(self) -> None:
        from django.test import override_settings

        with override_settings(ZINWE_LIVE_STRICT=False), transaction.atomic():
            written = emit(self.a.owner.pk, "note.upsert", [f"o{self.a.owner.pk}"],
                           lambda _s: {"fields": {"password": "x"}}, ref="note:1")
        self.assertEqual(written, 0)
        self.assertEqual(self.live_rows(ref="note:1"), [])

    def test_note_json_never_has_a_fields_key(self) -> None:
        note = self.secret()
        body = self.owner.get(f"/api/notes/{note['id']}/").json()
        self.assertNotIn("fields", body["secret"])
        self.assertEqual(body["secret"]["field_names"], ["username", "password", "url", "notes"])
