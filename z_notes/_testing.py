"""Shared fixtures for the z_notes tests (not a test module itself).

Dev keys come only from `manage.py secret_keys init-dev` into a temp path (never the vault, never a fixed key in
code); every case points `ZINWE_SECRET_KEKS_FILE` at its own file.
"""
from __future__ import annotations

import shutil
import tempfile
from io import StringIO
from pathlib import Path
from typing import Any

from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from z_apps._testing import Company, make_company, make_session
from z_devices.models import Member
from z_live import switch
from z_live.models import LiveEvent

from . import crypto
from .models import Note


def make_keys_file(folder: str, name: str = "secret-keks.json") -> str:
    path = str(Path(folder) / name)
    call_command("secret_keys", "init-dev", "--path", path, stdout=StringIO())
    return path


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class NotesCase(TestCase):
    """Two companies; company A has the owner, Karan (member with a PC and a phone session) and Priya (a second
    member with a phone session). Live on. A keys file made by `secret_keys init-dev` in a temp folder."""

    keys_dir: str
    keys_path: str

    @classmethod
    def setUpClass(cls) -> None:
        cls.keys_dir = tempfile.mkdtemp(prefix="zinwe-notes-keys-")
        cls.keys_path = make_keys_file(cls.keys_dir)
        cls._keys = override_settings(ZINWE_SECRET_KEKS_FILE=cls.keys_path)
        cls._keys.enable()
        crypto.reset()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls) -> None:
        super().tearDownClass()
        cls._keys.disable()
        crypto.reset()
        shutil.rmtree(cls.keys_dir, ignore_errors=True)

    def setUp(self) -> None:
        cache.clear()
        switch.clear_cache()
        crypto.reset()
        self.a: Company = make_company("acme")
        self.b: Company = make_company("other")
        self.karan = self.a.member
        self.priya = Member.objects.create(owner=self.a.owner, name="Priya Shah", email="priya@acme.in")
        _, self.priya_token = make_session(self.priya)

    # --- clients -------------------------------------------------------------------------------------------------

    def client_for(self, kind: str, app: str | None = None, **extra: Any) -> APIClient:
        tokens = {
            "owner": f"Token {self.a.owner_token}",
            "device": f"Device {self.a.device_token}",
            "member": f"Member {self.a.member_token}",
            "priya": f"Member {self.priya_token}",
            "other": f"Member {self.b.member_token}",
            "other_owner": f"Token {self.b.owner_token}",
        }
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=tokens[kind], **({"HTTP_X_ZINWE_APP": app} if app else {}), **extra)
        return client

    @property
    def owner(self) -> APIClient:
        return self.client_for("owner")

    @property
    def member(self) -> APIClient:
        return self.client_for("member")

    @property
    def device(self) -> APIClient:
        return self.client_for("device")

    @property
    def priya_client(self) -> APIClient:
        return self.client_for("priya")

    # --- helpers -------------------------------------------------------------------------------------------------

    def make(self, client: APIClient, **body: Any) -> dict[str, Any]:
        body.setdefault("kind", "text")
        response = client.post("/api/notes/", body, format="json")
        self.assertIn(response.status_code, (200, 201), response.content)
        return response.json()

    def secret(self, client: APIClient | None = None, **extra: Any) -> dict[str, Any]:
        body = {"kind": "secret", "title": "Bank login", "secret": {
            "type": "login", "fields": {"username": "ananya@acme.in", "password": "Hunter2-Planted!",
                                        "url": "https://bank.example/login"}}}
        body.update(extra)
        return self.make(client or self.owner, **body)

    def live_rows(self, **filters: Any) -> list[LiveEvent]:
        return list(LiveEvent.objects.filter(**filters).order_by("id"))

    def note(self, note_id: int) -> Note:
        return Note.objects.get(pk=note_id)
