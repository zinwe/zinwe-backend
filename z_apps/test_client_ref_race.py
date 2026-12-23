"""
core C49 on the real database (wave 18 finding 3): two POSTs with the same `client_ref` at the same moment make ONE
line. `z_apps.client_ref.once()` claims `(sender, scope, client_ref)` inside the line's transaction, so the second
writer blocks on the unique key until the first commits, then answers the first line (200).

Only PostgreSQL shows this (two connections, READ COMMITTED, a unique-key wait); SQLite runs one writer at a time, so
the classes are skipped in the local run. The first real run is the VPS PostgreSQL step (DECISIONS L70(1)), before
dev `LIVE_DEFAULT=on`.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable
from unittest import skipUnless

from django.core.cache import cache
from django.db import connection
from rest_framework.test import APIClient

from z_apps import client_ref as refs
from z_apps._testing import make_company
from z_apps.models import ChatClientRef
from z_auth._testing import CommitTestCase
from z_chat import services as chat
from z_chat.models import ChatMessage
from z_devices.models import Message

PG_ONLY = "PostgreSQL only: two connections racing on the client_ref unique key (VPS test step)"


def race(calls: list[Callable[[], Any]]) -> list[Any]:
    """Run the calls in threads that start together; each result or the exception it raised."""
    barrier = threading.Barrier(len(calls))
    out: list[Any] = [None] * len(calls)

    def run(i: int, call: Callable[[], Any]) -> None:
        try:
            barrier.wait(timeout=10)
            out[i] = call()
        except Exception as exc:  # noqa: BLE001 -- the test reads it
            out[i] = exc
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=(i, call)) for i, call in enumerate(calls)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    return out


@skipUnless(connection.vendor == "postgresql", PG_ONLY)
class ClientRefRaceTests(CommitTestCase):
    def setUp(self) -> None:
        cache.clear()  # throttle counters
        self.c = make_company("refrace")
        self.group = chat.create_group(self.c.owner, "Race", "", [self.c.member.pk])

    def post_as_member(self, path: str, body: dict[str, Any]) -> Callable[[], tuple[int, Any]]:
        def call() -> tuple[int, Any]:
            api = APIClient()
            api.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
            r = api.post(path, body, format="json")
            return r.status_code, r.json()
        return call

    def test_once_holds_the_second_writer_until_the_first_line_commits(self) -> None:
        """`make()` waits 0.3 s after its line, so the second claim really meets the first one's open transaction."""
        member = self.c.member
        row = chat._row(self.group, member)

        def make() -> ChatMessage:
            line = chat.post(self.group, "hello", member, row)
            time.sleep(0.3)
            return line

        def call() -> tuple[ChatMessage, bool]:
            return refs.once(self.c.owner.pk, refs.member_sender(member.pk), refs.chat_scope(self.group.pk), "race-1",
                             make, lambda pk: ChatMessage.objects.filter(pk=pk).first())

        out = race([call, call])
        self.assertFalse([o for o in out if isinstance(o, Exception)], out)
        self.assertEqual(sorted(created for _, created in out), [False, True])
        self.assertEqual(len({line.pk for line, _ in out}), 1)
        self.assertEqual(ChatMessage.objects.filter(conversation=self.group, body="hello").count(), 1)
        self.assertEqual(ChatClientRef.objects.filter(client_ref="race-1").count(), 1)

    def test_two_member_chat_posts_with_one_ref_make_one_line(self) -> None:
        call = self.post_as_member(f"/api/member/chat/{self.group.pk}/messages/", {"body": "hi", "client_ref": "r-2"})
        out = race([call, call])
        self.assertFalse([o for o in out if isinstance(o, Exception)], out)
        self.assertEqual(sorted(code for code, _ in out), [200, 201])
        self.assertEqual(len({body["id"] for _, body in out}), 1)
        self.assertEqual(ChatMessage.objects.filter(conversation=self.group, body="hi").count(), 1)

    def test_two_member_admin_chat_posts_with_one_ref_make_one_line(self) -> None:
        call = self.post_as_member("/api/member/admin-chat/", {"body": "hello boss", "client_ref": "r-3"})
        out = race([call, call])
        self.assertFalse([o for o in out if isinstance(o, Exception)], out)
        self.assertEqual(sorted(code for code, _ in out), [200, 201])
        self.assertEqual(len({body["id"] for _, body in out}), 1)
        self.assertEqual(Message.objects.filter(member=self.c.member, body="hello boss").count(), 1)
