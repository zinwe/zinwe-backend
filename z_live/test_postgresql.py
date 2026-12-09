"""
BE-01 K9: the parts of the live outbox only PostgreSQL can show (contract `core.md` §3.2, §3.14, §3.15; F-06, X-02).

- NOTIFY wakes the live process's LISTEN connection when the saving transaction commits, and never for one that
  rolled back; the `c:` control payload (account delete) reaches `control_payload`.
- A late commit (F-06): a row whose transaction commits after a later id is held as a gap, filled on the next read
  and replayed to a cursor past it.
- An insert that fails in the database (here a recipient longer than the column) rolls back only its savepoint
  (X-02): the caller's change still commits.

Skipped on SQLite (the local test run). The first real run is `zinwe-server.sh test` on the VPS (ship), or any
machine whose `.env` points the backend at PostgreSQL.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
from datetime import timedelta
from typing import Any
from unittest import skipUnless

from django.core.cache import cache
from django.db import connection, transaction
from django.test import override_settings
from django.utils import timezone

from z_apps._testing import make_company
from z_auth._testing import CommitTestCase
from z_devices.models import Member

from . import events, publish, store, switch
from .app import LiveApp, Limits
from .models import LiveEvent
from .render import owner_subject
from .test_live_app import FakeClock, inline_db

PG_ONLY = "PostgreSQL only (LISTEN/NOTIFY, sequences, savepoints): runs on the VPS test step"

# core §3.2 aims at ~100 ms from commit to wake-up. A shared test machine can stall for longer, so the test allows
# WAKE_BOUND_S and prints what it measured; anything near the bound is worth a look, a miss is a bug.
WAKE_BOUND_S = 1.0
QUIET_S = 0.4


class Listener:
    """`LiveApp._listener()` on its own thread and event loop (psycopg async needs a selector loop on Windows), the
    way the live process runs it. Records when each wake-up arrived and every control payload."""

    def __init__(self, app: LiveApp) -> None:
        self.app = app
        self.wakes: list[float] = []
        self.controls: list[dict[str, Any]] = []
        app.control_payload = self._control  # type: ignore[method-assign]
        self.loop = asyncio.SelectorEventLoop()
        self.task: asyncio.Task[None] | None = None
        self.thread = threading.Thread(target=self._run, name="live-listener", daemon=True)

    def _control(self, raw: str) -> None:
        self.controls.append(json.loads(raw))

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.task = self.loop.create_task(self._main())
        with contextlib.suppress(asyncio.CancelledError):
            self.loop.run_until_complete(self.task)
        self.loop.close()
        connection.close()

    async def _main(self) -> None:
        listening = asyncio.ensure_future(self.app._listener())
        try:
            while True:
                await self.app.wake.wait()
                self.wakes.append(time.monotonic())
                self.app.wake.clear()
        finally:
            listening.cancel()
            with contextlib.suppress(BaseException):
                await listening

    def start(self) -> None:
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.app.listening:
            if time.monotonic() > deadline:
                raise AssertionError("the LISTEN connection never came up")
            time.sleep(0.02)

    def stop(self) -> None:
        if self.task is not None:
            self.loop.call_soon_threadsafe(self.task.cancel)
        self.thread.join(10)

    def wait_for_wake(self, count: int, bound: float = WAKE_BOUND_S) -> float | None:
        deadline = time.monotonic() + bound
        while len(self.wakes) < count and time.monotonic() < deadline:
            time.sleep(0.005)
        return self.wakes[count - 1] if len(self.wakes) >= count else None


@skipUnless(connection.vendor == "postgresql", PG_ONLY)
@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class NotifyTests(CommitTestCase):
    def setUp(self) -> None:
        cache.clear()
        switch.clear_cache()
        self.c = make_company("acme")
        self.owner_id = self.c.owner.pk
        self.listener = Listener(LiveApp(limits=Limits(), background=False))
        self.listener.start()
        self.addCleanup(self.listener.stop)

    def test_a_commit_wakes_the_listener_within_the_bound(self) -> None:
        with transaction.atomic():
            self.assertEqual(events.feed_changed(self.owner_id, ["bell"]), 1)
            time.sleep(QUIET_S)
            self.assertEqual(self.listener.wakes, [], "a NOTIFY must wait for the commit")
        committed = time.monotonic()
        woke = self.listener.wait_for_wake(1)
        self.assertIsNotNone(woke, f"no wake-up within {WAKE_BOUND_S}s of the commit")
        delay_ms = (woke - committed) * 1000  # type: ignore[operator]
        print(f"\n[live] commit -> LISTEN wake-up: {delay_ms:.1f} ms (target ~100 ms, bound {WAKE_BOUND_S * 1000:.0f})")
        self.assertLess(delay_ms, WAKE_BOUND_S * 1000)

    def test_a_rolled_back_change_sends_nothing(self) -> None:
        with contextlib.suppress(RuntimeError), transaction.atomic():
            events.feed_changed(self.owner_id, ["bell"])
            raise RuntimeError("the change failed")
        self.assertIsNone(self.listener.wait_for_wake(1, QUIET_S))
        self.assertFalse(LiveEvent.objects.exists())
        # The connection is still listening: the next commit wakes it.
        with transaction.atomic():
            events.feed_changed(self.owner_id, ["bell"])
        self.assertIsNotNone(self.listener.wait_for_wake(1))

    def test_many_rows_in_one_transaction_wake_after_the_commit(self) -> None:
        with transaction.atomic():
            for _ in range(5):
                events.feed_changed(self.owner_id, ["bell"])
        self.assertIsNotNone(self.listener.wait_for_wake(1))
        time.sleep(QUIET_S)
        # PostgreSQL folds equal payloads in one transaction; different max ids may come as more than one.
        self.assertLessEqual(len(self.listener.wakes), 5)
        self.assertEqual(LiveEvent.objects.count(), 5)

    def test_the_account_delete_control_is_a_notify_payload(self) -> None:
        with transaction.atomic():
            events.company_closed(self.owner_id, "deleted")
        self.assertIsNotNone(self.listener.wait_for_wake(1))
        self.assertEqual(self.listener.controls, [{"o": self.owner_id, "reason": "deleted"}])
        self.assertFalse(LiveEvent.objects.exists())  # NOTIFY only: the delete cascades over the outbox


@skipUnless(connection.vendor == "postgresql", PG_ONLY)
@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class LateCommitTests(CommitTestCase):
    """F-06 with two real transactions: A takes an id first and commits after B."""

    def setUp(self) -> None:
        cache.clear()
        switch.clear_cache()
        self.c = make_company("acme")
        self.owner_id = self.c.owner.pk

    def newest(self) -> int:
        return LiveEvent.objects.order_by("-id").values_list("id", flat=True).first() or 0

    def test_a_late_commit_is_held_as_a_gap_then_filled_and_replayed(self) -> None:
        with transaction.atomic():
            events.feed_changed(self.owner_id, ["seed"])
        clock = FakeClock()
        app = LiveApp(limits=Limits(), clock=clock, run_db=inline_db, background=False)
        asyncio.run(app.start())
        self.assertEqual(app.highest, self.newest())
        since = timezone.now() - timedelta(seconds=1)

        inserted, release, failed = threading.Event(), threading.Event(), []
        held: list[int] = []

        def slow_writer() -> None:
            try:
                with transaction.atomic():
                    events.feed_changed(self.owner_id, ["a"])
                    held.append(LiveEvent.objects.order_by("-id").values_list("id", flat=True)[0])
                    inserted.set()
                    release.wait(10)
            except Exception as error:  # noqa: BLE001
                failed.append(error)
                inserted.set()
            finally:
                connection.close()

        writer = threading.Thread(target=slow_writer)
        writer.start()
        try:
            self.assertTrue(inserted.wait(10))
            self.assertEqual(failed, [])
            with transaction.atomic():
                events.feed_changed(self.owner_id, ["b"])
            a_id, b_id = held[0], self.newest()
            self.assertGreater(b_id, a_id)

            asyncio.run(app.pump())  # reads B; A's id is a gap, the cursor waits below it
            self.assertEqual(app.highest, b_id)
            self.assertIn(a_id, app.gaps)
            self.assertEqual(app.watermark, a_id - 1)
        finally:
            release.set()
            writer.join(10)
        self.assertEqual(failed, [])

        clock.t += 1  # inside gap_settle_s
        asyncio.run(app.pump())
        self.assertNotIn(a_id, app.gaps)
        self.assertEqual(app.counters["late_filled"], 1)
        self.assertEqual(app.watermark, b_id)

        # A client that saw B (cursor = B) and reconnects gets A as a late fill (X-09: ascending id). `late_since`
        # replays every row at or below the cursor made since then, so the seed and B come back too (the client
        # dedupes by id); what matters is that A is there, once, in ascending order.
        replay = store.replay(owner_subject(self.owner_id), b_id, since, self.owner_id)
        self.assertEqual(replay.resync, "")
        ids = [r.id for r in replay.rows]
        self.assertEqual(ids, sorted(set(ids)))
        self.assertIn(a_id, ids)
        self.assertIn(b_id, ids)
        self.assertEqual(next(r for r in replay.rows if r.id == a_id).data, {"kinds": ["a"]})
        # Without the late window (a fresh client at cursor B) A is not replayed: it is below the cursor.
        self.assertNotIn(a_id, [r.id for r in store.replay(owner_subject(self.owner_id), b_id, None,
                                                           self.owner_id).rows])


@skipUnless(connection.vendor == "postgresql", PG_ONLY)
@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class SavepointTests(CommitTestCase):
    """X-02 on a database that enforces column sizes: a failed outbox insert never aborts the caller."""

    def setUp(self) -> None:
        cache.clear()
        switch.clear_cache()
        self.c = make_company("acme")

    def test_a_failed_insert_rolls_back_its_savepoint_only(self) -> None:
        member = self.c.member
        too_long = "m" + "9" * 40  # the recipient column holds 24
        with self.assertLogs("zinwe.live", "ERROR"), transaction.atomic():
            Member.objects.filter(pk=member.pk).update(name="Renamed once")
            self.assertEqual(publish.emit(self.c.owner.pk, "feed.changed", [too_long], lambda _s: {"kinds": []}), 0)
            # Without the savepoint PostgreSQL would refuse this ("current transaction is aborted").
            Member.objects.filter(pk=member.pk).update(name="Renamed twice")
        member.refresh_from_db()
        self.assertEqual(member.name, "Renamed twice")
        self.assertFalse(LiveEvent.objects.exists())
