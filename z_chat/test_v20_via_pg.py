"""
v2.0 WA-01 (specs/v20.md V8, core C49), wave 17 review finding 3: two POSTs racing with the same `client_ref` make ONE
line. There is no unique constraint (C49 has a 10-minute window), so the race safety rests on the sender's row lock
(`z_chat.services.repeated_line`: the poster's `ConversationMember` row, or the conversation row for the owner;
`z_devices.services.repeated_message`: the member row). `select_for_update` is a no-op on SQLite, so this runs only on
PostgreSQL (the VPS test step).
"""
from __future__ import annotations

import threading
from typing import Any
from unittest import skipUnless

from django.db import connection
from rest_framework.test import APIClient

from z_auth._testing import CommitTestCase

PG_ONLY = "PostgreSQL only: row locks (runs on the VPS test step)"


@skipUnless(connection.vendor == "postgresql", PG_ONLY)
class ClientRefRaceTests(CommitTestCase):
    def setUp(self) -> None:
        from django.core.cache import cache

        from z_apps._testing import make_company
        from z_live import switch

        from . import services as chat

        cache.clear()
        switch.clear_cache()
        self.c = make_company("refrace")
        self.group = chat.create_group(self.c.owner, "Design", "", [self.c.member.pk])

    def race(self, path: str, auth: str, body: dict[str, Any]) -> list[tuple[int, int]]:
        """Two threads POST `body` at once; returns [(status, line id)]."""
        barrier = threading.Barrier(2)
        out: list[tuple[int, int]] = []
        errors: list[BaseException] = []

        def worker() -> None:
            try:
                client = APIClient()
                client.credentials(HTTP_AUTHORIZATION=auth)
                barrier.wait(timeout=10)
                r = client.post(path, body, format="json")
                out.append((r.status_code, r.json().get("id")))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(code for code, _ in out), [200, 201], out)
        self.assertEqual(len({line_id for _, line_id in out}), 1, out)  # both answers carry the same line
        return out

    def test_a_member_group_post(self) -> None:
        from .models import ChatMessage

        self.race(f"/api/devices/chat/{self.group.pk}/messages/", f"Device {self.c.device_token}",
                  {"body": "on it", "client_ref": "race-g"})
        self.assertEqual(ChatMessage.objects.filter(client_ref="race-g").count(), 1)

    def test_an_owner_group_post(self) -> None:
        from .models import ChatMessage

        self.race(f"/api/chat/groups/{self.group.pk}/messages/", f"Token {self.c.owner_token}",
                  {"body": "hello", "client_ref": "race-o"})
        self.assertEqual(ChatMessage.objects.filter(client_ref="race-o").count(), 1)

    def test_an_owner_admin_chat_post(self) -> None:
        from z_devices.models import Message

        self.race(f"/api/devices/members/{self.c.member.pk}/message/", f"Token {self.c.owner_token}",
                  {"title": "Note", "body": "hello", "client_ref": "race-a"})
        self.assertEqual(Message.objects.filter(client_ref="race-a").count(), 1)

    def test_a_pc_reply(self) -> None:
        from z_devices.models import Message

        self.race("/api/devices/messages/", f"Device {self.c.device_token}", {"body": "ok", "client_ref": "race-r"})
        self.assertEqual(Message.objects.filter(client_ref="race-r").count(), 1)
