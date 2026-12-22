"""
Review fixes for the v1.9 notes backend (wave 9 of lane be-notes, BD1-BD3): typed `source`, 400 (never 500) for
unhashable values and hand-made cursors, retries scoped to the caller's own notes, the PATCH link fetch outside the
row lock, `expires` restarting on every card change, one removal reason, wiped plain columns, the reveal audience
re-checked under the lock, the race-free DEK retirement (S8) and the 30-day purge of a left member's private notes
(§3.3 Q3).
"""
from __future__ import annotations

import base64
import json
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.utils import timezone

from z_devices import services as device_services
from z_devices.models import Member
from z_live.models import LiveEvent

from . import crypto, jobs, secrets, services
from ._testing import NotesCase
from .models import CompanyKey, Note, NoteMemberOff, SecretCard, SecretReveal
from .viewer import Viewer

PLANTED = "Hunter2-Planted!"


def _cursor(data: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


class SourceTests(NotesCase):
    """Findings 1 / 14: `source` is {kind, id?, url?, title?} with typed values, nothing else."""

    def test_a_typed_source_is_kept_as_sent(self) -> None:
        body = self.make(self.owner, kind="link", link={"url": "https://lumen.example/brief"},
                         source={"kind": "web", "url": "https://lumen.example/brief", "title": "  Lumen brief "})
        self.assertEqual(body["source"], {"kind": "web", "url": "https://lumen.example/brief", "title": "Lumen brief"})
        line = self.make(self.owner, source={"kind": "chat_line", "id": 42})
        self.assertEqual(line["source"], {"kind": "chat_line", "id": 42})
        self.assertIsNone(self.make(self.owner, source={})["source"])
        long = self.make(self.owner, source={"kind": "page", "url": "https://x.example/", "title": "t" * 400})
        self.assertEqual(len(long["source"]["title"]), services.SOURCE_TITLE_MAX)

    def test_a_fields_key_or_any_other_shape_is_400_and_saves_nothing(self) -> None:
        bad = [
            {"kind": "web", "fields": {"password": PLANTED}},
            {"kind": "web", "url": "https://x.example/", "extra": 1},
            {"kind": ["web"]},
            {"kind": {"a": 1}},
            {"kind": "poem"},
            {"url": "https://x.example/"},
            {"kind": "web", "url": "javascript:alert(1)"},
            {"kind": "web", "url": ["https://x.example/"]},
            {"kind": "chat_line", "id": "7"},
            {"kind": "chat_line", "id": True},
            {"kind": "chat_line", "id": 0},
            {"kind": "web", "title": {"t": PLANTED}},
            ["web"],
        ]
        LiveEvent.objects.all().delete()
        for source in bad:
            response = self.owner.post("/api/notes/", {"kind": "text", "title": "T", "source": source}, format="json")
            self.assertEqual(response.status_code, 400, (source, response.content))
            self.assertIn("source", response.json())
            self.assertNotIn(PLANTED, response.content.decode())
        self.assertFalse(Note.objects.exists())
        self.assertFalse(LiveEvent.objects.exists())


class UnhashableValueTests(NotesCase):
    """Findings 2 / 11: a list or object where a word is expected is a 400 naming the field, never a 500."""

    def test_create_bodies(self) -> None:
        cases = [
            ({"kind": ["text"]}, "kind"),
            ({"kind": {"k": "text"}}, "kind"),
            ({"kind": "text", "share": {"mode": ["team"]}}, "share"),
            ({"kind": "text", "share": {"mode": {"m": 1}}}, "share"),
            ({"kind": "text", "created_via": ["windows"]}, "created_via"),
            ({"kind": "secret", "title": "S", "secret": {"type": ["login"], "fields": {"password": PLANTED}}},
             "secret"),
            ({"kind": "secret", "title": "S", "secret": {"type": "password", "fields": {"password": PLANTED},
                                                         "expires": ["1d"]}}, "secret"),
            ({"kind": "secret", "title": "S", "secret": {"type": "password", "fields": {"password": PLANTED},
                                                         "expires": {"d": 1}}}, "secret"),
        ]
        for body, field in cases:
            response = self.owner.post("/api/notes/", body, format="json")
            self.assertEqual(response.status_code, 400, (body, response.content))
            self.assertIn(field, response.json(), body)
            self.assertNotIn(PLANTED, response.content.decode())
        self.assertFalse(Note.objects.exists())

    def test_list_filters(self) -> None:
        for params in ({"kind": "poem"}, {"scope": "everyone"}):
            self.assertEqual(self.owner.get("/api/notes/", params).status_code, 400, params)
        with self.assertRaises(services.NoteRefused):
            services.list_notes(Viewer("owner", self.a.owner), kind=["text"])  # type: ignore[arg-type]
        with self.assertRaises(services.NoteRefused):
            services.list_notes(Viewer("owner", self.a.owner), scope={"s": 1})  # type: ignore[arg-type]

    def test_reveal_and_change_bodies(self) -> None:
        note = self.secret()
        url = f"/api/notes/{note['id']}/secret/reveal/"
        cases = [
            ({"purpose": ["show"]}, "purpose"),
            ({"purpose": {"p": "show"}}, "purpose"),
            ({"purpose": "show", "unlock": ["biometric"]}, "unlock"),
            ({"purpose": "show", "unlock": {"u": 1}}, "unlock"),
            ({"purpose": "show", "field": ["password"]}, "field"),
            ({"purpose": "show", "field": {"f": "password"}}, "field"),
        ]
        for body, field in cases:
            response = self.owner.post(url, body, format="json")
            self.assertEqual(response.status_code, 400, (body, response.content))
            self.assertIn(field, response.json(), body)
            self.assertNotIn(PLANTED, response.content.decode())
        self.assertFalse(SecretReveal.objects.exists())
        put = self.owner.put(f"/api/notes/{note['id']}/secret/", {"expires": ["7d"]}, format="json")
        self.assertEqual(put.status_code, 400, put.content)
        self.assertIn("secret", put.json())


class CursorTests(NotesCase):
    """Findings 3 / 11: every part of a cursor is checked; a hand-made one is the 400 `cursor` message."""

    def test_crafted_cursors_are_400(self) -> None:
        now = timezone.now().isoformat()
        crafted = [
            {"s": now, "p": "n"},                                   # no k, no i
            {"s": now, "p": "n", "i": 3},                           # no k
            {"s": now, "p": "n", "k": [1, now]},                    # no i
            {"s": now, "p": "n", "k": [1, "not a date"], "i": 3},
            {"s": now, "p": "n", "k": [1, "2026-12-20T10:00:00"], "i": 3},   # naive key time
            {"s": now, "p": "n", "k": [1, now], "i": "x"},
            {"s": now, "p": "n", "k": [1, now], "i": -1},
            {"s": now, "p": "n", "k": [2, now], "i": 3},
            {"s": now, "p": "n", "k": [True, now], "i": 3},
            {"s": now, "p": "n", "k": [[1], now], "i": 3},
            {"s": now, "p": "n", "k": [1, now, 5], "i": 3},
            {"s": now, "p": "n", "k": "1," + now, "i": 3},
            {"s": "2026-12-20T10:00:00", "p": "n", "k": [1, now], "i": 3},   # naive server time
            {"s": ["x"], "p": "n", "k": [1, now], "i": 3},
            {"s": now, "p": ["n"]},
            {"s": now, "p": "r", "i": "x"},
            {"s": now, "p": "r", "i": 1.5},
            {"s": now, "p": "q"},
            [now, "n"],
        ]
        since = (timezone.now() - timedelta(days=1)).isoformat()
        for data in crafted:
            for params in ({}, {"changed_since": since}):
                response = self.owner.get("/api/notes/", {"cursor": _cursor(data), **params})
                self.assertEqual(response.status_code, 400, (data, params, response.content))
                self.assertIn("cursor", response.json())
        for raw in ("nope", "%%%", base64.urlsafe_b64encode(b"\xff\xfe").decode()):
            self.assertEqual(self.owner.get("/api/notes/", {"cursor": raw}).status_code, 400, raw)

    def test_real_cursors_still_walk_and_sync(self) -> None:
        for i in range(5):
            self.make(self.owner, title=f"N{i}")
        seen, cursor = [], None
        while True:
            page = self.owner.get("/api/notes/", {"limit": 2, **({"cursor": cursor} if cursor else {})}).json()
            seen += [n["id"] for n in page["results"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(len(seen), 5)
        self.assertEqual(len(set(seen)), 5)
        removal = _cursor({"s": timezone.now().isoformat(), "p": "r", "i": 0})
        since = (timezone.now() - timedelta(hours=1)).isoformat()
        self.assertEqual(self.owner.get("/api/notes/", {"cursor": removal, "changed_since": since}).status_code, 200)


class RetryScopeTests(NotesCase):
    """Finding 10: a retried `client_id` only ever answers the caller's own note in the caller's company."""

    def test_owner_retry_never_returns_a_deleted_members_note(self) -> None:
        Note.objects.create(owner=self.a.owner, kind="text", title="Diary", body=PLANTED, created_by_kind="member",
                            created_by_member=None, created_via="android", client_id="n_shared_01")
        response = self.owner.post("/api/notes/", {"kind": "text", "title": "Mine", "client_id": "n_shared_01"},
                                   format="json")
        self.assertEqual(response.status_code, 400, response.content)
        self.assertIn("client_id", response.json())
        self.assertEqual(response.json()["code"], "client_id_taken")  # v19 §3.6 (L79)
        self.assertNotIn(PLANTED, response.content.decode())
        self.assertNotIn("Diary", response.content.decode())

    def test_moved_member_retry_never_returns_the_old_companys_note(self) -> None:
        old = self.make(self.member, title="Acme plan", body=PLANTED, client_id="n_moved_001")
        Member.objects.filter(pk=self.karan.pk).update(owner=self.b.owner)
        karan = Member.objects.get(pk=self.karan.pk)
        viewer = Viewer("member", self.b.owner, karan, "member")
        self.assertIsNone(services._existing(viewer, "n_moved_001"))
        with self.assertRaises(services.NoteRefused) as refused:
            services.create(viewer, {"kind": "text", "title": "New place", "client_id": "n_moved_001"})
        self.assertEqual(refused.exception.field, "client_id")
        self.assertEqual(refused.exception.code, "client_id_taken")
        self.assertEqual(Note.objects.get(pk=old["id"]).owner_id, self.a.owner.pk)
        fresh = services.create(viewer, {"kind": "text", "title": "New place", "client_id": "n_moved_002"})[0]
        self.assertEqual(fresh.owner_id, self.b.owner.pk)


class LinkFetchTests(NotesCase):
    """Finding 5: a PATCH's link fetch (D9, up to 3 s) runs before the transaction, as on create."""

    def test_patch_fetches_at_the_same_depth_as_create(self) -> None:
        depths: list[int] = []

        def fetch(url: str) -> dict[str, str]:
            depths.append(len(connection.atomic_blocks))
            return {"title": f"Title of {url[-1]}", "icon": ""}

        with mock.patch.object(services, "fetch_link_card", side_effect=fetch):
            note = self.make(self.owner, kind="link", link={"url": "https://x.example/a"})
            response = self.owner.patch(f"/api/notes/{note['id']}/", {"link": {"url": "https://x.example/b"}},
                                        format="json")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["link"]["title"], "Title of b")
        self.assertEqual(len(depths), 2)
        self.assertEqual(depths[1], depths[0])  # not one block deeper: no row lock held while fetching

    def test_no_fetch_for_callers_who_cannot_edit_and_none_under_the_lock(self) -> None:
        note = self.make(self.owner, kind="link", link={"url": "https://x.example/a"}, share={"mode": "team"})
        with mock.patch.object(services, "fetch_link_card", return_value={"title": "T", "icon": ""}) as fetch:
            refused = self.member.patch(f"/api/notes/{note['id']}/", {"link": {"url": "https://x.example/b"}},
                                        format="json")
            self.assertEqual(refused.status_code, 403)
            outsider = self.client_for("other").patch(f"/api/notes/{note['id']}/",
                                                      {"link": {"url": "https://x.example/c"}}, format="json")
            self.assertEqual(outsider.status_code, 404)
            fetch.assert_not_called()
            # the URL changed between the prefetch and the lock: details without the network
            with mock.patch.object(services, "_prefetch_link", return_value=None):
                moved = self.owner.patch(f"/api/notes/{note['id']}/", {"link": {"url": "https://y.example/d"}},
                                         format="json")
            fetch.assert_not_called()
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(moved.json()["link"], {"url": "https://y.example/d", "title": "", "site": "y.example",
                                                "icon": None})


class SecretCardFixTests(NotesCase):
    def reveal(self, client, note_id: int, **body):  # type: ignore[no-untyped-def]
        body.setdefault("purpose", "show")
        return client.post(f"/api/notes/{note_id}/secret/reveal/", body, format="json")

    def _age(self, note_id: int, hours: int) -> None:
        """Move the card's last change back in time (both stamps, as a real old change would have them)."""
        card = SecretCard.objects.get(note_id=note_id)
        SecretCard.objects.filter(pk=card.pk).update(updated_at=card.updated_at - timedelta(hours=hours),
                                                     expires_at=card.expires_at - timedelta(hours=hours))

    # finding 6
    def test_any_change_restarts_the_chosen_expiry(self) -> None:
        note = self.secret(secret={"type": "password", "fields": {"password": PLANTED}, "expires": "1d"})
        url = f"/api/notes/{note['id']}/secret/"
        for body in ({"fields": {"password": "N3w-Value!"}}, {"after_view": True}):
            self._age(note["id"], 20)
            self.assertEqual(self.owner.put(url, body, format="json").status_code, 200, body)
            card = SecretCard.objects.get(note_id=note["id"])
            self.assertAlmostEqual((card.expires_at - timezone.now()).total_seconds(), 86400, delta=60)
        self.assertEqual(self.owner.put(url, {"expires": "1h"}, format="json").status_code, 200)
        self._age(note["id"], 0)
        self.owner.put(url, {"fields": {"notes": "n"}}, format="json")
        card = SecretCard.objects.get(note_id=note["id"])
        self.assertAlmostEqual((card.expires_at - timezone.now()).total_seconds(), 3600, delta=60)
        self.assertEqual(self.owner.put(url, {"expires": None}, format="json").status_code, 200)
        self.owner.put(url, {"fields": {"notes": "m"}}, format="json")
        self.assertIsNone(SecretCard.objects.get(note_id=note["id"]).expires_at)  # "keep" stays keep

    # finding 7
    def test_an_expired_cards_tombstone_says_expired_before_and_after_the_job(self) -> None:
        since = (timezone.now() - timedelta(seconds=5)).isoformat()
        expired = self.secret(share={"mode": "team"}, client_id="n_expiring1",
                              secret={"type": "password", "fields": {"password": PLANTED}, "expires": "1h"})
        deleted = self.secret(share={"mode": "team"})
        SecretCard.objects.filter(note_id=expired["id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.owner.delete(f"/api/notes/{deleted['id']}/")

        def reasons() -> dict[int, str]:
            page = self.member.get("/api/notes/", {"changed_since": since}).json()
            return {n["id"]: n.get("reason") for n in page["results"] if n["deleted"]}

        self.assertEqual(reasons(), {expired["id"]: "expired", deleted["id"]: "deleted"})
        self.assertEqual(jobs.run().wiped, 1)
        self.assertEqual(reasons(), {expired["id"]: "expired", deleted["id"]: "deleted"})
        retry = self.owner.post("/api/notes/", {"kind": "text", "client_id": "n_expiring1"}, format="json")
        self.assertEqual(retry.json()["reason"], "expired")

    def test_deleting_a_card_already_past_its_time_says_expired(self) -> None:
        note = self.secret(share={"mode": "team"},
                           secret={"type": "password", "fields": {"password": PLANTED}, "expires": "1h"})
        SecretCard.objects.filter(note_id=note["id"]).update(expires_at=timezone.now() - timedelta(seconds=1))
        LiveEvent.objects.all().delete()
        self.assertEqual(self.owner.delete(f"/api/notes/{note['id']}/").status_code, 204)
        removed = self.live_rows(type="note.removed")
        self.assertTrue(removed)
        self.assertTrue(all(r.data.get("reason") == "expired" for r in removed))

    # finding 13
    def test_delete_and_expiry_blank_the_plain_columns(self) -> None:
        login = self.secret()
        visa = self.make(self.owner, kind="secret", title="Visa", secret={
            "type": "card", "fields": {"number": "4111 1111 1111 1234", "name": "A"}, "expires": "1h"})
        self.assertEqual(SecretCard.objects.get(note_id=login["id"]).site, "bank.example")
        self.assertEqual(SecretCard.objects.get(note_id=visa["id"]).hint, "1234")
        self.owner.delete(f"/api/notes/{login['id']}/")
        jobs.run(timezone.now() + timedelta(hours=2))
        for note_id in (login["id"], visa["id"]):
            card = SecretCard.objects.get(note_id=note_id)
            self.assertEqual((card.hint, card.site, card.blob), ("", "", None))
            self.assertIsNotNone(card.wiped_at)

    # finding 15
    def test_an_unshare_between_the_check_and_the_lock_wins(self) -> None:
        note = self.secret(share={"mode": "team"})
        real = secrets.get_note
        calls = {"n": 0}

        def unshare_after_first_check(viewer, note_id, **kwargs):  # type: ignore[no-untyped-def]
            found = real(viewer, note_id, **kwargs)
            calls["n"] += 1
            if calls["n"] == 1:
                services.update(Viewer("owner", self.a.owner), note_id, {"share": {"mode": "private"}})
            return found

        with mock.patch.object(secrets, "get_note", side_effect=unshare_after_first_check):
            response = self.reveal(self.device, note["id"])  # Karan's PC (no phone unlock rule)
        self.assertEqual(response.status_code, 404, response.content)
        self.assertNotIn(PLANTED, response.content.decode())
        self.assertFalse(SecretReveal.objects.exists())
        self.assertEqual(calls["n"], 2)
        self.assertEqual(self.reveal(self.owner, note["id"]).status_code, 200)  # the creator still can


def _card(owner, ck=None):  # type: ignore[no-untyped-def]
    note = Note.objects.create(owner=owner, kind="secret", title="Card", created_by_kind="owner",
                               created_via="dashboard")
    card = SecretCard(note=note, type="password")
    crypto.seal(card, {"password": f"pw-{note.pk}"}, ck=ck)
    card.save()
    return card


class RotationRaceTests(NotesCase):
    """Findings 4 / 9 (S8): a card sealed under the old DEK that commits after the re-seal scan is never stranded."""

    def test_a_late_card_on_the_old_key_is_resealed_before_retirement(self) -> None:
        first = _card(self.a.owner)
        old = CompanyKey.objects.get(owner=self.a.owner)
        late: list[SecretCard] = []
        real = crypto.cards_on

        def late_create_then_look(key_ids):  # type: ignore[no-untyped-def]
            if not late:  # a create that read the old key before v2 existed commits right now
                late.append(_card(self.a.owner, ck=CompanyKey.objects.get(pk=old.pk)))
            return real(key_ids)

        with mock.patch.object(crypto, "cards_on", side_effect=late_create_then_look):
            out = crypto.rotate_dek(self.a.owner.pk)
        self.assertEqual(out.cards, 2)
        target = CompanyKey.objects.get(owner=self.a.owner, retired_at__isnull=True)
        self.assertEqual(target.version, 2)
        retired = CompanyKey.objects.get(pk=old.pk)
        self.assertIsNotNone(retired.retired_at)
        self.assertEqual(bytes(retired.wrapped), b"")
        for card in (first, late[0]):
            fresh = SecretCard.objects.select_related("note", "dek").get(pk=card.pk)
            self.assertEqual(fresh.dek_id, target.pk)
            self.assertEqual(crypto.open_card(fresh), {"password": f"pw-{card.note_id}"})
        self.assertFalse(SecretCard.objects.filter(dek_id=old.pk).exists())

    def test_stragglers_that_never_move_stop_the_run_without_retiring(self) -> None:
        _card(self.a.owner)
        old = CompanyKey.objects.get(owner=self.a.owner)
        with mock.patch.object(crypto, "_reseal_one"), self.assertRaises(crypto.SecretCryptoError):
            crypto.rotate_dek(self.a.owner.pk)
        self.assertIsNone(CompanyKey.objects.get(pk=old.pk).retired_at)  # still opens: nothing was stranded
        crypto.rotate_dek(self.a.owner.pk)  # a later run finishes the move
        self.assertIsNotNone(CompanyKey.objects.get(pk=old.pk).retired_at)

    def test_sealing_never_uses_a_retired_key(self) -> None:
        _card(self.a.owner)
        old = CompanyKey.objects.get(owner=self.a.owner)
        new = crypto._new_company_key(self.a.owner.pk, 2, crypto.keyring())
        CompanyKey.objects.filter(pk=old.pk).update(retired_at=timezone.now())
        self.assertEqual(crypto.sealing_key(self.a.owner.pk).pk, new.pk)
        card = _card(self.a.owner)
        self.assertEqual(card.dek_id, new.pk)
        body = self.secret()
        self.assertEqual(SecretCard.objects.get(note_id=body["id"]).dek_id, new.pk)


class LeftMemberPurgeTests(NotesCase):
    """Findings 8 / 12 (§3.3 Q3): a left member's private notes and private cards go 30 days after they left; a
    re-activation keeps them; shared notes stay."""

    def _priya_notes(self) -> dict[str, int]:
        return {
            "private": self.make(self.priya_client, title="Diary", body=PLANTED)["id"],
            "card": self.make(self.priya_client, kind="secret", title="Wi-Fi", secret={
                "type": "key", "fields": {"key": PLANTED}})["id"],
            "team": self.make(self.priya_client, title="Handover", share={"mode": "team"})["id"],
            "people": self.make(self.priya_client, title="For Karan",
                                share={"mode": "people", "member_ids": [self.karan.pk]})["id"],
        }

    def _alive(self, ids: dict[str, int]) -> set[str]:
        return {k for k, pk in ids.items() if Note.objects.get(pk=pk).deleted_at is None}

    def test_deactivated_member_private_notes_go_after_30_days(self) -> None:
        ids = self._priya_notes()
        owner_private = self.make(self.owner, title="Owner's own")["id"]
        karan_private = self.make(self.member, title="Karan's own")["id"]
        device_services.deactivate_member(Member.objects.get(pk=self.priya.pk))
        self.assertEqual(jobs.run().left_private, 0)
        self.assertTrue(NoteMemberOff.objects.filter(member=self.priya, owner=self.a.owner).exists())
        self.assertEqual(jobs.run(timezone.now() + timedelta(days=29)).left_private, 0)
        result = jobs.run(timezone.now() + timedelta(days=31))
        self.assertEqual(result.left_private, 2)
        self.assertIn("2 private note(s) of members who left deleted", result.summary())
        self.assertEqual(self._alive(ids), {"team", "people"})
        card = SecretCard.objects.get(note_id=ids["card"])
        self.assertIsNone(card.blob)
        self.assertIsNotNone(card.wiped_at)
        diary = Note.objects.get(pk=ids["private"])
        self.assertEqual((diary.title, diary.body, diary.search_text), ("", "", ""))
        for pk in (owner_private, karan_private):
            self.assertIsNone(Note.objects.get(pk=pk).deleted_at)
        self.assertEqual(jobs.run(timezone.now() + timedelta(days=32)).left_private, 0)  # idempotent

    def test_reactivation_within_30_days_keeps_everything(self) -> None:
        ids = self._priya_notes()
        device_services.deactivate_member(Member.objects.get(pk=self.priya.pk))
        jobs.run()
        self.assertTrue(NoteMemberOff.objects.filter(member=self.priya).exists())
        priya = Member.objects.get(pk=self.priya.pk)
        priya.is_active = True
        priya.save()
        self.assertEqual(jobs.run(timezone.now() + timedelta(days=20)).left_private, 0)
        self.assertFalse(NoteMemberOff.objects.filter(member=self.priya).exists())
        self.assertEqual(jobs.run(timezone.now() + timedelta(days=31)).left_private, 0)
        self.assertEqual(self._alive(ids), set(ids))

    def test_the_clock_starts_at_the_first_run_that_sees_the_member_gone(self) -> None:
        ids = self._priya_notes()
        Member.objects.filter(pk=self.priya.pk).update(is_active=False)
        self.assertFalse(NoteMemberOff.objects.exists())
        start = timezone.now()
        self.assertEqual(jobs.run(start).left_private, 0)
        self.assertEqual(NoteMemberOff.objects.get(member=self.priya).since, start)
        Member.objects.filter(pk=self.priya.pk).update(is_active=True)  # back
        jobs.run(start + timedelta(hours=1))
        self.assertFalse(NoteMemberOff.objects.exists())
        self.assertEqual(self._alive(ids), set(ids))

    def test_a_member_moved_to_another_company_loses_the_old_private_notes_after_30_days(self) -> None:
        ids = self._priya_notes()
        Member.objects.filter(pk=self.priya.pk).update(owner=self.b.owner)
        start = timezone.now()
        jobs.run(start)
        self.assertTrue(NoteMemberOff.objects.filter(member=self.priya, owner=self.a.owner).exists())
        self.assertEqual(jobs.run(start + timedelta(days=31)).left_private, 2)
        self.assertEqual(self._alive(ids), {"team", "people"})

    def test_private_notes_whose_creator_row_is_gone_go_at_once(self) -> None:
        orphan = Note.objects.create(owner=self.a.owner, kind="text", title="Orphan", body=PLANTED,
                                     created_by_kind="member", created_by_member=None, created_via="android")
        shared = Note.objects.create(owner=self.a.owner, kind="text", title="Shared orphan", share_mode="team",
                                     created_by_kind="member", created_by_member=None, created_via="android")
        self.assertEqual(jobs.run().left_private, 1)
        self.assertIsNotNone(Note.objects.get(pk=orphan.pk).deleted_at)
        self.assertIsNone(Note.objects.get(pk=shared.pk).deleted_at)
