"""
The Zinwe live process (contract `core.md` §3.4–3.13, §3.15): raw ASGI, one worker on purpose.

    client ── wss /live/ws ──► first frame {"op": "auth", "ticket", "cursor"} ──► ready, replay, synced, then ev / hb
    client ── GET /live/poll?after=&wait= (Authorization: Live <ticket>) ──► {"events", "cursor", "next_ticket"}

Django saves a change and its outbox rows (`LiveEvent`) in one transaction and NOTIFYs on commit (PostgreSQL). This
process wakes on the NOTIFY (or every 0.5 s on SQLite, with a 2 s safety poll on PostgreSQL), reads `id > highest
read` plus the ids of open gaps, and writes each row to the sockets of its subject. Everything else lives in memory:
open gaps (10 min), used ticket nonces (2 min), typing, poll streams; so it is one process (`--workers 1`).

Cursor (core §3.8): the watermark W = the highest id such that every id <= W was read or is a gap older than 5 s. An
`ev` frame's cursor never passes a row of the same subject that hasn't been written to the socket yet, and never goes
backwards; `hb` carries W, so a quiet subject's cursor still moves on.

Database work (session checks, replays, room checks, delivery marks) runs on one `ThreadPoolExecutor(max_workers=2)`
with `close_old_connections()` around each job (F-13 P4). Logs carry counts and codes only, never message text,
tickets or tokens.

Run: `uvicorn z_live.app:app --workers 1 --ws websockets --ws-max-size 16384 --lifespan on` with
DJANGO_SETTINGS_MODULE set.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

from . import tickets  # noqa: E402 -- needs only SECRET_KEY, not the app registry

logger = logging.getLogger("zinwe.live")

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]

# Close codes (core §3.13).
C_NORMAL, C_TOO_BIG, C_RESTART, C_FULL = 1000, 1009, 1012, 1013
C_BAD_FRAME, C_AUTH, C_OFF, C_NO_AUTH, C_REPLACED, C_UPDATE, C_TOO_MANY = 4400, 4401, 4403, 4408, 4409, 4426, 4429

CONTROL_TYPES = frozenset({"session.revoked", "member.closed", "company.closed", "live.off"})


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class Limits:
    """core §3.10–§3.12, §3.15. Tests pass small numbers."""

    heartbeat_s: float = 25.0
    auth_timeout_s: float = 10.0
    max_frame_bytes: int = 4096
    sockets_owner: int = 10
    sockets_member: int = 6
    sockets_per_ip: int = 300
    sockets_total: int = 5000
    frames_per_10s: int = 30
    frames_per_min: int = 120
    typing_every_s: float = 2.0
    typing_expires_s: int = 6
    gap_hold_s: float = 600.0
    gap_settle_s: float = 5.0
    max_gaps: int = 1000
    nonce_keep_s: float = 120.0
    recheck_s: float = 600.0
    poll_wait_max_s: float = 25.0
    poll_gap_s: float = 1.0
    poll_memory_s: float = 120.0
    poll_session_cache_s: float = 60.0
    room_cache_s: float = 60.0
    late_window_s: float = 600.0
    queue_max: int = 2000
    sqlite_poll_s: float = 0.5
    pg_safety_poll_s: float = 2.0


class Clock:
    """Monotonic time for the rules, wall time for `server_time`; tests swap in a fake."""

    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now(dt_timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(dt_timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _dumps(frame: dict[str, Any]) -> str:
    return json.dumps(frame, separators=(",", ":"), default=str)


_CLOSE = object()


@dataclass(eq=False)
class Conn:
    """One open socket after a good `auth` frame."""

    send: Send
    ip: str
    ticket: dict[str, Any]
    opened: float
    subject: str = ""
    sid: str = ""
    owner_id: int = 0
    member_id: int | None = None
    cursor: int = 0
    replaying: bool = True
    pending: list[Any] = field(default_factory=list)
    queue: asyncio.Queue = field(default_factory=asyncio.Queue)
    last_sent: float = 0.0
    frames: deque = field(default_factory=deque)
    typing_on: dict[str, float] = field(default_factory=dict)
    closed: asyncio.Event = field(default_factory=asyncio.Event)
    close_code: int | None = None
    writer: asyncio.Task | None = None

    def put(self, frame: dict[str, Any], now: float) -> bool:
        if self.close_code is not None:
            return False
        self.queue.put_nowait(frame)
        self.last_sent = now
        return True


@dataclass(eq=False)
class Stream:
    """One long-poll stream (X-05): the polls that follow one Django ticket."""

    subject: str
    owner_id: int
    member_id: int | None
    open: bool = False
    last_poll: float = -1e9
    last_answer: float | None = None


class LiveApp:
    def __init__(self, *, limits: Limits | None = None, clock: Clock | None = None,
                 run_db: Callable[..., Awaitable[Any]] | None = None, background: bool = True) -> None:
        self.limits = limits or Limits()
        self.clock = clock or Clock()
        self._run_db = run_db
        self._pool: ThreadPoolExecutor | None = None
        self.background = background
        self.conns: set[Conn] = set()
        self.by_subject: dict[str, list[Conn]] = {}
        self.by_ip: dict[str, int] = {}
        self.used_nonces: dict[str, float] = {}
        self.highest = 0
        self.gaps: dict[int, float] = {}        # id -> monotonic time the gap opened
        self.watermark = 0
        self.started = False
        self.late_fills: dict[str, deque] = {}  # subject -> (monotonic, Row) of rows that filled a gap (long-poll)
        self.waiters: dict[str, set[asyncio.Event]] = {}
        self.streams: dict[str, Stream] = {}
        self.poll_sessions: dict[str, tuple[float, Any]] = {}
        self.rooms: dict[str, tuple[float, Any]] = {}
        self.deliveries: dict[int, set[int]] = {}  # member id -> admin chat line ids written to their sockets
        self.counters = {"late_gap_expired": 0, "late_filled": 0, "closed_slow": 0}
        self.last_read: float | None = None
        self.last_recheck = 0.0
        self.listening = False
        self.wake = asyncio.Event()
        self._pump_lock = asyncio.Lock()
        self._tasks: list[asyncio.Task] = []

    # --- database ---------------------------------------------------------------------------------------------------

    async def db(self, fn: Callable[..., Any], *args: Any) -> Any:
        if self._run_db is not None:
            return await self._run_db(fn, *args)
        if self._pool is None:
            self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="z_live_db")

        def job() -> Any:
            from django.db import close_old_connections

            close_old_connections()
            try:
                return fn(*args)
            finally:
                close_old_connections()

        return await asyncio.get_running_loop().run_in_executor(self._pool, job)

    # --- ASGI ---------------------------------------------------------------------------------------------------------

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await self._lifespan(receive, send)
            return
        path = scope.get("path", "")
        if kind == "websocket":
            if path.rstrip("/") == "/live/ws":
                await self.socket(scope, receive, send)
            else:
                await receive()
                await send({"type": "websocket.close", "code": C_NORMAL})
            return
        if kind != "http":
            return
        method = scope.get("method", "GET")
        route = path.rstrip("/")
        if route == "/live/health" and method in ("GET", "HEAD"):
            await _json(send, 200, self.health())
        elif route == "/live/poll" and method == "GET":
            await self.poll(scope, receive, send)
        elif route in ("/live/health", "/live/poll"):
            await _json(send, 405, {"detail": "Method not allowed."})
        else:
            await _json(send, 404, {"detail": "Not found."})

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                try:
                    await self.start()
                except Exception:  # noqa: BLE001
                    logger.exception("live: start-up failed")
                    await send({"type": "lifespan.startup.failed", "message": "start-up failed"})
                    return
                await send({"type": "lifespan.startup.complete"})
            elif message["type"] == "lifespan.shutdown":
                await self.stop()
                await send({"type": "lifespan.shutdown.complete"})
                return

    def health(self) -> dict[str, Any]:
        lag = 0 if self.last_read is None else int((self.clock.monotonic() - self.last_read) * 1000)
        return {"ok": True, "connections": len(self.conns), "lag_ms": lag, "listening": self.listening,
                "open_gaps": len(self.gaps), **self.counters}

    # --- start / stop -------------------------------------------------------------------------------------------------

    async def start(self) -> None:
        """Set Django up, rebuild the open gaps of the last 10 minutes (X-06), start the loops."""
        import django
        from django.apps import apps

        if not apps.ready:
            django.setup()
        from . import store

        recent, newest = await self.db(store.start_ids)
        self.restore(recent, newest)
        self.started = True
        self.last_recheck = self.clock.monotonic()
        if self.background:
            self._tasks = [asyncio.ensure_future(self._reader()), asyncio.ensure_future(self._ticker())]
            from django.db import connection

            if connection.vendor == "postgresql":
                self._tasks.append(asyncio.ensure_future(self._listener()))

    def restore(self, recent: list[int], newest: int) -> None:
        """X-06: a slow transaction may hold an id taken before this start; reopen every missing id between the
        lowest and the highest row of the last 10 minutes as a gap."""
        now = self.clock.monotonic()
        self.gaps.clear()
        if recent:
            have = set(recent)
            for i in range(recent[0] + 1, recent[-1]):
                if i not in have and len(self.gaps) < self.limits.max_gaps:
                    self.gaps[i] = now
            self.highest = recent[-1]
        else:
            self.highest = newest
        self.watermark = self.compute_watermark()

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        self._tasks = []
        for conn in list(self.conns):
            self.close(conn, C_RESTART, "restart", frame=False)
        await asyncio.sleep(0)
        if self._pool is not None:
            self._pool.shutdown(wait=False)
            self._pool = None

    async def _reader(self) -> None:
        while True:
            interval = self.limits.pg_safety_poll_s if self.listening else self.limits.sqlite_poll_s
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()
            try:
                more = await self.pump()
                if more:
                    self.wake.set()
            except Exception:  # noqa: BLE001 -- keep reading; the next wake retries
                logger.exception("live: read failed")
                await asyncio.sleep(1)

    async def _ticker(self) -> None:
        while True:
            await asyncio.sleep(1)
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                logger.exception("live: tick failed")

    async def _listener(self) -> None:
        """LISTEN zinwe_live on one async psycopg connection (PostgreSQL). Falls back to polling while it is down."""
        import psycopg
        from django.db import connection

        params = connection.get_connection_params()
        params.pop("cursor_factory", None)
        params.pop("context", None)
        while True:
            try:
                aconn = await psycopg.AsyncConnection.connect(autocommit=True, **params)
                async with aconn:
                    await aconn.execute("LISTEN zinwe_live")
                    self.listening = True
                    async for note in aconn.notifies():
                        payload = note.payload or ""
                        if payload.startswith("c:"):
                            self.control_payload(payload[2:])
                        self.wake.set()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.warning("live: LISTEN connection lost; polling until it is back")
            self.listening = False
            await asyncio.sleep(5)

    def control_payload(self, raw: str) -> None:
        """`c:{"o": 12, "reason": "deleted"}` (core §3.14): close every socket of that company."""
        try:
            data = json.loads(raw)
            owner_id = int(data["o"])
        except (ValueError, KeyError, TypeError):
            return
        for conn in [c for c in self.conns if c.owner_id == owner_id]:
            self.close(conn, C_AUTH, str(data.get("reason") or "company_closed"))

    # --- reading the outbox -------------------------------------------------------------------------------------------

    def compute_watermark(self) -> int:
        now = self.clock.monotonic()
        young = [g for g, opened in self.gaps.items() if now - opened < self.limits.gap_settle_s]
        return (min(young) - 1) if young else self.highest

    async def pump(self) -> bool:
        """One wake-up: read, update the gaps and the watermark, route. Returns True when more rows are waiting."""
        from . import store

        async with self._pump_lock:
            rows = await self.db(store.read, self.highest, list(self.gaps))
            now = self.clock.monotonic()
            self.last_read = now
            late: set[int] = set()
            for row in rows:
                if row.id > self.highest:
                    for missing in range(self.highest + 1, row.id):
                        if len(self.gaps) >= self.limits.max_gaps:
                            break
                        self.gaps[missing] = now
                    self.highest = row.id
                elif row.id in self.gaps:
                    del self.gaps[row.id]
                    late.add(row.id)
            for gap, opened in list(self.gaps.items()):
                if now - opened >= self.limits.gap_hold_s:
                    del self.gaps[gap]
                    self.counters["late_gap_expired"] += 1
            self.watermark = self.compute_watermark()
            self.route(rows, late)
            return len(rows) >= store.READ_LIMIT

    def route(self, rows: list[Any], late: set[int] = frozenset()) -> None:  # type: ignore[assignment]
        now = self.clock.monotonic()
        by_subject: dict[str, list[Any]] = {}
        for row in rows:
            if row.type in CONTROL_TYPES:
                self.control(row)
                continue
            self._drop_rooms(row)
            by_subject.setdefault(row.recipient, []).append(row)
            if row.id in late:
                self.counters["late_filled"] += 1
                self.late_fills.setdefault(row.recipient, deque()).append((now, row))
        for subject, subject_rows in by_subject.items():
            for conn in list(self.by_subject.get(subject, ())):
                if conn.replaying:
                    conn.pending.extend(subject_rows)
                else:
                    self.write_rows(conn, subject_rows)
            for waiter in self.waiters.get(subject, ()):
                waiter.set()

    def write_rows(self, conn: Conn, rows: list[Any]) -> None:
        """`ev` frames in id order; each cursor stops below the next row of this subject not written yet, and is
        never above W or below what the socket already got (core §3.8, X-10)."""
        now = self.clock.monotonic()
        rows = sorted(rows, key=lambda r: r.id)
        for i, row in enumerate(rows):
            limit = rows[i + 1].id - 1 if i + 1 < len(rows) else self.watermark
            conn.cursor = max(conn.cursor, min(self.watermark, limit))
            if not conn.put(row.frame(conn.cursor), now):
                return
            self._note_delivery(conn, row)
            if conn.queue.qsize() > self.limits.queue_max:
                self.counters["closed_slow"] += 1
                self.close(conn, C_FULL, "slow", frame=False)
                return

    def _note_delivery(self, conn: Conn, row: Any) -> None:
        """An admin chat line written to a member's socket is "delivered" (core §3.7), batched each second. Only the
        owner's lines change (`store.mark_delivered` filters), so a cut (`fetch`) row's id is enough."""
        if row.type != "admin_chat.message.new" or conn.member_id is None or not isinstance(row.data, dict):
            return
        message = row.data.get("message")
        message_id = message.get("id") if isinstance(message, dict) else row.data.get("message_id")
        if isinstance(message_id, int):
            self.deliveries.setdefault(conn.member_id, set()).add(message_id)

    def _drop_rooms(self, row: Any) -> None:
        """Room answers are cached 60 s and dropped on a conversation / task event for the room (core §3.9)."""
        data = row.data if isinstance(row.data, dict) else {}
        if row.type.startswith("chat.conversation.") and "conversation_id" in data:
            self.rooms.pop(f"g{data['conversation_id']}", None)
        elif row.type.startswith("chat.conversation.") and isinstance(data.get("conversation"), dict):
            self.rooms.pop(f"g{data['conversation'].get('id')}", None)
        elif row.type.startswith("task.") and "task_id" in data:
            self.rooms.pop(f"t{data['task_id']}", None)

    def control(self, row: Any) -> None:
        """Control rows close sockets (core §3.7); they are never forwarded or replayed."""
        data = row.data if isinstance(row.data, dict) else {}
        reason = str(data.get("reason") or "")
        subject = row.recipient
        if row.type == "session.revoked":
            sids = set(data.get("sids") or [])
            targets = [c for c in self.by_subject.get(subject, ()) if c.sid in sids]
            code = C_AUTH
        elif row.type == "member.closed":
            member_id = int(subject[1:]) if subject.startswith("m") and subject[1:].isdigit() else None
            targets = [c for c in self.conns if member_id is not None and c.member_id == member_id]
            code = C_AUTH
        elif row.type == "company.closed":
            owner_id = int(subject[1:]) if subject.startswith("o") and subject[1:].isdigit() else None
            targets = [c for c in self.conns if owner_id is not None and c.owner_id == owner_id]
            code = C_AUTH
        else:  # live.off
            owner_id = int(subject[1:]) if subject.startswith("o") and subject[1:].isdigit() else None
            targets = [c for c in self.conns if owner_id is not None and c.owner_id == owner_id]
            code, reason = C_OFF, reason or "live_off"
        for conn in targets:
            self.close(conn, code, reason or "signed_out")
        if row.type in ("session.revoked", "member.closed", "company.closed", "live.off"):
            self.poll_sessions.clear()  # a poll stream of a closed session is checked again at its next poll

    # --- the timer ----------------------------------------------------------------------------------------------------

    async def tick(self) -> None:
        """Every second: heartbeats, ticket nonce / poll memory clean-up, delivery marks, the 10-minute recheck."""
        now = self.clock.monotonic()
        self.watermark = self.compute_watermark()  # only moves forward: young gaps settle, new ones open above it
        server_time = _iso(self.clock.now())
        for conn in list(self.conns):
            if not conn.replaying and now - conn.last_sent >= self.limits.heartbeat_s:
                conn.cursor = max(conn.cursor, self.watermark)
                conn.put({"t": "hb", "cursor": str(conn.cursor), "server_time": server_time}, now)
        for n, until in list(self.used_nonces.items()):
            if until <= now:
                del self.used_nonces[n]
        for subject, fills in list(self.late_fills.items()):
            while fills and now - fills[0][0] > self.limits.poll_memory_s:
                fills.popleft()
            if not fills:
                del self.late_fills[subject]
        for stream_id, stream in list(self.streams.items()):
            if not stream.open and now - stream.last_poll > self.limits.poll_memory_s:
                del self.streams[stream_id]
        await self.flush_deliveries()
        if now - self.last_recheck >= self.limits.recheck_s:
            self.last_recheck = now
            await self.recheck()

    async def flush_deliveries(self) -> None:
        from . import store

        batch, self.deliveries = self.deliveries, {}
        for member_id, ids in batch.items():
            try:
                await self.db(store.mark_delivered, member_id, sorted(ids))
            except Exception:  # noqa: BLE001 -- the PC's next poll marks them anyway
                logger.exception("live: delivery marks failed")

    async def recheck(self) -> None:
        """Every open socket's session, switch and plan (core §3.15): the safety net for a missed control row."""
        from . import store

        conns = [c for c in self.conns if c.close_code is None]
        if not conns:
            return
        refusals = await self.db(store.check_many, [c.ticket for c in conns])
        for conn, refusal in zip(conns, refusals):
            if refusal is not None:
                self.close(conn, refusal.code, refusal.reason)
        self.poll_sessions.clear()

    # --- sockets ------------------------------------------------------------------------------------------------------

    def close(self, conn: Conn, code: int, reason: str, frame: bool = True) -> None:
        """`closing` (when the client should know why), then the close; the writer sends both in order."""
        if conn.close_code is not None:
            return
        if frame:
            conn.queue.put_nowait({"t": "closing", "code": code, "reason": reason})
        conn.close_code = code
        conn.queue.put_nowait(_CLOSE)
        self._forget(conn)
        conn.closed.set()

    def _forget(self, conn: Conn) -> None:
        if conn in self.conns:
            self.conns.discard(conn)
            peers = self.by_subject.get(conn.subject)
            if peers is not None and conn in peers:
                peers.remove(conn)
                if not peers:
                    del self.by_subject[conn.subject]

    async def _writer(self, conn: Conn) -> None:
        try:
            while True:
                frame = await conn.queue.get()
                if frame is _CLOSE:
                    await conn.send({"type": "websocket.close", "code": conn.close_code or C_NORMAL})
                    return
                await conn.send({"type": "websocket.send", "text": _dumps(frame)})
        except Exception:  # noqa: BLE001 -- the client went away; the reader sees the disconnect
            conn.closed.set()

    def origin_ok(self, headers: dict[str, str]) -> bool:
        """core §3.4 / F-05e: no Origin (Windows, Flutter) is fine; a browser must come from a portal origin, a local
        dev origin (DEBUG only), or a listed Chrome extension."""
        from django.conf import settings

        origin = headers.get("origin")
        if not origin:
            return True
        origin = origin.rstrip("/")
        allowed = {o.rstrip("/") for o in getattr(settings, "CORS_ALLOWED_ORIGINS", [])}
        app_url = getattr(settings, "ZINWE_APP_URL", "")
        if app_url:
            from urllib.parse import urlsplit

            parts = urlsplit(app_url)
            allowed.add(f"{parts.scheme}://{parts.netloc}")
        allowed |= {f"chrome-extension://{i}" for i in getattr(settings, "ZINWE_LIVE_EXTENSION_IDS", []) if i}
        if origin in allowed:
            return True
        if getattr(settings, "DEBUG", False):
            from urllib.parse import urlsplit

            host = urlsplit(origin).hostname or ""
            return host in ("localhost", "127.0.0.1")
        return False

    def client_ip(self, scope: Scope, headers: dict[str, str]) -> str:
        """The hop nginx appended (last X-Forwarded-For entry) behind the trusted proxy, never the first one a client
        can write (core §3.12, X-14); the socket peer otherwise."""
        from django.conf import settings

        forwarded = headers.get("x-forwarded-for", "")
        if forwarded and getattr(settings, "ZINWE_TRUST_X_FORWARDED_FOR", False):
            return forwarded.split(",")[-1].strip()
        client = scope.get("client") or ("", 0)
        return str(client[0] or "")

    async def socket(self, scope: Scope, receive: Receive, send: Send) -> None:
        message = await receive()
        if message.get("type") != "websocket.connect":
            return
        headers = _headers(scope)
        if not self.origin_ok(headers):
            await send({"type": "websocket.close", "code": C_OFF})  # before accept: the browser sees an HTTP 403
            return
        await send({"type": "websocket.accept"})
        ip = self.client_ip(scope, headers)
        if len(self.conns) >= self.limits.sockets_total:
            await send({"type": "websocket.close", "code": C_FULL})
            return
        if self.by_ip.get(ip, 0) >= self.limits.sockets_per_ip:
            await send({"type": "websocket.close", "code": C_TOO_MANY})
            return
        self.by_ip[ip] = self.by_ip.get(ip, 0) + 1
        conn: Conn | None = None
        try:
            conn = await self._handshake(ip, receive, send)
            if conn is None:
                return
            await self._read_frames(conn, receive)
        finally:
            self.by_ip[ip] -= 1
            if self.by_ip[ip] <= 0:
                del self.by_ip[ip]
            if conn is not None:
                if conn.close_code is None:
                    conn.close_code = C_NORMAL
                    self._forget(conn)
                    conn.queue.put_nowait(_CLOSE)
                if conn.writer is not None:
                    try:
                        await asyncio.wait_for(asyncio.shield(conn.writer), 1)
                    except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                        conn.writer.cancel()

    async def _refuse(self, send: Send, code: int, reason: str = "") -> None:
        if reason:
            await send({"type": "websocket.send", "text": _dumps({"t": "closing", "code": code, "reason": reason})})
        await send({"type": "websocket.close", "code": code})

    async def _handshake(self, ip: str, receive: Receive, send: Send) -> Conn | None:
        from . import store

        try:
            message = await asyncio.wait_for(receive(), timeout=self.limits.auth_timeout_s)
        except asyncio.TimeoutError:
            await self._refuse(send, C_NO_AUTH)
            return None
        if message.get("type") != "websocket.receive":
            return None
        text = message.get("text")
        raw = text.encode() if text is not None else (message.get("bytes") or b"")
        if len(raw) > self.limits.max_frame_bytes:
            await self._refuse(send, C_TOO_BIG)
            return None
        if text is None:
            await self._refuse(send, C_BAD_FRAME)
            return None
        try:
            frame = json.loads(text)
        except ValueError:
            frame = None
        if not isinstance(frame, dict) or frame.get("op") != "auth":
            await self._refuse(send, C_BAD_FRAME)
            return None
        cursor_raw = frame.get("cursor")
        if cursor_raw is not None and not (isinstance(cursor_raw, (str, int)) and str(cursor_raw).isdigit()):
            await self._refuse(send, C_BAD_FRAME)
            return None
        data = tickets.read(frame.get("ticket"), tickets.SOCKET_MAX_AGE)
        if data is None:
            await self._refuse(send, C_AUTH, "bad_ticket")
            return None
        now = self.clock.monotonic()
        if data["n"] in self.used_nonces:
            await self._refuse(send, C_AUTH, "ticket_used")
            return None
        self.used_nonces[data["n"]] = now + self.limits.nonce_keep_s
        refusal = await self.db(store.check, data)
        if refusal is not None:
            await self._refuse(send, refusal.code, refusal.reason)
            return None
        conn = Conn(send=send, ip=ip, ticket=data, opened=now, subject=data["s"], sid=data["sid"],
                    owner_id=data["o"], member_id=data.get("m"))
        self._admit(conn)
        conn.writer = asyncio.ensure_future(self._writer(conn))
        cursor = int(cursor_raw) if cursor_raw is not None else None
        conn.cursor = cursor if cursor is not None else 0
        conn.put({"t": "ready", "subject": conn.subject, "cursor": str(cursor if cursor is not None else
                                                                        self.watermark),
                  "heartbeat_s": int(self.limits.heartbeat_s), "server_time": _iso(self.clock.now())}, now)
        await self.replay(conn, cursor)
        return conn

    def _admit(self, conn: Conn) -> None:
        """Register, closing the subject's oldest socket with 4409 when it is over its limit (core §3.12)."""
        cap = self.limits.sockets_owner if conn.subject.startswith("o") else self.limits.sockets_member
        peers = self.by_subject.setdefault(conn.subject, [])
        while len(peers) >= cap:
            self.close(peers[0], C_REPLACED, "replaced")
            peers = self.by_subject.setdefault(conn.subject, [])
        peers.append(conn)
        self.conns.add(conn)

    async def replay(self, conn: Conn, cursor: int | None) -> None:
        """Replay from the client's cursor, then `synced` (or `resync`), then the rows routed meanwhile."""
        from . import store

        now = self.clock.monotonic()
        if cursor is None:
            conn.replaying = False
            conn.cursor = self.watermark
            conn.put({"t": "synced", "cursor": str(conn.cursor), "replayed": 0}, now)
            pending, conn.pending = conn.pending, []
            self.write_rows(conn, pending)
            return
        since = self.clock.now() - timedelta(seconds=self.limits.late_window_s)
        result = await self.db(store.replay, conn.subject, cursor, since)
        if conn.close_code is not None:
            return
        conn.replaying = False
        pending, conn.pending = conn.pending, []
        if result.resync:
            conn.cursor = max(self.watermark, 0)
            conn.put({"t": "resync", "reason": result.resync, "cursor": str(conn.cursor)}, self.clock.monotonic())
            self.write_rows(conn, pending)
            return
        rows = sorted({r.id: r for r in [*result.rows, *pending]}.values(), key=lambda r: r.id)
        self.write_rows(conn, rows)
        conn.cursor = max(conn.cursor, self.watermark)
        conn.put({"t": "synced", "cursor": str(conn.cursor), "replayed": len(result.rows)}, self.clock.monotonic())

    async def _read_frames(self, conn: Conn, receive: Receive) -> None:
        closed = asyncio.ensure_future(conn.closed.wait())
        try:
            while True:
                incoming = asyncio.ensure_future(receive())
                done, _ = await asyncio.wait({incoming, closed}, return_when=asyncio.FIRST_COMPLETED)
                if incoming not in done:
                    incoming.cancel()
                    return
                message = incoming.result()
                if message.get("type") != "websocket.receive":
                    return
                await self.frame(conn, message)
                if conn.close_code is not None:
                    return
        finally:
            closed.cancel()

    async def frame(self, conn: Conn, message: dict[str, Any]) -> None:
        now = self.clock.monotonic()
        text = message.get("text")
        size = len(text.encode()) if text is not None else len(message.get("bytes") or b"")
        if size > self.limits.max_frame_bytes:
            self.close(conn, C_TOO_BIG, "frame_too_big", frame=False)
            return
        conn.frames.append(now)
        while conn.frames and now - conn.frames[0] > 60:
            conn.frames.popleft()
        if len(conn.frames) > self.limits.frames_per_min:
            self.close(conn, C_TOO_MANY, "too_many_frames")
            return
        if sum(1 for t in conn.frames if now - t <= 10) > self.limits.frames_per_10s:
            conn.put({"t": "error", "code": "rate_limited", "detail": "Too many frames; slow down."}, now)
            return
        try:
            body = json.loads(text) if text is not None else None
        except ValueError:
            body = None
        if not isinstance(body, dict):
            conn.put({"t": "error", "code": "bad_frame", "detail": "Frames are JSON objects."}, now)
            return
        op = body.get("op")
        if op == "ping":
            n = body.get("n")
            conn.put({"t": "pong", "n": n if isinstance(n, (int, str)) else None}, now)
        elif op == "typing":
            await self.typing(conn, body)
        else:
            conn.put({"t": "error", "code": "bad_frame", "detail": "Unknown op."}, now)

    # --- typing (core §3.9): memory only ----------------------------------------------------------------------------

    async def room_members(self, room: str) -> Any:
        from . import store

        now = self.clock.monotonic()
        hit = self.rooms.get(room)
        if hit is not None and hit[0] > now:
            return hit[1]
        found = await self.db(store.room_members, room)
        self.rooms[room] = (now + self.limits.room_cache_s, found)
        return found

    async def typing(self, conn: Conn, body: dict[str, Any]) -> None:
        from .rooms import parse

        now = self.clock.monotonic()
        room, state = body.get("room"), body.get("state")
        if parse(room) is None or state not in ("on", "off"):
            conn.put({"t": "error", "code": "bad_frame", "detail": "typing needs a room and state on/off."}, now)
            return
        if state == "on":
            last = conn.typing_on.get(room)
            if last is not None and now - last < self.limits.typing_every_s:
                return  # extra frames dropped silently
        members = await self.room_members(room)
        if not members or conn.subject not in members:
            conn.put({"t": "error", "code": "bad_room", "detail": "You can't type in that room."}, now)
            return
        if state == "on":
            conn.typing_on[room] = now
        out = {"t": "typing", "room": room, "by": members[conn.subject], "state": state,
               "expires_in": self.limits.typing_expires_s}
        for subject in members:
            if subject == conn.subject:
                continue  # never to the sender's own connections
            for peer in list(self.by_subject.get(subject, ())):
                if not peer.replaying:
                    peer.put(out, now)

    # --- long-poll (core §3.11) ------------------------------------------------------------------------------------

    async def poll(self, scope: Scope, receive: Receive, send: Send) -> None:
        from . import store

        headers = _headers(scope)
        auth = headers.get("authorization", "")
        keyword, _, raw = auth.partition(" ")
        data = tickets.read(raw.strip(), tickets.POLL_MAX_AGE) if keyword.lower() == "live" else None
        if data is None:
            await _json(send, 401, {"code": "bad_ticket", "detail": "Get a new live ticket."})
            return
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
        after_raw = (query.get("after") or [""])[0]
        if not after_raw.isdigit():
            await _json(send, 400, {"after": ["A cursor (digits) is required."]})
            return
        after = int(after_raw)
        try:
            wait = float((query.get("wait") or ["25"])[0])
        except ValueError:
            wait = 25.0
        wait = max(0.0, min(wait, self.limits.poll_wait_max_s))
        now = self.clock.monotonic()
        stream_id = tickets.stream_of(data)
        stream = self.streams.get(stream_id)
        if stream is None:
            if self._subject_count(data["s"]) >= self._cap(data["s"]):
                peers = self.by_subject.get(data["s"], [])
                if not peers:
                    await _json(send, 429, {"code": "rate_limited", "detail": "Too many live connections.",
                                            "retry_after": 30})
                    return
                self.close(peers[0], C_REPLACED, "replaced")
            stream = self.streams[stream_id] = Stream(data["s"], data["o"], data.get("m"))
        if stream.open or now - stream.last_poll < self.limits.poll_gap_s:
            await _json(send, 429, {"code": "rate_limited", "detail": "One poll at a time, at most one a second.",
                                    "retry_after": 1})
            return
        stream.open, stream.last_poll = True, now
        try:
            refusal = await self._poll_session(data)
            if refusal is not None:
                status = 401 if refusal.code == C_AUTH else 403
                await _json(send, status, {"code": refusal.reason, "detail": "Live updates are not available."})
                return
            answer = await self._poll_answer(stream, data, after, wait, receive)
            if answer is None:
                return  # the client went away while held
            await _json(send, 200, answer)
            stream.last_answer = self.clock.monotonic()
        finally:
            stream.open = False  # `last_poll` stays the start time: polls of a stream start >= 1 s apart

    def _cap(self, subject: str) -> int:
        return self.limits.sockets_owner if subject.startswith("o") else self.limits.sockets_member

    def _subject_count(self, subject: str) -> int:
        return len(self.by_subject.get(subject, ())) + sum(1 for s in self.streams.values() if s.subject == subject)

    async def _poll_session(self, data: dict[str, Any]) -> Any:
        """The session check on every poll, cached 60 s per session (core §3.11)."""
        from . import store

        now = self.clock.monotonic()
        key = f"{data['a']}:{data['sid']}:{data['s']}"
        hit = self.poll_sessions.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]
        refusal = await self.db(store.check, data)
        self.poll_sessions[key] = (now + self.limits.poll_session_cache_s, refusal)
        return refusal

    async def _poll_answer(self, stream: Stream, data: dict[str, Any], after: int, wait: float,
                           receive: Receive) -> dict[str, Any] | None:
        from . import store

        subject = data["s"]
        late_since = None if stream.last_answer is not None else \
            self.clock.now() - timedelta(seconds=self.limits.late_window_s)
        deadline = self.clock.monotonic() + wait
        gone = asyncio.ensure_future(_http_disconnected(receive))
        try:
            while True:
                watermark = self.watermark
                waiter = asyncio.Event()
                self.waiters.setdefault(subject, set()).add(waiter)
                try:
                    result = await self.db(store.replay, subject, after, late_since)
                    if result.resync:
                        return self._poll_json(data, {"resync": True, "reason": result.resync,
                                                      "cursor": str(max(watermark, 0))})
                    rows = {r.id: r for r in result.rows}
                    if stream.last_answer is not None:
                        for at, row in self.late_fills.get(subject, ()):
                            if at >= stream.last_answer:
                                rows.setdefault(row.id, row)
                    if rows or wait <= 0:
                        ordered = sorted(rows.values(), key=lambda r: r.id)
                        return self._poll_json(data, {"events": [r.poll_json() for r in ordered],
                                                      "cursor": str(max(watermark, after))})
                    remaining = deadline - self.clock.monotonic()
                    if remaining <= 0:
                        return self._poll_json(data, {"events": [], "cursor": str(max(watermark, after))})
                    woke = asyncio.ensure_future(waiter.wait())
                    done, _ = await asyncio.wait({woke, gone}, timeout=remaining,
                                                 return_when=asyncio.FIRST_COMPLETED)
                    woke.cancel()
                    if gone in done:
                        return None
                    if woke not in done:
                        return self._poll_json(data, {"events": [], "cursor": str(max(self.watermark, after))})
                finally:
                    waiters = self.waiters.get(subject)
                    if waiters is not None:
                        waiters.discard(waiter)
                        if not waiters:
                            del self.waiters[subject]
        finally:
            gone.cancel()

    def _poll_json(self, data: dict[str, Any], body: dict[str, Any]) -> dict[str, Any]:
        body["server_time"] = _iso(self.clock.now())
        body["next_ticket"] = tickets.renew(data)
        return body


def _headers(scope: Scope) -> dict[str, str]:
    return {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}


async def _http_disconnected(receive: Receive) -> None:
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            return


async def _json(send: Send, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode()
    await send({"type": "http.response.start", "status": status, "headers": [
        (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
        (b"cache-control", b"no-store"),
    ]})
    await send({"type": "http.response.body", "body": body, "more_body": False})


app = LiveApp()
