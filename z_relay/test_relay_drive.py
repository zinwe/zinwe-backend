"""
Z4b, relay side (FILE-04; spec v18 §3.7.3, §9 relay items): `GET /relay/drive/<id>?t=<drive ticket>[&inline=1]` and
`GET /relay/status/<id>` with a drive ticket, in process with a fake Drive client (no test reaches Django over HTTP
or Google). Plus the real client's pieces that need no network: Google's error reason, the Drive id check, no config.

Covered: 200 / 206 / 416, the relay's own headers (never Google's), the inline allow-list from the ticket, ticket
scopes kept apart both ways, the broker's refusals passed on, Google 401 → one retry with `force_refresh`, 404 →
`report: "missing"` + 410, abuse 403 → 403, other errors → 502, a bad Drive id from the broker, backpressure, the
receiver going away, the job cap, and the client session closed at shutdown.
"""
from __future__ import annotations

import asyncio
import json
import unittest
import uuid
from typing import Any, AsyncIterator

from . import tickets
from .app import Relay
from .drive import BrokerAnswer, HttpDriveClient, Media, error_reason
from .test_relay import Call, get_ticket, serve_ticket, settle

FILE_ID = str(uuid.uuid4())
DATA = bytes(range(256)) * 4096  # 1 MiB
DRIVE_ID = "1DriveFile000001abc"


def drive_ticket(file_id: str = FILE_ID, size: int = len(DATA), inline_type: str = "") -> str:
    return tickets.make_drive(file_id, size, "Brief Lumen.pdf", "Priya", inline_type)


class FakeMedia(Media):
    def __init__(self, status: int, data: bytes = b"", reason: str = "", chunk: int = 256 * 1024) -> None:
        self.status = status
        self.reason = reason
        self.data = data
        self.chunk = chunk
        self.pulled = 0
        self.closed = False

    async def chunks(self) -> AsyncIterator[bytes]:
        for i in range(0, len(self.data), self.chunk):
            self.pulled += 1
            yield self.data[i:i + self.chunk]
            await asyncio.sleep(0)

    async def close(self) -> None:
        self.closed = True


class FakeDrive:
    """Stands in for `HttpDriveClient`: scripted broker answers and Google media answers, every call recorded."""

    def __init__(self) -> None:
        self.opens: list[dict[str, Any]] = []
        self.medias: list[tuple[str, str, str | None]] = []
        self.answers: list[BrokerAnswer] = []
        self.media_answers: list[FakeMedia] = []
        self.made: list[FakeMedia] = []
        self.report_answer = BrokerAnswer(410, {"detail": "gone"})
        self.owner_id: int | None = 7

    def ok(self, token: str = "ya29.relay-1", drive_id: str = DRIVE_ID) -> BrokerAnswer:
        body = {"access_token": token, "drive_file_id": drive_id, "size": len(DATA), "name": "Brief Lumen.pdf",
                "inline_type": "", "first_name": "Priya"}
        if self.owner_id is not None:
            body["owner_id"] = self.owner_id
        return BrokerAnswer(200, body)

    async def open(self, file_id: str, ticket: str, *, force_refresh: bool = False, length: int = 0,
                   report: str = "") -> BrokerAnswer:
        self.opens.append({"file_id": file_id, "ticket": ticket, "force_refresh": force_refresh, "length": length,
                           "report": report})
        if report:
            return self.report_answer
        return self.answers.pop(0) if self.answers else self.ok()

    async def media(self, access_token: str, drive_file_id: str, range_header: str | None) -> Media:
        self.medias.append((access_token, drive_file_id, range_header))
        media = self.media_answers.pop(0) if self.media_answers else self._range(range_header)
        self.made.append(media)
        return media

    def _range(self, range_header: str | None) -> FakeMedia:
        if not range_header:
            return FakeMedia(200, DATA)
        start, end = range_header[len("bytes="):].split("-")
        return FakeMedia(206, DATA[int(start):int(end) + 1])


class RelayDriveTests(unittest.IsolatedAsyncioTestCase):
    def relay(self, fake: FakeDrive | None = None, **kw: Any) -> tuple[Relay, FakeDrive]:
        fake = fake or FakeDrive()
        kw.setdefault("wait_seconds", 2)
        kw.setdefault("sender_timeout", 2)
        return Relay(drive_client=fake, **kw), fake

    async def get(self, relay: Relay, ticket: str | None = None, file_id: str = FILE_ID, query: str = "",
                  headers: dict[str, str] | None = None) -> Call:
        return await Call(relay, "GET", f"/relay/drive/{file_id}", ticket or drive_ticket(), query=query,
                          headers=headers).result()

    async def test_a_whole_download_with_the_relays_own_headers(self) -> None:
        relay, fake = self.relay()
        r = await self.get(relay)
        self.assertEqual(r.status, 200)
        self.assertEqual(bytes(r.body), DATA)
        self.assertEqual(r.headers["content-type"], "application/octet-stream")
        self.assertEqual(r.headers["content-disposition"], "attachment; filename*=UTF-8''Brief%20Lumen.pdf")
        self.assertEqual(r.headers["content-length"], str(len(DATA)))
        self.assertEqual(r.headers["x-content-type-options"], "nosniff")
        self.assertEqual(r.headers["access-control-allow-origin"], "*")
        self.assertEqual(r.headers["cache-control"], "private, no-store")
        self.assertNotIn("content-range", r.headers)
        self.assertEqual(len(fake.opens), 1)
        self.assertEqual(tickets.read(fake.opens[0].pop("ticket"), tickets.DRIVE)["f"], FILE_ID)  # passed on as given
        self.assertEqual(fake.opens, [{"file_id": FILE_ID, "force_refresh": False, "length": len(DATA), "report": ""}])
        self.assertEqual(fake.medias, [("ya29.relay-1", DRIVE_ID, None)])
        self.assertTrue(fake.made[0].closed)
        self.assertEqual(relay.drive_active, 0)

    async def test_inline_only_for_the_tickets_allowed_type(self) -> None:
        relay, _ = self.relay()
        r = await self.get(relay, drive_ticket(inline_type="image/png"), query="inline=1")
        self.assertEqual((r.headers["content-type"], r.headers["content-disposition"][:6]), ("image/png", "inline"))
        r = await self.get(relay, drive_ticket(), query="inline=1")  # no allowed type: always an attachment
        self.assertEqual((r.headers["content-type"], r.headers["content-disposition"][:10]),
                         ("application/octet-stream", "attachment"))
        r = await self.get(relay, drive_ticket(inline_type="image/png"))
        self.assertEqual(r.headers["content-type"], "application/octet-stream")

    async def test_range_206_and_416(self) -> None:
        relay, fake = self.relay()
        r = await self.get(relay, headers={"Range": "bytes=10-19"})
        self.assertEqual((r.status, bytes(r.body)), (206, DATA[10:20]))
        self.assertEqual(r.headers["content-range"], f"bytes 10-19/{len(DATA)}")
        self.assertEqual(fake.medias[-1][2], "bytes=10-19")
        r = await self.get(relay, headers={"Range": f"bytes={len(DATA) - 5}-"})
        self.assertEqual((r.status, bytes(r.body)), (206, DATA[-5:]))
        self.assertEqual(fake.medias[-1][2], f"bytes={len(DATA) - 5}-{len(DATA) - 1}")
        opens = len(fake.opens)
        r = await self.get(relay, headers={"Range": f"bytes={len(DATA)}-"})
        self.assertEqual((r.status, r.headers["content-range"]), (416, f"bytes */{len(DATA)}"))
        self.assertEqual(len(fake.opens), opens)  # nothing asked of Django or Google
        # A malformed Range is ignored (whole file), never forwarded.
        r = await self.get(relay, headers={"Range": "bytes=abc"})
        self.assertEqual((r.status, fake.medias[-1][2]), (200, None))

    async def test_ticket_scopes_stay_apart(self) -> None:
        relay, fake = self.relay()
        get = get_ticket(FILE_ID, len(DATA))
        r = await self.get(relay, get)
        self.assertEqual(r.status, 403)
        r = await self.get(relay, drive_ticket(file_id=str(uuid.uuid4())))  # another file's ticket
        self.assertEqual(r.status, 403)
        r = await self.get(relay, "garbage")
        self.assertEqual(r.status, 403)
        self.assertEqual(fake.opens, [])
        # A drive ticket opens nothing else.
        r = await Call(relay, "GET", f"/relay/file/{FILE_ID}", drive_ticket()).result()
        self.assertEqual(r.status, 403)
        wait = Call(relay, "GET", "/relay/wait", drive_ticket())
        await wait.result()
        self.assertEqual(wait.status, 403)
        push = Call(relay, "PUT", "/relay/push/" + "0" * 32, drive_ticket())
        await push.result()
        self.assertIn(push.status, (403, 404))
        self.assertNotEqual(push.status, 200)
        self.assertEqual((await Call(relay, "POST", f"/relay/drive/{FILE_ID}", drive_ticket()).result()).status, 405)
        self.assertIsNotNone(serve_ticket())

    async def test_status_with_a_drive_ticket_is_online_without_a_call(self) -> None:
        relay, fake = self.relay()
        r = await Call(relay, "GET", f"/relay/status/{FILE_ID}", drive_ticket()).result()
        self.assertEqual((r.status, r.json()), (200, {"online": True}))
        r = await Call(relay, "GET", f"/relay/status/{uuid.uuid4()}", drive_ticket()).result()
        self.assertEqual(r.status, 403)
        self.assertEqual((fake.opens, fake.medias), ([], []))

    async def test_broker_refusals_are_passed_on(self) -> None:
        relay, fake = self.relay()
        fake.answers = [BrokerAnswer(410, {"detail": "This file isn't shared any more."}),
                        BrokerAnswer(409, {"code": "drive_disconnected", "detail": "Not connected."}),
                        BrokerAnswer(503, {"detail": "x"}), BrokerAnswer(500, {}), BrokerAnswer(403, {})]
        r = await self.get(relay)
        self.assertEqual((r.status, r.json()), (410, {"detail": "This file isn't shared any more."}))
        r = await self.get(relay)
        self.assertEqual((r.status, r.json()["code"]), (409, "drive_disconnected"))
        self.assertEqual((await self.get(relay)).status, 503)
        self.assertEqual((await self.get(relay)).status, 502)
        self.assertEqual((await self.get(relay)).status, 403)
        self.assertEqual(fake.medias, [])

    async def test_a_bad_answer_from_the_broker_never_builds_a_url(self) -> None:
        relay, fake = self.relay()
        fake.answers = [fake.ok(drive_id="../../evil?x=1"), fake.ok(token=""),
                        BrokerAnswer(200, {"drive_file_id": DRIVE_ID})]
        for _ in range(3):
            self.assertEqual((await self.get(relay)).status, 502)
        self.assertEqual(fake.medias, [])

    async def test_google_401_is_retried_once_with_a_fresh_token(self) -> None:
        relay, fake = self.relay()
        fake.media_answers = [FakeMedia(401)]
        fake.answers = [fake.ok("ya29.old"), fake.ok("ya29.new")]
        r = await self.get(relay)
        self.assertEqual((r.status, bytes(r.body)), (200, DATA))
        self.assertEqual([o["force_refresh"] for o in fake.opens], [False, True])
        self.assertEqual([o["length"] for o in fake.opens], [len(DATA), 0])  # bytes counted once
        self.assertEqual([m[0] for m in fake.medias], ["ya29.old", "ya29.new"])
        self.assertTrue(fake.made[0].closed)
        relay, fake = self.relay()
        fake.media_answers = [FakeMedia(401), FakeMedia(401)]
        r = await self.get(relay)
        self.assertEqual(r.status, 502)
        self.assertEqual(len(fake.medias), 2)  # only one retry

    async def test_google_404_marks_it_missing(self) -> None:
        relay, fake = self.relay()
        fake.media_answers = [FakeMedia(404)]
        r = await self.get(relay)
        self.assertEqual((r.status, r.json()), (410, {"detail": "This file isn't in Google Drive any more."}))
        self.assertEqual(fake.opens[-1]["report"], "missing")
        self.assertTrue(fake.made[0].closed)

    async def test_google_404_the_broker_does_not_confirm_is_not_gone(self) -> None:
        # Wave-12 finding 3: only the broker's 410 tells the receiver the file is gone.
        for answer in (BrokerAnswer(200, {"missing": False}), BrokerAnswer(503, {"detail": "x"}),
                       BrokerAnswer(409, {"code": "drive_disconnected"})):
            relay, fake = self.relay()
            fake.report_answer = answer
            fake.media_answers = [FakeMedia(404)]
            r = await self.get(relay)
            self.assertEqual((r.status, r.json()), (502, {"detail": "We couldn't reach Google Drive. Try again in a "
                                                                    "minute."}), answer)
            self.assertEqual(fake.opens[-1]["report"], "missing")
            self.assertTrue(fake.made[0].closed)

    async def test_abuse_and_other_google_errors(self) -> None:
        relay, fake = self.relay()
        fake.media_answers = [FakeMedia(403, reason="cannotDownloadAbusiveFile"), FakeMedia(403, reason="other"),
                              FakeMedia(500), FakeMedia(599), FakeMedia(200, DATA)]
        r = await self.get(relay)
        self.assertEqual((r.status, r.json()), (403, {"detail": "Google Drive blocked this file as harmful."}))
        self.assertEqual((await self.get(relay)).status, 502)
        self.assertEqual((await self.get(relay)).status, 502)
        self.assertEqual((await self.get(relay)).status, 502)
        # Google answering 200 to a Range is not passed on as a 206 of the wrong bytes.
        self.assertEqual((await self.get(relay, headers={"Range": "bytes=0-9"})).status, 502)
        self.assertTrue(all(m.closed for m in fake.made))
        self.assertEqual(relay.drive_active, 0)

    async def test_backpressure_and_the_receiver_going_away(self) -> None:
        relay, fake = self.relay()
        media = FakeMedia(200, DATA, chunk=64 * 1024)
        fake.media_answers = [media]
        call = Call(relay, "GET", f"/relay/drive/{FILE_ID}", drive_ticket())
        call.gate = asyncio.Event()  # the receiver doesn't read yet
        await call.started.wait()
        await settle(50)
        self.assertLessEqual(media.pulled, 1)  # the next chunk is read from Google only after send returns
        call.disconnect()
        call.gate.set()
        await call.result()
        self.assertFalse(call.finished)
        self.assertLess(media.pulled, len(DATA) // (64 * 1024))
        self.assertTrue(media.closed)
        self.assertEqual(relay.drive_active, 0)

    async def test_google_ending_early_never_finishes_the_response(self) -> None:
        relay, fake = self.relay()
        fake.media_answers = [FakeMedia(200, DATA[:1000])]
        r = await self.get(relay)
        self.assertEqual(r.status, 200)
        self.assertFalse(r.finished)  # the client sees a cut download, never a short "complete" file

    async def test_the_job_cap_counts_drive_downloads(self) -> None:
        relay, fake = self.relay(max_jobs=1)
        media = FakeMedia(200, DATA, chunk=64 * 1024)
        fake.media_answers = [media]
        first = Call(relay, "GET", f"/relay/drive/{FILE_ID}", drive_ticket())
        first.gate = asyncio.Event()
        await first.started.wait()
        second = await self.get(relay)
        self.assertEqual(second.status, 503)
        first.gate.set()
        await first.result()
        self.assertEqual(bytes(first.body), DATA)

    async def test_one_ticket_opens_at_most_n_parallel_downloads(self) -> None:
        # Wave-12 finding 9: N+1 parallel downloads on one ticket -> the last one is 429, nothing is asked of Google.
        relay, fake = self.relay()
        self.assertEqual(relay.drive_per_ticket, 4)
        ticket = drive_ticket()
        fake.media_answers = [FakeMedia(200, DATA, chunk=64 * 1024) for _ in range(4)]
        held = []
        for _ in range(4):
            call = Call(relay, "GET", f"/relay/drive/{FILE_ID}", ticket)
            call.gate = asyncio.Event()
            await call.started.wait()
            held.append(call)
        extra = await self.get(relay, ticket)
        self.assertEqual((extra.status, extra.headers.get("retry-after")), (429, "30"))
        self.assertEqual(extra.json(), {"code": "relay_busy",
                                        "detail": "Too many downloads at once. Try again in a minute."})
        self.assertEqual(len(fake.opens), 4)  # no broker call, no Google call for the refused one
        other = await self.get(relay, drive_ticket(inline_type="application/pdf"))  # another receiver's ticket
        self.assertEqual(other.status, 200)
        for call in held:
            call.gate.set()
            await call.result()
            self.assertEqual(bytes(call.body), DATA)
        self.assertEqual((relay.drive_by_ticket, relay.drive_by_company, relay.drive_active), ({}, {}, 0))
        self.assertEqual((await self.get(relay, ticket)).status, 200)  # free again

    async def test_one_company_opens_at_most_n_parallel_downloads(self) -> None:
        relay, fake = self.relay(drive_per_company=1)
        fake.media_answers = [FakeMedia(200, DATA, chunk=64 * 1024)]
        first = Call(relay, "GET", f"/relay/drive/{FILE_ID}", drive_ticket())
        first.gate = asyncio.Event()
        await first.started.wait()
        second = await self.get(relay, drive_ticket(inline_type="application/pdf"))
        self.assertEqual((second.status, second.headers.get("retry-after")), (429, "30"))
        self.assertEqual(len(fake.medias), 1)  # Google was never asked for the refused one
        fake.owner_id = 8  # another company is not held back
        self.assertEqual((await self.get(relay, drive_ticket(inline_type="image/png"))).status, 200)
        first.gate.set()
        await first.result()
        self.assertEqual((relay.drive_by_ticket, relay.drive_by_company, relay.drive_active), ({}, {}, 0))
        fake.owner_id = 7
        self.assertEqual((await self.get(relay, drive_ticket(inline_type="application/pdf"))).status, 200)

    async def test_a_refusal_releases_its_slots(self) -> None:
        relay, fake = self.relay(drive_per_ticket=1, drive_per_company=1)
        fake.media_answers = [FakeMedia(500), FakeMedia(404)]
        self.assertEqual((await self.get(relay)).status, 502)
        self.assertEqual((await self.get(relay)).status, 410)
        fake.answers = [BrokerAnswer(410, {"detail": "This file isn't shared any more."})]
        self.assertEqual((await self.get(relay)).status, 410)
        self.assertEqual((relay.drive_by_ticket, relay.drive_by_company), ({}, {}))
        self.assertEqual((await self.get(relay)).status, 200)

    async def test_an_empty_file(self) -> None:
        relay, fake = self.relay()
        r = await self.get(relay, drive_ticket(size=0))
        self.assertEqual((r.status, bytes(r.body), r.finished), (200, b"", True))
        self.assertEqual(fake.opens, [])

    async def test_shutdown_closes_the_drive_client(self) -> None:
        closed: list[bool] = []

        class Closable(FakeDrive):
            async def aclose(self) -> None:
                closed.append(True)

        relay, _ = self.relay(Closable())
        sent: list[dict[str, Any]] = []
        inbox = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

        async def receive() -> dict[str, Any]:
            return inbox.pop(0)

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)

        await relay({"type": "lifespan"}, receive, send)
        self.assertEqual(closed, [True])
        self.assertEqual([m["type"] for m in sent], ["lifespan.startup.complete", "lifespan.shutdown.complete"])


class RedirectTests(unittest.IsolatedAsyncioTestCase):
    """Wave-12 finding 12 (§9): the media GET follows a redirect only to https Google hosts, and the token goes only
    to www.googleapis.com."""

    def test_redirect_target(self) -> None:
        from .drive import redirect_target, sends_token

        base = "https://www.googleapis.com/drive/v3/files/1DriveFile000001abc?alt=media"
        ok = "https://doc-0s-1c-docs.googleusercontent.com/docs/securesc/abc?e=download"
        self.assertEqual(redirect_target(base, ok), ok)
        self.assertEqual(redirect_target(base, "/drive/v3/files/x?alt=media"),
                         "https://www.googleapis.com/drive/v3/files/x?alt=media")
        for bad in ("http://doc.googleusercontent.com/x", "https://evil.example.com/x",
                    "https://googleusercontent.com.evil.com/x", "https://user:pw@www.googleapis.com/x",
                    "https://www.googleapis.com:8443/x", "ftp://www.googleapis.com/x", "", "//evil.example.com/x",
                    "https://evilgoogleapis.com/x", "https://www.googleapis.com:99999/x"):
            self.assertIsNone(redirect_target(base, bad), bad)
        self.assertTrue(sends_token(base))
        self.assertFalse(sends_token(ok))
        self.assertFalse(sends_token("http://www.googleapis.com/x"))

    async def serve(self, routes: Any) -> tuple[Any, str, list[tuple[str, str | None]]]:
        from aiohttp import web

        seen: list[tuple[str, str | None]] = []
        app = web.Application()

        def handler(name: str, answer: Any) -> Any:
            async def handle(request: Any) -> Any:
                seen.append((name, request.headers.get("Authorization")))
                return answer(request)
            return handle

        for path, name, answer in routes:
            app.router.add_get(path, handler(name, answer))
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        self.addAsyncCleanup(runner.cleanup)
        return runner, f"http://127.0.0.1:{port}", seen

    async def test_a_redirect_off_google_is_never_followed(self) -> None:
        from aiohttp import web

        _, base, seen = await self.serve([
            ("/files/{id}", "media", lambda r: web.Response(status=302, headers={"Location": "/evil"})),
            ("/evil", "evil", lambda r: web.Response(body=b"stolen")),
        ])
        client = HttpDriveClient(api_base="http://127.0.0.1:1", key="k", google_media=base + "/files/{id}")
        self.addAsyncCleanup(client.aclose)
        media = await client.media("ya29.secret", DRIVE_ID, None)
        await media.close()
        self.assertEqual(media.status, 302)  # the relay answers it as 502
        self.assertEqual(seen, [("media", "Bearer ya29.secret")])

    async def test_an_allowed_redirect_drops_the_token_and_stops_after_three_hops(self) -> None:
        from unittest import mock

        from aiohttp import web

        from . import drive as drive_module

        _, base, seen = await self.serve([
            ("/files/{id}", "media", lambda r: web.Response(status=302, headers={"Location": "/content"})),
            ("/content", "content", lambda r: web.Response(body=b"bytes")),
            ("/loop", "loop", lambda r: web.Response(status=302, headers={"Location": "/loop"})),
        ])

        def loopback(current: str, location: str) -> str:
            from urllib.parse import urljoin

            return urljoin(current, location)

        client = HttpDriveClient(api_base="http://127.0.0.1:1", key="k", google_media=base + "/files/{id}")
        self.addAsyncCleanup(client.aclose)
        with mock.patch.object(drive_module, "redirect_target", loopback):
            media = await client.media("ya29.secret", DRIVE_ID, None)
            body = b"".join([chunk async for chunk in media.chunks()])
            await media.close()
            self.assertEqual((media.status, body), (200, b"bytes"))
            self.assertEqual(seen, [("media", "Bearer ya29.secret"), ("content", None)])
            seen.clear()
            looping = HttpDriveClient(api_base="http://127.0.0.1:1", key="k", google_media=base + "/loop?{id}")
            self.addAsyncCleanup(looping.aclose)
            media = await looping.media("ya29.secret", DRIVE_ID, None)
            await media.close()
            self.assertEqual(media.status, 302)
            self.assertEqual(len(seen), 1 + drive_module.MAX_REDIRECTS)


class HttpClientPieceTests(unittest.IsolatedAsyncioTestCase):
    def test_error_reason(self) -> None:
        body = {"error": {"code": 403, "errors": [{"reason": "cannotDownloadAbusiveFile"}]}}
        self.assertEqual(error_reason(json.dumps(body).encode()), "cannotDownloadAbusiveFile")
        body = {"error": {"code": 403, "details": [{"reason": "SOMETHING"}]}}
        self.assertEqual(error_reason(json.dumps(body).encode()), "SOMETHING")
        for raw in (b"", b"<html>", b"[]", b'{"error": "x"}', b"\xff\xfe"):
            self.assertEqual(error_reason(raw), "")

    async def test_no_config_answers_503_without_a_call(self) -> None:
        client = HttpDriveClient(api_base="", key="")
        r = await client.open(FILE_ID, "t")
        self.assertEqual(r.status, 503)
        self.assertIsNone(client._session)
        await client.aclose()

    async def test_only_a_drive_id_builds_a_google_url(self) -> None:
        client = HttpDriveClient(api_base="http://127.0.0.1:1", key="k")
        for bad in ("../x", "", "a" * 9, "abc def ghij", "x" * 129):
            with self.assertRaises(ValueError):
                await client.media("ya29.t", bad, None)
        self.assertIsNone(client._session)
