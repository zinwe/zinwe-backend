"""BD3a (NOTE-03, BE-08): the crypto core (specs/v19.md §4.2–§4.4; S1, S2, S8).

Keys come only from `manage.py secret_keys init-dev` into temp paths."""
from __future__ import annotations

import base64
import json
import os
import re
import tempfile
from io import StringIO
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.utils import timezone

from . import crypto
from ._testing import NotesCase, make_keys_file
from .models import CompanyKey, Note, SecretCard


def _card(owner, title: str = "Card") -> SecretCard:  # type: ignore[no-untyped-def]
    note = Note.objects.create(owner=owner, kind="secret", title=title, created_by_kind="owner",
                               created_via="dashboard")
    card = SecretCard(note=note, type="password")
    crypto.seal(card, {"password": f"pw-{note.pk}"})
    card.save()
    return card


class SealOpenTests(NotesCase):
    def test_round_trip_and_format(self) -> None:
        card = _card(self.a.owner)
        blob = bytes(card.blob)
        self.assertEqual(blob[:1], b"\x01")
        self.assertNotIn(b"pw-", blob)
        fresh = SecretCard.objects.select_related("note", "dek").get(pk=card.pk)
        self.assertEqual(crypto.open_card(fresh), {"password": f"pw-{card.note_id}"})
        ck = CompanyKey.objects.get(owner=self.a.owner)
        self.assertEqual((ck.version, ck.kek_id), (1, "k1"))
        self.assertNotIn(b"pw-", bytes(ck.wrapped))

    def test_fresh_nonce_every_write(self) -> None:
        card = _card(self.a.owner)
        nonces = set()
        for _ in range(20):
            crypto.seal(card, {"password": "same"})
            nonces.add(bytes(card.blob)[1:13])
        self.assertEqual(len(nonces), 20)

    def test_a_blob_moved_to_another_card_or_company_does_not_open(self) -> None:
        one, two = _card(self.a.owner), _card(self.a.owner)
        SecretCard.objects.filter(pk=two.pk).update(blob=bytes(one.blob))
        moved = SecretCard.objects.select_related("note", "dek").get(pk=two.pk)
        with self.assertRaises(crypto.SecretCryptoError):
            crypto.open_card(moved)
        other = _card(self.b.owner)
        SecretCard.objects.filter(pk=other.pk).update(blob=bytes(one.blob), dek=one.dek)
        stolen = SecretCard.objects.select_related("note", "dek").get(pk=other.pk)
        with self.assertRaises(crypto.SecretCryptoError):
            crypto.open_card(stolen)

    def test_tampered_blob_or_wrapped_key_fails_with_a_fixed_message(self) -> None:
        card = _card(self.a.owner)
        blob = bytearray(bytes(card.blob))
        blob[-1] ^= 1
        SecretCard.objects.filter(pk=card.pk).update(blob=bytes(blob))
        with self.assertRaises(crypto.SecretCryptoError) as caught:
            crypto.open_card(SecretCard.objects.select_related("note", "dek").get(pk=card.pk))
        self.assertEqual(str(caught.exception), "A Secret card could not be opened.")
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)
        ck = CompanyKey.objects.get(owner=self.a.owner)
        ck.version = 7  # the AAD of the wrapped key names its version
        with self.assertRaises(crypto.SecretCryptoError):
            crypto.unwrap(ck)

    def test_one_dek_per_company_made_lazily(self) -> None:
        self.assertFalse(CompanyKey.objects.exists())
        _card(self.a.owner)
        _card(self.a.owner)
        _card(self.b.owner)
        self.assertEqual(CompanyKey.objects.filter(owner=self.a.owner).count(), 1)
        self.assertEqual(CompanyKey.objects.filter(owner=self.b.owner).count(), 1)
        a, b = CompanyKey.objects.get(owner=self.a.owner), CompanyKey.objects.get(owner=self.b.owner)
        self.assertNotEqual(crypto.unwrap(a), crypto.unwrap(b))

    def test_over_4_kb_is_refused(self) -> None:
        note = Note.objects.create(owner=self.a.owner, kind="secret", created_by_kind="owner",
                                   created_via="dashboard")
        with self.assertRaises(crypto.SecretCryptoError):
            crypto.seal(SecretCard(note=note, type="key"), {"key": "x" * 5000})


class KeysFileTests(NotesCase):
    def test_no_file_means_secrets_off(self) -> None:
        with override_settings(ZINWE_SECRET_KEKS_FILE=str(Path(self.keys_dir) / "missing.json")):
            crypto.reset()
            self.assertFalse(crypto.available())
            with self.assertRaises(crypto.SecretsOff):
                crypto.keyring()
        with override_settings(ZINWE_SECRET_KEKS_FILE=""):
            crypto.reset()
            self.assertFalse(crypto.available())

    def test_malformed_files_fail_closed_without_printing_a_key(self) -> None:
        good = json.loads(Path(self.keys_path).read_text())
        key_b64 = good["keys"]["k1"]["b64"]
        bad = [
            "not json",
            json.dumps({"keys": {}}),
            json.dumps({"active": "k2", "keys": good["keys"]}),
            json.dumps({"active": "k1", "keys": {"k1": {"b64": base64.b64encode(b"short").decode()}}}),
            json.dumps({"active": "K 1", "keys": {"K 1": {"b64": key_b64}}}),
        ]
        for text in bad:
            with self.assertRaises(crypto.KeysFileError) as caught:
                crypto.parse_keys(text)
            self.assertNotIn(key_b64, str(caught.exception))
        self.assertNotIn(key_b64, repr(crypto.parse_keys(json.dumps(good))))

    def test_only_this_module_imports_aesgcm(self) -> None:
        root = Path(settings.BASE_DIR)
        offenders = []
        for path in root.rglob("*.py"):
            if ".venv" in path.parts or "site-packages" in path.parts or path.name.startswith("test_"):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if re.search(r"^\s*(from|import)\s+[\w.]*aead|import\s+AESGCM|\bAESGCM\b\s*(,|\)|$)", text, re.M):
                offenders.append(str(path.relative_to(root)))
        # v1.8 + v1.9 join (INT-19): two key domains, each its own reviewed module and keys: Secret cards here, the
        # Google Drive tokens at rest in z_drive (v18 BE-05). Nothing else may touch AES-GCM.
        self.assertEqual(sorted(offenders), [os.path.join("z_drive", "crypto.py"), os.path.join("z_notes", "crypto.py")])

    def test_nonces_come_from_os_urandom(self) -> None:
        source = Path(crypto.__file__).read_text(encoding="utf-8")
        self.assertIn("nonce = os.urandom(NONCE_BYTES)", source)
        assignments = re.findall(r"^\s*nonce\s*=\s*(.+)$", source, re.M)
        self.assertEqual(assignments, ["os.urandom(NONCE_BYTES)  # never a counter, never reused (S1)"])


class CommandTests(NotesCase):
    def run_cmd(self, *args: str) -> str:
        out = StringIO()
        call_command("secret_keys", *args, stdout=out)
        return out.getvalue()

    def test_init_dev_refuses_to_overwrite_and_needs_a_path_outside_debug(self) -> None:
        with self.assertRaises(CommandError):
            call_command("secret_keys", "init-dev", "--path", self.keys_path, stdout=StringIO())
        with override_settings(DEBUG=False), self.assertRaises(CommandError):
            call_command("secret_keys", "init-dev", stdout=StringIO())
        with tempfile.TemporaryDirectory() as folder:
            path = make_keys_file(folder, "fresh.json")
            data = json.loads(Path(path).read_text())
            self.assertEqual(data["active"], "k1")
            self.assertEqual(len(base64.b64decode(data["keys"]["k1"]["b64"])), 32)
            out = StringIO()
            # the command output never holds the key
            with tempfile.TemporaryDirectory() as other:
                call_command("secret_keys", "init-dev", "--path", str(Path(other) / "x.json"), stdout=out)
                key = json.loads((Path(other) / "x.json").read_text())["keys"]["k1"]["b64"]
            self.assertNotIn(key, out.getvalue())

    def test_status_ok_missing_malformed_and_unknown_kek(self) -> None:
        _card(self.a.owner)
        self.assertIn("status: ok", self.run_cmd("status"))
        with override_settings(ZINWE_SECRET_KEKS_FILE=str(Path(self.keys_dir) / "missing.json")):
            with self.assertRaises(CommandError):
                self.run_cmd("status")
        with tempfile.TemporaryDirectory() as folder:
            broken = Path(folder) / "broken.json"
            broken.write_text("{nope")
            with override_settings(ZINWE_SECRET_KEKS_FILE=str(broken)), self.assertRaises(CommandError):
                self.run_cmd("status")
            other = make_keys_file(folder, "other.json")
            data = json.loads(Path(other).read_text())
            data = {"active": "k9", "keys": {"k9": data["keys"]["k1"]}}
            Path(other).write_text(json.dumps(data))
            with override_settings(ZINWE_SECRET_KEKS_FILE=other), self.assertRaises(CommandError) as caught:
                self.run_cmd("status")
            self.assertIn("k1", str(caught.exception))

    def _add_key(self, kid: str) -> None:
        data = json.loads(Path(self.keys_path).read_text())
        with tempfile.TemporaryDirectory() as folder:
            extra = json.loads(Path(make_keys_file(folder, "extra.json")).read_text())["keys"]["k1"]
        data["keys"][kid] = extra
        data["active"] = kid
        Path(self.keys_path).write_text(json.dumps(data))
        crypto.reset()

    def test_rewrap_moves_every_company_key_and_is_idempotent(self) -> None:
        original = Path(self.keys_path).read_text()
        try:
            cards = [_card(self.a.owner), _card(self.b.owner)]
            before = {ck.pk: crypto.unwrap(ck) for ck in CompanyKey.objects.all()}
            self._add_key("k2")
            out = self.run_cmd("rewrap", "--to", "k2")
            self.assertIn("2 key(s)", out)
            self.assertEqual(set(CompanyKey.objects.values_list("kek_id", flat=True)), {"k2"})
            self.assertEqual({ck.pk: crypto.unwrap(ck) for ck in CompanyKey.objects.all()}, before)
            for card in cards:
                fresh = SecretCard.objects.select_related("note", "dek").get(pk=card.pk)
                self.assertEqual(crypto.open_card(fresh), {"password": f"pw-{card.note_id}"})
            self.assertIn("0 key(s)", self.run_cmd("rewrap", "--to", "k2"))
            with self.assertRaises(CommandError):
                self.run_cmd("rewrap", "--to", "k7")
        finally:
            Path(self.keys_path).write_text(original)
            crypto.reset()

    def test_rotate_dek_with_1000_cards_leaves_every_card_readable(self) -> None:
        ck = crypto.ensure_company_key(self.a.owner.pk)
        notes = Note.objects.bulk_create([
            Note(owner=self.a.owner, kind="secret", title=f"C{i}", created_by_kind="owner", created_via="dashboard")
            for i in range(1000)])
        cards = []
        for note in notes:
            card = SecretCard(note=note, type="password", dek=ck)
            crypto.seal(card, {"password": f"pw-{note.pk}"}, ck=ck)
            cards.append(card)
        SecretCard.objects.bulk_create(cards)
        other = _card(self.b.owner)
        out = self.run_cmd("rotate-dek", "--owner", str(self.a.owner.pk))
        self.assertIn("1000 card(s) re-sealed", out)
        keys = list(CompanyKey.objects.filter(owner=self.a.owner).order_by("version"))
        self.assertEqual([k.version for k in keys], [1, 2])
        self.assertIsNotNone(keys[0].retired_at)
        self.assertEqual(bytes(keys[0].wrapped), b"")
        self.assertIsNone(keys[1].retired_at)
        opened = 0
        for card in SecretCard.objects.filter(note__owner=self.a.owner).select_related("note", "dek").iterator():
            self.assertEqual(card.dek_id, keys[1].pk)
            self.assertEqual(crypto.open_card(card), {"password": f"pw-{card.note_id}"})
            opened += 1
        self.assertEqual(opened, 1000)
        # the other company is untouched
        fresh = SecretCard.objects.select_related("note", "dek").get(pk=other.pk)
        self.assertEqual(crypto.open_card(fresh), {"password": f"pw-{other.note_id}"})
        self.assertEqual(CompanyKey.objects.filter(owner=self.b.owner).count(), 1)

    def test_rotate_dek_finishes_an_interrupted_run(self) -> None:
        cards = [_card(self.a.owner) for _ in range(3)]
        old = CompanyKey.objects.get(owner=self.a.owner)
        new = crypto._new_company_key(self.a.owner.pk, 2, crypto.keyring())  # a run that died after making v2
        crypto._reseal_one(cards[0].pk, new, crypto.RotationResult())
        out = self.run_cmd("rotate-dek", "--owner", str(self.a.owner.pk))
        self.assertIn("2 card(s) re-sealed", out)
        self.assertEqual(CompanyKey.objects.filter(owner=self.a.owner).count(), 2)  # no third version
        self.assertIsNotNone(CompanyKey.objects.get(pk=old.pk).retired_at)
        for card in SecretCard.objects.select_related("note", "dek").all():
            self.assertEqual(card.dek_id, new.pk)
            crypto.open_card(card)
        self.run_cmd("rotate-dek", "--all")  # a later run is a plain new rotation for every company
        self.assertEqual(CompanyKey.objects.filter(owner=self.a.owner, retired_at__isnull=True).count(), 1)

    def test_wiped_cards_follow_the_rotation(self) -> None:
        card = _card(self.a.owner)
        SecretCard.objects.filter(pk=card.pk).update(blob=None, wiped_at=timezone.now())
        self.run_cmd("rotate-dek", "--owner", str(self.a.owner.pk))
        live = CompanyKey.objects.get(owner=self.a.owner, retired_at__isnull=True)
        self.assertEqual(SecretCard.objects.get(pk=card.pk).dek_id, live.pk)

    def test_account_delete_shreds_the_keys(self) -> None:
        _card(self.a.owner)
        self.a.owner.delete()
        self.assertFalse(CompanyKey.objects.filter(owner_id=self.a.owner.pk).exists())
        self.assertFalse(SecretCard.objects.filter(note__owner_id=self.a.owner.pk).exists())
