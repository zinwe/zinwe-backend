"""
BE-01 K4: the live process (z_live.app), in process, as raw ASGI (the style of z_relay/test_relay.py). Handshake and
close codes, replay / resync, the watermark cursor over gaps, heartbeats, typing rooms, limits, control rows, the
long-poll, delivery marks and the 10-minute recheck (contract `core.md` §3.4–§3.15).

The database runs inline on the test's own connection (`run_db`), time is a fake clock, and the loops are driven by
hand (`background=False`: the test calls `pump()` / `tick()`).
"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from typing import Any, Callable
from unittest import mock

from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from z_apps._testing import make_session
from z_apps.models import MemberSession
from z_devices.models import Member, Message
from z_devices.services import send_message

from . import events, store, tickets
from ._testing import LiveCase
from .app import _CLOSE, Clock, Conn, LiveApp, Limits
from .models import LiveEvent


class FakeClock(Clock):
    def __init__(self) -> None:
        self.t = 1000.0
        self.wall = datetime.now(dt_timezone.utc)

    def monotonic(self) -> float:
        return self.t

    def now(self) -> datetime:
        return self.wall + timedelta(seconds=self.t - 1000.0)


def outside_loop(fn: Callable[..., Any], *args: Any) -> Any:
    """Run Django code on the test's own connection. Django keeps DB connections per thread and, while a loop runs,
    per async context too, so a call made inside the loop would open a second connection to the test database
    (and find it locked). Hiding the running loop for the call keeps it on the test's connection and transaction."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return fn(*args)
    asyncio.events._set_running_loop(None)
    try:
        return fn(*args)
    finally:
        asyncio.events._set_running_loop(loop)


async def inline_db(fn: Callable[..., Any], *args: Any) -> Any:
    return outside_loop(fn, *args)


async def settle(n: int = 30) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


class WS:
    """One websocket to the app, driven by the test."""

    def __init__(self, app: LiveApp, headers: dict[str, str] | None = None, ip: str = "10.0.0.1") -> None:
        scope = {"type": "websocket", "path": "/live/ws", "client": (ip, 5000),
                 "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.inbox.put_nowait({"type": "websocket.connect"})
        self.accepted = False
        self.close_code: int | None = None
        self.frames: list[dict[str, Any]] = []
        self.task = asyncio.ensure_future(app(scope, self.receive, self.send))

    async def receive(self) -> dict[str, Any]:
        return await self.inbox.get()

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "websocket.accept":
            self.accepted = True
        elif message["type"] == "websocket.send":
            self.frames.append(json.loads(message["text"]))
        elif message["type"] == "websocket.close":
            self.close_code = message.get("code")

    def say(self, frame: Any) -> None:
        text = frame if isinstance(frame, str) else json.dumps(frame)
        self.inbox.put_nowait({"type": "websocket.receive", "text": text})

    def auth(self, ticket: str, cursor: Any = None) -> None:
        frame: dict[str, Any] = {"op": "auth", "ticket": ticket}
        if cursor is not None:
            frame["cursor"] = str(cursor)
        self.say(frame)

    def kinds(self) -> list[str]:
        return [f["t"] for f in self.frames]

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [f for f in self.frames if f["t"] == kind]

    async def gone(self) -> None:
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 2)


class Poll:
    """One GET /live/poll."""

    def __init__(self, app: LiveApp, ticket: str, after: int | str = 0, wait: float = 0) -> None:
        scope = {"type": "http", "method": "GET", "path": "/live/poll",
                 "query_string": f"after={after}&wait={wait}".encode(),
                 "headers": [(b"authorization", f"Live {ticket}".encode())] if ticket else []}
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.inbox.put_nowait({"type": "http.request", "body": b"", "more_body": False})
        self.status: int | None = None
        self.body = b""
        self.task = asyncio.ensure_future(app(scope, self.receive, self.send))

    async def receive(self) -> dict[str, Any]:
        return await self.inbox.get()

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
        else:
            self.body += message.get("body", b"")

    async def result(self) -> Poll:
        await asyncio.wait_for(self.task, 3)
        return self

    def json(self) -> Any:
        return json.loads(self.body)


async def http(app: LiveApp, method: str, path: str, headers: list[tuple[bytes, bytes]] | None = None,
               client: tuple[str, int] | None = ("127.0.0.1", 50000)) -> tuple[int, Any]:
    out: dict[str, Any] = {}

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            out["status"] = message["status"]
        else:
            out["body"] = json.loads(message["body"])

    await app({"type": "http", "method": method, "path": path, "headers": headers or [], "client": client}, receive,
              send)
    return out["status"], out.get("body")


class _Case(LiveCase):
    def setUp(self) -> None:
        super().setUp()
        self.clock = FakeClock()
        self.o = f"o{self.c.owner.pk}"
        self.k = f"m{self.c.member.pk}"
        _, self.priya_token = make_session(self.priya)

    def ticket(self, header: str) -> str:
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=header)
        body = api.post("/api/live/ticket/", {}, format="json").json()
        return body["ticket"]

    def owner_ticket(self) -> str:
        return self.ticket(f"Token {self.c.owner_token}")

    def karan_ticket(self) -> str:
        return self.ticket(f"Member {self.c.member_token}")

    def make_app(self, **limits: Any) -> LiveApp:
        return LiveApp(limits=Limits(**limits), clock=self.clock, run_db=inline_db, background=False)

    def go(self, coro_fn: Callable[[], Any]) -> Any:
        return asyncio.run(coro_fn())

    def add(self, recipient: str, type: str = "feed.changed", data: Any = None, **kw: Any) -> LiveEvent:
        return outside_loop(lambda: LiveEvent.objects.create(owner=self.c.owner, recipient=recipient, type=type,
                                                             data={"n": 1} if data is None else data, **kw))

    def keep_newest(self) -> None:
        """Start z_live on an outbox as production keeps it. `services.prune` never deletes the newest row, so a used
        outbox is never empty and z_live starts at its real head. A test outbox that is empty is not: SQLite rolls its
        id counter back with each test (the next id is 1), PostgreSQL never rolls a sequence back (the next id is
        whatever earlier tests left, e.g. 2119). There z_live would start at 0, open every lower id as a gap (W stays
        0 for 5 s) and answer a poll `after=0` with `cursor_too_old`, so a test would pass on one database and fail
        on the other. One row of the other company (no subject here ever sees it) makes both start at the head."""
        if not LiveEvent.objects.exists():
            other = self.other.owner
            LiveEvent.objects.create(owner=other, recipient=f"o{other.pk}", type="feed.changed", data={"n": 0})

    async def started(self, **limits: Any) -> LiveApp:
        outside_loop(self.keep_newest)
        app = self.make_app(**limits)
        await app.start()
        return app

    async def connect(self, app: LiveApp, ticket: str, cursor: Any = None, **kw: Any) -> WS:
        ws = WS(app, **kw)
        ws.auth(ticket, cursor)
        await settle()
        return ws


class HandshakeTests(_Case):
    def test_health_routes_and_lifespan(self) -> None:
        async def go() -> None:
            app = self.make_app()
            sent: list[str] = []
            inbox = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

            async def receive() -> dict[str, Any]:
                return inbox.pop(0)

            async def send(message: dict[str, Any]) -> None:
                sent.append(message["type"])

            await app({"type": "lifespan"}, receive, send)
            self.assertEqual(sent, ["lifespan.startup.complete", "lifespan.shutdown.complete"])
            status, body = await http(app, "GET", "/live/health")
            self.assertEqual((status, body["ok"], body["connections"], body["listening"]), (200, True, 0, False))
            self.assertEqual((await http(app, "POST", "/live/poll"))[0], 405)
            self.assertEqual((await http(app, "GET", "/live/other"))[0], 404)

        self.go(go)

    def test_health_shows_counts_only_to_a_direct_local_call(self) -> None:
        async def go() -> None:
            app = await self.started()
            status, body = await http(app, "GET", "/live/health")  # the deploy's 127.0.0.1:<live port> check
            self.assertEqual(status, 200)
            self.assertIn("connections", body)
            self.assertIn("open_gaps", body)
            # Through nginx (it always sets X-Forwarded-For on /live/*), whatever the peer: ok only.
            proxied = [(b"x-forwarded-for", b"203.0.113.9")]
            self.assertEqual(await http(app, "GET", "/live/health", headers=proxied), (200, {"ok": True}))
            local_proxied = [(b"x-forwarded-for", b"127.0.0.1")]
            self.assertEqual(await http(app, "GET", "/live/health", headers=local_proxied), (200, {"ok": True}))
            # A peer that is not this machine (no proxy header at all): ok only.
            self.assertEqual(await http(app, "GET", "/live/health", client=("198.51.100.4", 443)), (200, {"ok": True}))
            self.assertEqual(await http(app, "GET", "/live/health", client=None), (200, {"ok": True}))
            status, body = await http(app, "GET", "/live/health", client=("::1", 50000))
            self.assertIn("connections", body)

        self.go(go)

    def test_health_is_503_while_the_postgresql_listener_is_down(self) -> None:
        async def go() -> None:
            app = await self.started()
            app.listener_expected = True  # what start() sets on PostgreSQL
            app.listening = False
            status, body = await http(app, "GET", "/live/health")
            self.assertEqual((status, body["ok"], body["listening"]), (503, False, False))
            self.assertEqual(await http(app, "GET", "/live/health", headers=[(b"x-forwarded-for", b"203.0.113.9")]),
                             (503, {"ok": False}))
            app.listening = True
            self.assertEqual((await http(app, "GET", "/live/health"))[0], 200)

        self.go(go)

    def test_no_auth_frame_closes_4408(self) -> None:
        async def go() -> None:
            app = await self.started(auth_timeout_s=0.05)
            ws = WS(app)
            await asyncio.wait_for(ws.task, 2)
            self.assertTrue(ws.accepted)
            self.assertEqual(ws.close_code, 4408)

        self.go(go)

    def test_bad_first_frames(self) -> None:
        async def go() -> None:
            app = await self.started(max_frame_bytes=200)
            cases = [("not json", 4400), (json.dumps({"op": "ping"}), 4400), ("x" * 300, 1009),
                     (json.dumps({"op": "auth", "ticket": "forged"}), 4401),
                     (json.dumps({"op": "auth", "ticket": "t", "cursor": "-1"}), 4400)]
            for text, code in cases:
                ws = WS(app)
                ws.say(text)
                await asyncio.wait_for(ws.task, 2)
                self.assertEqual(ws.close_code, code, text[:40])
            ws = WS(app)
            ws.inbox.put_nowait({"type": "websocket.receive", "bytes": b"{}"})
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual(ws.close_code, 4400)

        self.go(go)

    def test_a_ticket_works_once_and_expires(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            first = await self.connect(app, ticket)
            self.assertEqual(first.kinds(), ["ready", "synced"])
            self.assertEqual(first.frames[0]["subject"], self.o)
            again = await self.connect(app, ticket)
            await asyncio.wait_for(again.task, 2)
            self.assertEqual((again.close_code, again.frames), (4401, [{"t": "closing", "code": 4401,
                                                                        "reason": "ticket_used"}]))
            await first.gone()

        self.go(go)
        old = self.owner_ticket()
        with mock.patch("time.time", return_value=timezone.now().timestamp() + 61):
            self.assertIsNone(tickets.read(old))

    def test_a_dead_session_or_company_off_is_refused(self) -> None:
        member = self.karan_ticket()
        owner = self.owner_ticket()
        MemberSession.objects.filter(member=self.c.member).update(revoked_at=timezone.now(),
                                                                  revoke_reason="signed_out")
        from . import switch

        switch.set_mode(self.c.owner, "off")

        async def go() -> None:
            app = await self.started()
            ws = await self.connect(app, member)
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual((ws.close_code, ws.frames[0]["reason"]), (4401, "session_revoked"))
            ws = await self.connect(app, owner)
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual((ws.close_code, ws.frames[0]["reason"]), (4403, "company_off"))

        self.go(go)

    def test_origin_is_checked_before_accept(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            with self.settings(CORS_ALLOWED_ORIGINS=["https://app.zinwe.io"], ZINWE_APP_URL="", DEBUG=False,
                               ZINWE_LIVE_EXTENSION_IDS=["abc"]):
                bad = WS(app, headers={"Origin": "https://evil.example"})
                await asyncio.wait_for(bad.task, 2)
                self.assertEqual((bad.accepted, bad.close_code), (False, 4403))
                self.assertTrue(app.origin_ok({"origin": "chrome-extension://abc"}))
                self.assertTrue(app.origin_ok({}))
                good = await self.connect(app, ticket, headers={"Origin": "https://app.zinwe.io/"})
                self.assertEqual(good.kinds(), ["ready", "synced"])
                await good.gone()

        self.go(go)


class StreamTests(_Case):
    def test_rows_are_written_to_the_subject_with_a_cursor(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            ws = await self.connect(app, ticket)
            a = self.add(self.o, data={"kinds": ["alert"]})
            self.add(self.k)
            self.add(self.o, "session.revoked", {"sids": ["t0000000000000000"], "reason": "x"})
            await app.pump()
            await settle()
            evs = ws.of("ev")
            self.assertEqual([(e["id"], e["type"], e["data"]) for e in evs],
                             [(str(a.pk), "feed.changed", {"kinds": ["alert"]})])
            # Past the other subject's row and the control row: nothing of this subject waits below W.
            self.assertEqual((evs[0]["cursor"], app.watermark), (str(a.pk + 2), a.pk + 2))
            self.assertNotIn("closing", ws.kinds())  # another sid's revoke
            await ws.gone()

        self.go(go)

    def test_replay_from_a_cursor_then_synced(self) -> None:
        rows = [self.add(self.o) for _ in range(3)]
        self.add(self.k)
        ticket, second = self.owner_ticket(), self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            ws = await self.connect(app, ticket, cursor=rows[1].pk)
            # id > cursor, plus this subject's rows <= cursor of the last 10 minutes (late fills, F-06): one list in
            # ascending id (X-09); the client dedupes by id.
            self.assertEqual(ws.kinds(), ["ready", "ev", "ev", "ev", "synced"])
            self.assertEqual([e["id"] for e in ws.of("ev")], [str(r.pk) for r in rows])
            self.assertEqual(ws.of("synced")[0]["replayed"], 3)
            self.assertEqual(ws.of("synced")[0]["cursor"], str(rows[2].pk + 1))
            await ws.gone()
            # Rows older than 10 minutes: only id > cursor.
            outside_loop(lambda: LiveEvent.objects.update(created_at=timezone.now() - timedelta(minutes=11)))
            later = await self.connect(app, second, cursor=rows[1].pk)
            self.assertEqual([e["id"] for e in later.of("ev")], [str(rows[2].pk)])
            await later.gone()

        self.go(go)

    def test_resync_reasons(self) -> None:
        rows = [self.add(self.o) for _ in range(4)]
        LiveEvent.objects.filter(pk__in=[rows[0].pk, rows[1].pk]).delete()
        tickets_ = [self.owner_ticket() for _ in range(3)]

        async def go() -> None:
            app = await self.started()
            unknown = await self.connect(app, tickets_[0], cursor=rows[-1].pk + 50)
            old = await self.connect(app, tickets_[1], cursor=rows[0].pk - 1)
            fine = await self.connect(app, tickets_[2], cursor=rows[1].pk)  # lo - 1: still served
            self.assertEqual(unknown.of("resync")[0]["reason"], "cursor_unknown")
            self.assertEqual(old.of("resync")[0]["reason"], "cursor_too_old")
            self.assertEqual(fine.kinds(), ["ready", "ev", "ev", "synced"])
            for ws in (unknown, old, fine):
                await ws.gone()

        self.go(go)

    def test_backlog_too_big(self) -> None:
        LiveEvent.objects.bulk_create([LiveEvent(owner=self.c.owner, recipient=self.o, type="feed.changed")
                                       for _ in range(502)])
        first = LiveEvent.objects.order_by("id").first()
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            ws = await self.connect(app, ticket, cursor=first.pk)
            self.assertEqual([f["t"] for f in ws.frames], ["ready", "resync"])
            self.assertEqual(ws.frames[1]["reason"], "backlog_too_big")
            await ws.gone()

        self.go(go)

    def test_a_gap_holds_the_cursor_until_it_fills_or_settles(self) -> None:
        base = self.add(self.k).pk
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            ws = await self.connect(app, ticket)
            self.add(self.o, id=base + 2)               # id base+1 is still being written by a slow transaction
            await app.pump()
            await settle()
            self.assertEqual(app.watermark, base)
            self.assertEqual(ws.of("ev")[-1]["cursor"], str(base))
            self.add(self.o, id=base + 1)               # the gap fills (late)
            await app.pump()
            await settle()
            ev = ws.of("ev")[-1]
            self.assertEqual((ev["id"], ev["cursor"]), (str(base + 1), str(base + 2)))
            self.assertEqual(app.counters["late_filled"], 1)
            # A gap that never fills stops holding W after 5 s, and is dropped after 10 min.
            self.add(self.o, id=base + 4)
            await app.pump()
            self.assertEqual(app.watermark, base + 2)
            self.clock.t += 6
            await app.tick()
            self.assertEqual(app.watermark, base + 4)
            self.clock.t += 600
            await app.pump()
            self.assertEqual((app.gaps, app.counters["late_gap_expired"]), ({}, 1))
            await ws.gone()

        self.go(go)

    def test_start_up_reopens_recent_gaps(self) -> None:
        a = self.add(self.o)
        self.add(self.o, id=a.pk + 3)

        async def go() -> None:
            app = await self.started()
            self.assertEqual(set(app.gaps), {a.pk + 1, a.pk + 2})
            self.assertEqual((app.highest, app.watermark), (a.pk + 3, a.pk))

        self.go(go)

    def test_heartbeat_after_quiet(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started(heartbeat_s=25)
            ws = await self.connect(app, ticket)
            self.add(self.k)
            await app.pump()
            await app.tick()
            await settle()
            self.assertNotIn("hb", ws.kinds())
            self.clock.t += 25
            await app.tick()
            await settle()
            hb = ws.of("hb")
            self.assertEqual(len(hb), 1)
            self.assertEqual(hb[0]["cursor"], str(app.watermark))  # a quiet subject's cursor still moves on
            await ws.gone()

        self.go(go)


class FrameTests(_Case):
    def test_ping_and_unknown_ops(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            ws = await self.connect(app, ticket)
            ws.say({"op": "ping", "n": 7})
            ws.say({"op": "dance"})
            ws.say("[1]")
            await settle()
            self.assertEqual(ws.frames[2:], [
                {"t": "pong", "n": 7},
                {"t": "error", "code": "bad_frame", "detail": "Unknown op."},
                {"t": "error", "code": "bad_frame", "detail": "Frames are JSON objects."},
            ])
            await ws.gone()

        self.go(go)

    def test_frame_flood(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started(frames_per_10s=3, frames_per_min=5)
            ws = await self.connect(app, ticket)
            for i in range(6):
                ws.say({"op": "ping", "n": i})
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual([f["t"] for f in ws.frames[2:]], ["pong", "pong", "pong", "error", "error", "closing"])
            self.assertEqual(ws.close_code, 4429)

        self.go(go)

    def test_typing_goes_to_the_other_room_members_only(self) -> None:
        owner_a, owner_b, karan, priya = (self.owner_ticket(), self.owner_ticket(), self.karan_ticket(),
                                          self.ticket(f"Member {self.priya_token}"))
        room = f"a{self.c.member.pk}"

        async def go() -> None:
            app = await self.started()
            o1 = await self.connect(app, owner_a)
            o2 = await self.connect(app, owner_b)
            k = await self.connect(app, karan)
            p = await self.connect(app, priya)
            o1.say({"op": "typing", "room": room, "state": "on"})
            o1.say({"op": "typing", "room": room, "state": "on"})  # within 2 s: dropped
            await settle()
            typing = k.of("typing")
            self.assertEqual(len(typing), 1)
            self.assertEqual((typing[0]["room"], typing[0]["by"]["kind"], typing[0]["state"], typing[0]["expires_in"]),
                             (room, "owner", "on", 6))
            self.assertEqual((o2.of("typing"), p.of("typing")), ([], []))  # not the sender's own, not outsiders
            p.say({"op": "typing", "room": room, "state": "on"})
            p.say({"op": "typing", "room": "x1", "state": "on"})
            await settle()
            self.assertEqual([e["code"] for e in p.of("error")], ["bad_room", "bad_frame"])
            self.clock.t += 2
            o1.say({"op": "typing", "room": room, "state": "on"})
            await settle()
            self.assertEqual(len(k.of("typing")), 2)
            for ws in (o1, o2, k, p):
                await ws.gone()

        self.go(go)


class LimitTests(_Case):
    def test_a_subject_over_its_cap_closes_the_oldest_4409(self) -> None:
        first, second = self.karan_ticket(), self.ticket(f"Device {self.c.device_token}")

        async def go() -> None:
            app = await self.started(sockets_member=1)
            a = await self.connect(app, first)
            b = await self.connect(app, second)
            await asyncio.wait_for(a.task, 2)
            self.assertEqual((a.close_code, a.frames[-1]), (4409, {"t": "closing", "code": 4409,
                                                                   "reason": "replaced"}))
            self.assertEqual(b.kinds(), ["ready", "synced"])
            await b.gone()

        self.go(go)

    def test_per_ip_and_total_limits(self) -> None:
        one, two = self.owner_ticket(), self.owner_ticket()

        async def go() -> None:
            app = await self.started(sockets_per_ip=1)
            a = await self.connect(app, one)
            b = await self.connect(app, two)
            await asyncio.wait_for(b.task, 2)
            self.assertEqual(b.close_code, 4429)
            await a.gone()
            self.assertEqual(app.by_ip, {})
            full = await self.started(sockets_total=0)
            c = WS(full)
            await asyncio.wait_for(c.task, 2)
            self.assertEqual(c.close_code, 1013)

        self.go(go)


class ControlTests(_Case):
    def test_session_revoked_closes_only_that_sid(self) -> None:
        karan, pc = self.karan_ticket(), self.ticket(f"Device {self.c.device_token}")
        sid = tickets.read(karan)["sid"]

        async def go() -> None:
            app = await self.started()
            a = await self.connect(app, karan)
            b = await self.connect(app, pc)
            self.add(self.k, "session.revoked", {"sids": [sid], "reason": "signed_out"})
            await app.pump()
            await asyncio.wait_for(a.task, 2)
            self.assertEqual((a.close_code, a.frames[-1]["reason"]), (4401, "signed_out"))
            self.assertIsNone(b.close_code)
            self.assertNotIn("ev", a.kinds() + b.kinds())  # control rows are never forwarded
            await b.gone()

        self.go(go)

    def test_member_company_and_live_off_controls(self) -> None:
        karans = [self.karan_ticket(), self.ticket(f"Device {self.c.device_token}")]
        owners = [self.owner_ticket(), self.owner_ticket()]

        async def go() -> None:
            app = await self.started()
            k1, k2 = [await self.connect(app, t) for t in karans]
            self.add(self.k, "member.closed", {"reason": "removed"})
            await app.pump()
            await settle()
            self.assertEqual((k1.close_code, k2.close_code), (4401, 4401))
            o1 = await self.connect(app, owners[0])
            self.add(self.o, "live.off", {"reason": "live_off"})
            await app.pump()
            await settle()
            self.assertEqual((o1.close_code, o1.frames[-1]["reason"]), (4403, "live_off"))
            o2 = await self.connect(app, owners[1])
            app.control_payload(json.dumps({"o": self.c.owner.pk, "reason": "deleted"}))
            app.control_payload("not json")
            await settle()
            self.assertEqual((o2.close_code, o2.frames[-1]["reason"]), (4401, "deleted"))

        self.go(go)

    def test_company_closed(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            ws = await self.connect(app, ticket)
            self.add(self.o, "company.closed", {"reason": "blocked"})
            await app.pump()
            await settle()
            self.assertEqual((ws.close_code, ws.frames[-1]["reason"]), (4401, "blocked"))

        self.go(go)

    def test_the_ten_minute_recheck_closes_a_dead_session(self) -> None:
        ticket = self.karan_ticket()

        async def go() -> None:
            app = await self.started(recheck_s=600)
            ws = await self.connect(app, ticket)
            outside_loop(lambda: MemberSession.objects.filter(member=self.c.member).update(
                revoked_at=timezone.now(), revoke_reason="signed_out"))
            self.clock.t += 599
            await app.tick()
            await settle()
            self.assertIsNone(ws.close_code)
            self.clock.t += 1
            await app.tick()
            await settle()
            self.assertEqual((ws.close_code, ws.frames[-1]["reason"]), (4401, "session_revoked"))

        self.go(go)

    def test_admin_lines_written_to_a_member_are_marked_delivered(self) -> None:
        ticket = self.karan_ticket()
        message = send_message(self.c.owner, self.c.member, "Hi", "Check", Message.Severity.INFO)
        Message.objects.filter(pk=message.pk).update(delivered_at=None)

        async def go() -> None:
            app = await self.started()
            ws = await self.connect(app, ticket)
            def emit_line() -> None:
                with transaction.atomic():
                    events.admin_line_new(message)

            outside_loop(emit_line)
            await app.pump()
            await settle()
            self.assertEqual(ws.of("ev")[0]["type"], "admin_chat.message.new")
            await app.tick()
            await ws.gone()

        self.go(go)
        message.refresh_from_db()
        self.assertIsNotNone(message.delivered_at)
        read = LiveEvent.objects.filter(type="admin_chat.read").order_by("id")
        self.assertEqual({r.recipient for r in read}, {self.o, self.k})
        self.assertEqual(read.first().data["state"], "delivered")
        self.assertEqual(read.first().data["ids"], [message.pk])


class PollTests(_Case):
    def test_events_then_next_ticket_and_the_one_second_rule(self) -> None:
        ticket = self.owner_ticket()
        row = self.add(self.o)
        self.add(self.k)

        async def go() -> None:
            app = await self.started()
            first = await Poll(app, ticket, after=row.pk - 1).result()
            self.assertEqual(first.status, 200)
            body = first.json()
            self.assertEqual([e["id"] for e in body["events"]], [str(row.pk)])
            self.assertEqual(body["cursor"], str(row.pk + 1))
            nxt = body["next_ticket"]
            self.assertEqual(tickets.stream_of(tickets.read(nxt, tickets.POLL_MAX_AGE)),
                             tickets.read(ticket, tickets.POLL_MAX_AGE)["n"])
            too_soon = await Poll(app, nxt, after=body["cursor"]).result()
            self.assertEqual((too_soon.status, too_soon.json()["code"]), (429, "rate_limited"))
            self.clock.t += 1
            empty = await Poll(app, nxt, after=body["cursor"]).result()
            self.assertEqual((empty.status, empty.json()["events"]), (200, []))

        self.go(go)

    def test_a_held_poll_wakes_on_a_new_row(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            head = app.watermark
            held = Poll(app, ticket, after=head, wait=2)
            await settle()
            self.assertIsNone(held.status)
            row = self.add(self.o)
            await app.pump()
            await held.result()
            self.assertEqual([e["id"] for e in held.json()["events"]], [str(row.pk)])

        self.go(go)

    def test_an_empty_wait_answers_empty(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            r = await Poll(app, ticket, after=app.watermark, wait=0.05).result()
            self.assertEqual((r.status, r.json()["events"]), (200, []))
            self.assertIn("next_ticket", r.json())

        self.go(go)

    def test_refusals_and_resync(self) -> None:
        good = self.owner_ticket()
        stale = self.karan_ticket()
        MemberSession.objects.filter(member=self.c.member).update(revoked_at=timezone.now(),
                                                                  revoke_reason="signed_out")

        async def go() -> None:
            app = await self.started()
            self.assertEqual((await Poll(app, "nope").result()).status, 401)
            self.assertEqual((await Poll(app, good, after="x").result()).status, 400)
            r = await Poll(app, stale).result()
            self.assertEqual((r.status, r.json()["code"]), (401, "session_revoked"))
            r = await Poll(app, good, after=999999).result()
            self.assertEqual((r.status, r.json()["resync"], r.json()["reason"]), (200, True, "cursor_unknown"))

        self.go(go)

    def test_a_poll_stream_counts_toward_the_subject_cap(self) -> None:
        polls = [self.owner_ticket(), self.owner_ticket(), self.owner_ticket()]

        async def go() -> None:
            app = await self.started(sockets_owner=1)
            held = Poll(app, polls[0], after=app.watermark, wait=2)
            await settle()
            self.assertIsNone(held.status)
            second = await Poll(app, polls[1], after=app.watermark).result()
            self.assertEqual(second.status, 429)  # the place is taken by a stream that is polling now
            self.add(self.o)
            await app.pump()
            self.assertEqual((await held.result()).status, 200)
            # Now idle: a new stream takes its place (the idle one is forgotten), never a 429.
            third = await Poll(app, polls[2], after=app.watermark).result()
            self.assertEqual(third.status, 200)
            self.assertEqual(app._subject_count(self.o), 1)

        self.go(go)


# --- wave 3: K3/K4 review fixes ---------------------------------------------------------------------------------------


class SlowWS(WS):
    """A client that never reads: every `websocket.send` waits until `release` is set."""

    def __init__(self, app: LiveApp, release: asyncio.Event) -> None:
        self.release = release
        super().__init__(app)

    async def send(self, message: dict[str, Any]) -> None:
        if message["type"] == "websocket.send":
            await self.release.wait()
        await super().send(message)


class Wave3Tests(_Case):
    def hooked(self, before: Any = None, after: Any = None, **limits: Any) -> LiveApp:
        """An app whose DB calls run inline, with `before(fn, args)` / `after(fn, args)` awaited around each one."""
        async def run_db(fn: Callable[..., Any], *args: Any) -> Any:
            if before is not None:
                await before(fn, args)
            out = outside_loop(fn, *args)
            if after is not None:
                await after(fn, args)
            return out

        return LiveApp(limits=Limits(**limits), clock=self.clock, run_db=run_db, background=False)

    def revoke_row(self, subject: str, sid: str) -> store.Row:
        return store.Row(0, subject, "session.revoked", "", {"sids": [sid], "reason": "signed_out"}, False,
                         self.c.owner.pk)

    # finding 1
    def test_a_row_routed_while_a_timed_out_poll_resumes_is_not_lost(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            real_wait = asyncio.wait
            made: list[LiveEvent] = []

            async def racing_wait(fs: Any, *, timeout: Any = None, return_when: Any = asyncio.ALL_COMPLETED) -> Any:
                done, pending = await real_wait(fs, timeout=timeout, return_when=return_when)
                if not done and not made:
                    made.append(self.add(self.o))
                    await app.pump()  # routed before the timed-out poll resumes: its waiter is set, not yet done
                return done, pending

            with mock.patch.object(asyncio, "wait", racing_wait):
                first = await Poll(app, ticket, after=app.watermark, wait=0.05).result()
            body = first.json()
            self.assertEqual(body["events"], [])
            self.assertLess(int(body["cursor"]), made[0].pk)
            self.clock.t += 1
            nxt = await Poll(app, body["next_ticket"], after=body["cursor"]).result()
            self.assertEqual([e["id"] for e in nxt.json()["events"]], [str(made[0].pk)])

        self.go(go)

    # findings 2, 14
    def test_a_signed_out_phone_poll_never_kicks_a_live_socket(self) -> None:
        pc = self.ticket(f"Device {self.c.device_token}")
        session, phone_token = make_session(self.c.member)
        phone = self.ticket(f"Member {phone_token}")
        MemberSession.objects.filter(pk=session.pk).update(revoked_at=timezone.now(), revoke_reason="signed_out")

        async def go() -> None:
            app = await self.started(sockets_member=1)
            ws = await self.connect(app, pc)
            r = await Poll(app, phone, after=app.watermark).result()
            self.assertEqual((r.status, r.json()["code"]), (401, "session_revoked"))
            self.assertIsNone(ws.close_code)
            self.assertEqual(app.streams, {})
            await ws.gone()

        self.go(go)

    # findings 5, 14
    def test_streams_and_sockets_share_the_cap_and_idle_streams_go_first(self) -> None:
        pc = self.ticket(f"Device {self.c.device_token}")
        polls = [self.karan_ticket() for _ in range(4)]
        second_socket = self.karan_ticket()

        async def go() -> None:
            app = await self.started(sockets_member=2)
            ws = await self.connect(app, pc)
            self.assertEqual((await Poll(app, polls[0], after=app.watermark).result()).status, 200)
            # Socket + an idle stream = the cap: a new stream forgets the idle one, never the socket.
            self.assertEqual((await Poll(app, polls[1], after=app.watermark).result()).status, 200)
            held = Poll(app, polls[2], after=app.watermark, wait=2)
            await settle()
            self.assertIsNone(held.status)
            self.assertEqual(app._subject_count(self.k), 2)  # the socket + the held stream
            # No idle stream left: a new stream is refused, the socket stays.
            refused = await Poll(app, polls[3], after=app.watermark).result()
            self.assertEqual((refused.status, refused.json()["retry_after"]), (429, 30))
            self.assertIsNone(ws.close_code)
            # A new socket replaces the oldest socket (streams count, so sockets + streams stay at the cap).
            ws2 = await self.connect(app, second_socket)
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual(ws.close_code, 4409)
            self.assertEqual(ws2.kinds(), ["ready", "synced"])
            self.assertEqual(app._subject_count(self.k), 2)
            self.add(self.k)
            await app.pump()
            await held.result()
            await ws2.gone()

        self.go(go)

    # finding 6
    def test_a_gap_filled_during_a_poll_answer_reaches_the_next_poll(self) -> None:
        base = self.add(self.k).pk
        ticket = self.owner_ticket()
        fired: list[bool] = []
        holder: dict[str, LiveApp] = {}

        async def after(fn: Any, args: Any) -> None:
            if fn is store.replay and not fired:
                fired.append(True)
                self.clock.t += 0.5
                self.add(self.o, id=base + 1)  # the slow transaction commits while the answer is being made
                await holder["app"].pump()
                self.clock.t += 0.5

        async def go() -> None:
            app = holder["app"] = self.hooked(after=after)
            await app.start()
            self.add(self.o, id=base + 2)
            await app.pump()
            self.clock.t += 6
            await app.tick()
            self.assertEqual(app.watermark, base + 2)  # the gap settled; the cursor passes it
            first = (await Poll(app, ticket, after=base + 2).result()).json()
            self.assertEqual(([e["id"] for e in first["events"]], first["cursor"]), ([str(base + 2)], str(base + 2)))
            self.clock.t += 1
            second = (await Poll(app, first["next_ticket"], after=first["cursor"]).result()).json()
            self.assertEqual([e["id"] for e in second["events"]], [str(base + 1)])

        self.go(go)

    # findings 4, 13
    def test_a_bad_cursor_or_a_failed_replay_leaves_nothing_behind(self) -> None:
        tickets_ = [self.owner_ticket() for _ in range(3)]

        async def go() -> None:
            app = await self.started()
            ws = WS(app)
            ws.say({"op": "auth", "ticket": tickets_[0], "cursor": "\u00b2"})  # isdigit() is True, int() refuses
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual(ws.close_code, 4400)
            ws = WS(app)
            ws.say({"op": "auth", "ticket": tickets_[0], "cursor": True})
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual(ws.close_code, 4400)
            self.assertEqual((await Poll(app, tickets_[1], after="\u00b2").result()).status, 400)
            with mock.patch.object(store, "replay", side_effect=RuntimeError("database is locked")), \
                    self.assertLogs("zinwe.live", "ERROR"):
                ws = await self.connect(app, tickets_[2], cursor=app.watermark)
                await asyncio.wait_for(ws.task, 2)
            self.assertEqual((ws.close_code, ws.frames[-1]["reason"]), (1013, "try_again"))
            self.assertEqual((app.conns, app.by_subject, app.by_ip), (set(), {}, {}))

        self.go(go)

    # finding 8
    def test_close_drops_the_backlog_and_sends_the_close_first(self) -> None:
        async def go() -> None:
            app = self.make_app()
            conn = Conn(send=None, ip="x", ticket={}, opened=0.0, subject=self.o)  # type: ignore[arg-type]
            for i in range(3):
                conn.queue.put_nowait({"t": "ev", "id": str(i)})
            app.close(conn, 4401, "signed_out")
            out = []
            while not conn.queue.empty():
                out.append(conn.queue.get_nowait())
            self.assertEqual(out, [{"t": "closing", "code": 4401, "reason": "signed_out"}, _CLOSE])

        self.go(go)

    # findings 9, 15
    def test_room_answers_are_capped_and_pruned_and_probing_closes_4429(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started(room_cache_max=2, bad_rooms_per_min=2)
            ws = await self.connect(app, ticket)
            for n in (1, 2, 3):
                ws.say({"op": "typing", "room": f"g{900000 + n}", "state": "off"})
                await settle()
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual([e["code"] for e in ws.of("error")], ["bad_room", "bad_room"])
            self.assertEqual((ws.close_code, ws.frames[-1]["reason"]), (4429, "too_many_bad_rooms"))
            self.assertEqual(list(app.rooms), ["g900002", "g900003"])  # the oldest answer was dropped
            self.clock.t += 61
            await app.tick()
            self.assertEqual(app.rooms, {})

        self.go(go)

    # findings 10, 17 (1)
    def test_a_revoke_routed_during_the_handshake_check_is_not_missed(self) -> None:
        karan = self.karan_ticket()
        sid = tickets.read(karan)["sid"]
        holder: dict[str, LiveApp] = {}

        async def after(fn: Any, args: Any) -> None:
            if fn is store.check:
                holder["app"].control(self.revoke_row(self.k, sid))

        async def go() -> None:
            app = holder["app"] = self.hooked(after=after)
            await app.start()
            ws = await self.connect(app, karan)
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual((ws.close_code, ws.frames[-1]["reason"]), (4401, "signed_out"))
            self.assertEqual(app.conns, set())

        self.go(go)

    # finding 17 (2)
    def test_a_control_row_ends_a_held_poll_at_once(self) -> None:
        karan = self.karan_ticket()
        sid = tickets.read(karan)["sid"]

        async def go() -> None:
            app = await self.started()
            held = Poll(app, karan, after=app.watermark, wait=20)
            await settle()
            self.assertIsNone(held.status)
            self.add(self.k, "session.revoked", {"sids": [sid], "reason": "signed_out"})
            await app.pump()
            await held.result()
            self.assertEqual((held.status, held.json()["code"]), (401, "signed_out"))
            self.assertEqual(app.held_polls, set())

        self.go(go)

    # findings 11, 16
    def test_the_recheck_runs_beside_the_ticker_in_batches(self) -> None:
        ticket = self.karan_ticket()
        gate: dict[str, asyncio.Event] = {}
        calls: list[int] = []

        async def before(fn: Any, args: Any) -> None:
            if fn is store.check_many:
                calls.append(len(args[0]))
                await gate["open"].wait()

        async def go() -> None:
            gate["open"] = asyncio.Event()
            app = self.hooked(before=before, recheck_s=600, heartbeat_s=25)
            await app.start()
            ws = await self.connect(app, ticket)
            outside_loop(lambda: MemberSession.objects.filter(member=self.c.member).update(
                revoked_at=timezone.now(), revoke_reason="signed_out"))
            self.clock.t += 600
            await app.tick()  # starts the recheck and returns although the recheck waits for the DB
            await settle()
            self.assertFalse(app._recheck_task.done())
            self.clock.t += 25
            await app.tick()  # the ticker keeps going: heartbeats still go out
            await settle()
            self.assertEqual(len(ws.of("hb")), 2)
            self.assertIsNone(ws.close_code)
            gate["open"].set()
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual((ws.close_code, ws.frames[-1]["reason"]), (4401, "session_revoked"))
            self.assertEqual(calls, [1])

        self.go(go)

    def test_the_batched_check_reads_each_kind_once(self) -> None:
        sessions = [make_session(self.c.member)[0] for _ in range(4)]
        datas = [{"a": "member", "s": self.k, "o": self.c.owner.pk, "m": self.c.member.pk, "sid": f"s{s.pk.hex}"}
                 for s in sessions]
        owner = tickets.read(self.owner_ticket())
        pc = tickets.read(self.ticket(f"Device {self.c.device_token}"))
        from . import sessions as live_sessions

        with self.assertNumQueries(7):  # sessions, app access, PCs, owners, tokens, switch, plan
            one = live_sessions.check_many(datas[:1] + [owner, pc])
        with self.assertNumQueries(7):  # sessions, app access, PCs, owners, tokens, switch, plan
            many = live_sessions.check_many(datas + [owner, owner, pc, pc])
        self.assertEqual((one, many), ([None] * 3, [None] * 8))
        MemberSession.objects.filter(pk=sessions[1].pk).update(revoked_at=timezone.now(), revoke_reason="signed_out")
        self.assertEqual([r.reason if r else None for r in live_sessions.check_many(datas)],
                         [None, "session_revoked", None, None])

    # finding 18
    def test_a_client_that_never_reads_is_closed_slow(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started(queue_max=3)
            release = asyncio.Event()
            ws = SlowWS(app, release)
            ws.auth(ticket)
            await settle()
            for i in range(6):
                ws.say({"op": "ping", "n": i})  # pings only: no `ev` row ever queued
                await settle()
            self.assertEqual(app.counters["closed_slow"], 1)
            self.assertEqual(app.conns, set())
            release.set()
            await asyncio.wait_for(ws.task, 3)
            self.assertEqual((ws.close_code, ws.frames[-1]), (1013, {"t": "closing", "code": 1013, "reason": "slow"}))

        self.go(go)

    # finding 19
    def test_late_fills_are_capped(self) -> None:
        rows = [self.add(self.o) for _ in range(3)]
        since = timezone.now() - timedelta(minutes=10)
        capped = store.replay(self.o, rows[-1].pk, since, self.c.owner.pk, late_limit=2)
        self.assertEqual((capped.rows, capped.resync), ([], "backlog_too_big"))
        fine = store.replay(self.o, rows[-1].pk, since, self.c.owner.pk, late_limit=3)
        self.assertEqual([r.id for r in fine.rows], [r.pk for r in rows])

    # finding 20
    def test_a_renewed_poll_ticket_never_opens_a_socket(self) -> None:
        ticket = self.owner_ticket()

        async def go() -> None:
            app = await self.started()
            body = (await Poll(app, ticket, after=app.watermark).result()).json()
            ws = await self.connect(app, body["next_ticket"])
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual((ws.close_code, ws.frames[-1]["reason"]), (4401, "bad_ticket"))

        self.go(go)

    def test_a_session_that_has_not_accepted_the_notice_gets_no_live(self) -> None:
        socket_ticket, poll_ticket, later = self.karan_ticket(), self.karan_ticket(), self.karan_ticket()

        async def go() -> None:
            app = await self.started(recheck_s=600)
            open_ws = await self.connect(app, later)
            outside_loop(lambda: MemberSession.objects.filter(member=self.c.member).update(consent_version=""))
            ws = await self.connect(app, socket_ticket)
            await asyncio.wait_for(ws.task, 2)
            self.assertEqual((ws.close_code, ws.frames[-1]["reason"]), (4401, "consent_required"))
            r = await Poll(app, poll_ticket, after=app.watermark).result()
            self.assertEqual((r.status, r.json()["code"]), (401, "consent_required"))
            self.clock.t += 600  # the recheck closes a socket opened before the notice changed
            await app.tick()
            await asyncio.wait_for(open_ws.task, 2)
            self.assertEqual((open_ws.close_code, open_ws.frames[-1]["reason"]), (4401, "consent_required"))

        self.go(go)

    # finding 12
    def test_a_member_who_moved_never_gets_the_old_company_rows(self) -> None:
        Member.objects.filter(pk=self.c.member.pk).update(owner=self.other.owner)
        self.c.member.refresh_from_db()
        _, token = make_session(self.c.member)
        socket_ticket, poll_ticket = self.ticket(f"Member {token}"), self.ticket(f"Member {token}")

        def add_for(owner: Any) -> LiveEvent:
            return outside_loop(lambda: LiveEvent.objects.create(owner=owner, recipient=self.k, type="feed.changed",
                                                                 data={"n": 1}))

        start = self.add(self.o).pk
        old = add_for(self.c.owner)
        new = add_for(self.other.owner)

        async def go() -> None:
            app = await self.started()
            ws = await self.connect(app, socket_ticket, cursor=start)
            self.assertEqual([e["id"] for e in ws.of("ev")], [str(new.pk)])  # replay: never the old company's row
            add_for(self.c.owner)
            newer = add_for(self.other.owner)
            await app.pump()
            await settle()
            self.assertEqual([e["id"] for e in ws.of("ev")], [str(new.pk), str(newer.pk)])
            polled = (await Poll(app, poll_ticket, after=start).result()).json()
            self.assertEqual([e["id"] for e in polled["events"]], [str(new.pk), str(newer.pk)])
            self.assertNotIn(str(old.pk), [e["id"] for e in polled["events"]])
            await ws.gone()

        self.go(go)
