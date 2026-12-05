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
from z_devices.models import Message
from z_devices.services import send_message

from . import events, tickets
from ._testing import LiveCase
from .app import Clock, LiveApp, Limits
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


async def http(app: LiveApp, method: str, path: str) -> tuple[int, Any]:
    out: dict[str, Any] = {}

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            out["status"] = message["status"]
        else:
            out["body"] = json.loads(message["body"])

    await app({"type": "http", "method": method, "path": path, "headers": []}, receive, send)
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

    async def started(self, **limits: Any) -> LiveApp:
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
        polls = [self.owner_ticket(), self.owner_ticket()]

        async def go() -> None:
            app = await self.started(sockets_owner=1)
            first = await Poll(app, polls[0], after=app.watermark).result()
            self.assertEqual(first.status, 200)
            second = await Poll(app, polls[1], after=app.watermark).result()
            self.assertEqual(second.status, 429)

        self.go(go)
