"""
CHAT-03 (v1.7 D9): link preview (contract `core.md` C43, DECISIONS L33 / L65): the SSRF guard, the card, the icon,
the status words, the cache and the T·D·M view. The network is never touched: `_resolve` and `_open` are replaced by
a fake web (`Web`), and the real `_open` refuses to run in the test run (checked below).
"""
from __future__ import annotations

import base64
import ipaddress
import socket
import ssl
from typing import Any
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient
from rest_framework.throttling import SimpleRateThrottle

from z_apps._testing import make_company, make_session

from . import preview
from .preview import Answer, _Reply

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 60
ICO = b"\x00\x00\x01\x00" + b"\x01" * 40
GIF = b"GIF89a" + b"\x00" * 20
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"\x00" * 20
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 20
URL = "/api/chat/preview/"


def page(title: str = "Quarterly plan", head: str = "", ctype: str = "text/html; charset=utf-8") -> _Reply:
    body = f"<html><head><title>{title}</title>{head}</head><body><p>x</p></body></html>".encode()
    return _Reply(200, {"content-type": ctype}, body)


class Web:
    """A fake internet: names -> addresses, (host, path) -> reply. Records every connection it was asked for."""

    def __init__(self) -> None:
        self.dns: dict[str, list[str]] = {}
        self.pages: dict[tuple[str, str], Any] = {}
        self.opened: list[tuple[str, str, str, int]] = []

    def site(self, host: str, ip: str = "93.184.216.34", **pages: Any) -> None:
        self.dns[host] = [ip]
        for path, reply in pages.items():
            self.pages[(host, path)] = reply

    def resolve(self, host: str, port: int) -> list[str]:
        if host not in self.dns:
            raise socket.gaierror(socket.EAI_NONAME, "not found")
        return self.dns[host]

    def open(self, target: Any, ip: str, deadline: float, cap: int) -> _Reply:
        self.opened.append((target.host, target.path, ip, cap))
        reply = self.pages.get((target.host, target.path))
        if reply is None:
            return _Reply(404, {"content-type": "text/html"}, b"")
        if isinstance(reply, Exception):
            raise reply
        return reply


class _Case(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.web = Web()
        patches = [mock.patch.object(preview, "_resolve", side_effect=self.web.resolve),
                   mock.patch.object(preview, "_open", side_effect=self.web.open)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def card(self, url: str) -> Answer:
        return preview.preview(url)


class ParseTests(TestCase):
    """No network at all: the url checks."""

    def test_unusable_urls_are_400(self) -> None:
        for url in ("", "   ", "ftp://example.com/a", "javascript:alert(1)", "file:///etc/passwd", "example.com",
                    "http://user:pw@example.com/", "http://@example.com/", "https://exa mple.com/",
                    "http://example.com/a\nb", "https://" + "a" * 2050 + ".com/", "http:///x", "http://[::1/"):
            with self.assertRaises(preview._Stop, msg=url) as ctx:
                preview.parse(url)
            self.assertEqual(ctx.exception.answer.status, 400, url)

    def test_private_literals_odd_ports_and_local_names_are_422(self) -> None:
        for url in ("http://127.0.0.1/", "http://10.0.0.5/", "http://192.168.1.1/", "http://172.16.0.9/",
                    "http://169.254.169.254/latest/meta-data/", "http://100.64.0.1/", "http://0.0.0.0/",
                    "http://[::1]/", "http://[fe80::1]/", "http://[fd00:ec2::254]/", "http://[::ffff:127.0.0.1]/",
                    "http://localhost/", "http://printer.local/", "http://db.internal/", "https://example.com:22/",
                    "http://example.com:6379/", "https://example.com:80/"):
            with self.assertRaises(preview._Stop, msg=url) as ctx:
                preview.parse(url)
            self.assertEqual(ctx.exception.answer.status, 422, url)

    def test_good_urls(self) -> None:
        t = preview.parse("HTTPS://Example.COM/a/b?q=1#frag")
        self.assertEqual((t.scheme, t.host, t.port, t.path, t.url),
                         ("https", "example.com", 443, "/a/b?q=1", "https://example.com/a/b?q=1"))
        self.assertEqual(preview.parse("http://example.com:8080").path, "/")
        self.assertEqual(preview.parse("https://münchen.de/").host, "xn--mnchen-3ya.de")  # site is ASCII
        t = preview.parse("https://example.com/über uns?q=नमस्ते&x=%20#f".replace(" ", "%20"))
        self.assertEqual(t.path, "/%C3%BCber%20uns?q=%E0%A4%A8%E0%A4%AE%E0%A4%B8%E0%A5%8D%E0%A4%A4%E0%A5%87&x=%20")
        self.assertTrue(t.path.isascii())

    def test_public_addresses_only(self) -> None:
        public = ("8.8.8.8", "93.184.216.34", "2001:4860:4860::8888", "::ffff:8.8.8.8")
        private = ("10.0.0.1", "172.16.0.1", "192.168.0.1", "127.0.0.1", "169.254.169.254", "100.64.0.1",
                   "0.0.0.0", "224.0.0.1", "240.0.0.1", "255.255.255.255", "198.18.0.1", "::1", "::", "fe80::1",
                   "fc00::1", "fd00:ec2::254", "ff02::1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",
                   "2002:a00:1::", "2001:0:4136:e378:8000:63bf:f5ff:fffe")
        for a in public:
            self.assertTrue(preview.is_public(ipaddress.ip_address(a)), a)
        for a in private:
            self.assertFalse(preview.is_public(ipaddress.ip_address(a)), a)

    def test_hosts_written_as_numbers_are_judged_as_the_address_they_mean(self) -> None:
        """Finding be-int17 #12: decimal / octal / hex / short forms never reach the resolver; no glibc reliance."""
        for url in ("http://2130706433/", "http://0177.0.0.1/", "http://0x7f.1/", "http://0x7f000001/",
                    "http://127.1/", "http://017700000001/", "http://0xa9.0xfe.0xa9.0xfe/", "http://167772161/",
                    "http://0/", "http://0x7F.0.0.1./"):
            with self.assertRaises(preview._Stop, msg=url) as ctx:
                preview.parse(url)
            self.assertEqual(ctx.exception.answer.status, 422, url)
        self.assertEqual(preview.parse("http://0x08080808/").host, "8.8.8.8")
        self.assertEqual(preview.parse("http://134744072/a").url, "http://8.8.8.8/a")
        self.assertEqual(preview.parse("http://8.8.8.8/").host, "8.8.8.8")
        for url in ("http://1.2.3.4.5/", "http://0x7g.1/", "http://256.1.1.1/", "http://example.123/",
                    "http://09.1.1.1/", "http://1.16777216/"):
            with self.assertRaises(preview._Stop, msg=url) as ctx:
                preview.parse(url)
            self.assertEqual(ctx.exception.answer.status, 400, url)
        self.assertEqual(preview.parse("https://web3.example/").host, "web3.example")  # a name with digits is a name
        self.assertEqual(preview.parse("https://1password.com/").host, "1password.com")

    def test_the_real_open_never_runs_in_tests(self) -> None:
        with self.assertRaisesMessage(RuntimeError, "tried the network"):
            preview._open(preview.parse("https://example.com/"), "93.184.216.34", 0, 10)


class GuardTests(_Case):
    def test_a_name_that_resolves_to_a_private_address_is_never_opened(self) -> None:
        for ip in ("127.0.0.1", "10.1.2.3", "169.254.169.254", "::1", "fd00::5"):
            cache.clear()
            self.web.site("evil.example", ip, **{"/": page()})
            self.assertEqual(self.card("http://evil.example/").status, 422, ip)
        self.assertEqual(self.web.opened, [])

    def test_one_private_record_among_public_ones_refuses(self) -> None:
        self.web.dns["mixed.example"] = ["93.184.216.34", "10.0.0.1"]
        self.web.pages[("mixed.example", "/")] = page()
        self.assertEqual(self.card("https://mixed.example/").status, 422)
        self.assertEqual(self.web.opened, [])

    def test_the_connection_goes_to_the_checked_address(self) -> None:
        self.web.site("example.com", "93.184.216.34", **{"/": page()})
        self.assertEqual(self.card("https://example.com/").status, 200)
        self.assertEqual(self.web.opened[0][:3], ("example.com", "/", "93.184.216.34"))

    def test_a_redirect_to_a_private_host_is_refused(self) -> None:
        self.web.site("short.example", **{"/x": _Reply(302, {"location": "http://169.254.169.254/latest/"})})
        self.assertEqual(self.card("https://short.example/x").status, 422)
        self.web.site("short2.example", **{"/x": _Reply(301, {"location": "http://inside.example/"})})
        self.web.site("inside.example", "192.168.1.10", **{"/": page()})
        self.assertEqual(self.card("https://short2.example/x").status, 422)
        self.assertNotIn("inside.example", [o[0] for o in self.web.opened])
        self.web.site("short3.example", **{"/x": _Reply(302, {"location": "gopher://example.com/"})})
        self.assertEqual(self.card("https://short3.example/x").status, 422)  # the link was fine, its target isn't

    def test_a_redirect_to_a_number_host_or_an_ipv6_with_a_private_ipv4_inside_is_refused(self) -> None:
        """Finding be-int17 #12: each hop is parsed again, so these never get a connection."""
        for i, location in enumerate(("http://2130706433/", "http://0177.0.0.1:8080/", "http://[::ffff:127.0.0.1]/",
                                      "http://[::ffff:a9fe:a9fe]/latest/", "http://[2002:a00:1::]/",
                                      "https://[64:ff9b::a00:1]/")):
            self.web.site(f"hop{i}.example", **{"/x": _Reply(302, {"location": location})})
            self.assertEqual(self.card(f"https://hop{i}.example/x").status, 422, location)
        self.assertEqual({o[0] for o in self.web.opened}, {f"hop{i}.example" for i in range(6)})

    def test_redirects_are_followed_three_times_at_most(self) -> None:
        self.web.site("a.example", **{"/": _Reply(301, {"location": "https://b.example/start"})})
        self.web.site("b.example", **{"/start": _Reply(302, {"location": "/next"}), "/next": page("Landed")})
        answer = self.card("http://a.example/")
        self.assertEqual((answer.status, answer.body["title"], answer.body["site"]), (200, "Landed", "b.example"))
        self.web.site("loop.example", **{"/": _Reply(302, {"location": "/"})})
        self.assertEqual(self.card("https://loop.example/").status, 422)
        self.assertEqual(sum(1 for o in self.web.opened if o[0] == "loop.example"), preview.MAX_REDIRECTS + 1)

    def test_the_page_is_read_up_to_64_kb(self) -> None:
        self.web.site("example.com", **{"/": page()})
        self.card("https://example.com/")
        self.assertEqual(self.web.opened[0][3], 64 * 1024)


class CardTests(_Case):
    def test_title_site_and_png_icon(self) -> None:
        head = ('<meta property="og:title" content="Q4 plan &amp; budget">'
                '<link rel="icon" type="image/svg+xml" href="/i.svg"><link rel="shortcut icon" href="/i.png">')
        self.web.site("docs.example.com", **{"/d/1?x=2": page("Ignored", head), "/i.png": _Reply(200, {}, PNG)})
        answer = self.card("https://docs.example.com/d/1?x=2#part")
        self.assertEqual(answer.status, 200)
        self.assertEqual(answer.body, {"title": "Q4 plan & budget", "site": "docs.example.com",
                                       "icon": "data:image/png;base64," + base64.b64encode(PNG).decode()})
        self.assertNotIn(("docs.example.com", "/i.svg"), [o[:2] for o in self.web.opened])  # no SVG, ever

    def test_title_fallbacks_and_cleaning(self) -> None:
        self.web.site("a.example", **{"/": page("  Line\n  one &mdash; two  ")})
        self.assertEqual(self.card("https://a.example/").body["title"], "Line one — two")
        self.web.site("b.example", **{"/": page("", '<meta name="twitter:title" content="From Twitter">')})
        self.assertEqual(self.card("https://b.example/").body["title"], "From Twitter")
        self.web.site("c.example", **{"/": page("x" * 500)})
        title = self.card("https://c.example/").body["title"]
        self.assertEqual((len(title), title[-1]), (200, "…"))

    def test_the_favicon_fallback_and_each_allowed_type(self) -> None:
        for data, kind in ((ICO, "x-icon"), (GIF, "gif"), (WEBP, "webp"), (JPEG, "jpeg"), (PNG, "png")):
            cache.clear()
            self.web.site("f.example", **{"/": page(), "/favicon.ico": _Reply(200, {}, data)})
            icon = self.card("https://f.example/").body["icon"]
            self.assertTrue(icon.startswith(f"data:image/{kind};base64,"), kind)

    def test_no_icon_when_it_is_not_an_image_too_big_or_missing(self) -> None:
        for reply in (_Reply(200, {"content-type": "image/png"}, b"<html>not a picture</html>"),
                      _Reply(200, {}, b"<svg xmlns='http://www.w3.org/2000/svg'/>"),
                      _Reply(200, {}, PNG + b"\x00" * 9000),
                      _Reply(200, {}, PNG, truncated=True),
                      _Reply(404, {}, b"")):
            cache.clear()
            self.web.site("g.example", **{"/": page(), "/favicon.ico": reply})
            answer = self.card("https://g.example/")
            self.assertEqual((answer.status, answer.body["icon"]), (200, ""))

    def test_an_icon_on_a_private_host_is_skipped(self) -> None:
        head = '<link rel="icon" href="http://10.0.0.1/i.png">'
        self.web.site("h.example", **{"/": page("Home", head), "/favicon.ico": _Reply(200, {}, ICO)})
        answer = self.card("https://h.example/")
        self.assertTrue(answer.body["icon"].startswith("data:image/x-icon"))
        self.assertNotIn("10.0.0.1", [o[2] for o in self.web.opened])

    def test_the_data_uri_cap(self) -> None:
        self.assertEqual(preview.data_uri(PNG + b"\x00" * (preview.ICON_READ_CAP - len(PNG)))[:22],
                         "data:image/png;base64,")
        self.assertLessEqual(len(preview.data_uri(PNG + b"\x00" * (preview.ICON_READ_CAP - len(PNG)))), 12000)
        self.assertEqual(preview.data_uri(PNG + b"\x00" * 9000), "")
        self.assertEqual(preview.data_uri(b"plain"), "")

    def test_not_html_or_no_title_is_no_card(self) -> None:
        self.web.site("pdf.example", **{"/a.pdf": _Reply(200, {"content-type": "application/pdf"}, b"%PDF-1.7")})
        self.assertEqual(self.card("https://pdf.example/a.pdf").status, 422)
        self.web.site("empty.example", **{"/": page("   ")})
        self.assertEqual(self.card("https://empty.example/").status, 422)

    def test_the_status_words(self) -> None:
        self.web.site("s.example", **{
            "/gone": _Reply(410, {}), "/err": _Reply(500, {}), "/busy": _Reply(429, {"retry-after": "120"}),
            "/down": _Reply(503, {}), "/teapot": _Reply(418, {}), "/slow": TimeoutError("slow"),
            "/reset": ConnectionResetError("reset"),
        })
        cases = {"/missing": (404, None), "/gone": (410, None), "/teapot": (422, None), "/err": (502, 60),
                 "/busy": (503, 120), "/down": (503, 60), "/slow": (504, 60), "/reset": (502, 60)}
        for path, (status, retry) in cases.items():
            answer = self.card(f"https://s.example{path}")
            self.assertEqual((answer.status, answer.retry_after), (status, retry), path)
        self.assertEqual(self.card("https://nowhere.example/").status, 404)  # the name doesn't exist

    def test_tls_errors_a_bad_certificate_is_no_card_a_dropped_handshake_is_ask_later(self) -> None:
        """Finding be-int17 #6: only a TLS failure that is the site's own (certificate, no TLS spoken) is cached."""
        import ssl

        wrong_version = ssl.SSLError(1, "[SSL: WRONG_VERSION_NUMBER] wrong version number")
        wrong_version.reason = "WRONG_VERSION_NUMBER"
        odd = ssl.SSLError(1, "[SSL] something else")
        odd.reason = "BAD_RECORD_MAC"
        self.web.site("t.example", **{
            "/cert": ssl.SSLCertVerificationError(1, "certificate verify failed"),
            "/plain": wrong_version,
            "/eof": ssl.SSLEOFError(8, "EOF occurred in violation of protocol"),
            "/zero": ssl.SSLZeroReturnError(6, "TLS/SSL connection has been closed"),
            "/syscall": ssl.SSLSyscallError(5, "reset"),
            "/odd": odd,
        })
        cases = {"/cert": (422, None), "/plain": (422, None), "/eof": (502, 60), "/zero": (502, 60),
                 "/syscall": (502, 60), "/odd": (502, 60)}
        for path, (status, retry) in cases.items():
            for _ in range(2):
                answer = self.card(f"https://t.example{path}")
                self.assertEqual((answer.status, answer.retry_after), (status, retry), path)
            opened = sum(1 for o in self.web.opened if o[1] == path)
            self.assertEqual(opened, 1 if status == 422 else 2, path)  # a no-card answer is cached, ask-later is not

    def test_a_name_lookup_that_never_answers_is_cut_at_the_deadline(self) -> None:
        """Finding be-int17 #1/#9: `getaddrinfo` has no timeout; the lookup is abandoned at the deadline (504)."""
        import threading
        import time

        release = threading.Event()
        self.addCleanup(release.set)

        def stuck(host: str, port: int) -> list[str]:
            release.wait(10)
            return ["93.184.216.34"]

        with mock.patch.object(preview, "_resolve", side_effect=stuck), mock.patch.object(preview, "TIMEOUT_S", 0.3):
            start = time.monotonic()
            answer = self.card("https://hangs.example/")
            took = time.monotonic() - start
        self.assertEqual((answer.status, answer.retry_after), (504, 60))
        self.assertLess(took, 1.0)
        self.assertEqual(self.web.opened, [])
        release.set()

    def test_lookups_at_once_are_bounded(self) -> None:
        import threading
        import time

        release = threading.Event()
        self.addCleanup(release.set)
        slots = threading.BoundedSemaphore(1)
        with mock.patch.object(preview, "_dns_slots", slots), \
                mock.patch.object(preview, "_resolve", side_effect=lambda h, p: (release.wait(10), ["8.8.8.8"])[1]):
            with self.assertRaises(TimeoutError):
                preview._lookup("a.example", 443, time.monotonic() + 0.2)  # holds the only slot
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                preview._lookup("b.example", 443, time.monotonic() + 0.2)  # waits for a slot, never starts a thread
            self.assertLess(time.monotonic() - start, 0.6)
            release.set()
            time.sleep(0.05)
            self.assertEqual(preview._lookup("c.example", 443, time.monotonic() + 1), ["8.8.8.8"])

    def test_answers_are_cached_per_url_but_never_ask_later(self) -> None:
        self.web.site("c.example", **{"/": page("Once"), "/err": _Reply(502, {})})
        self.assertEqual(self.card("https://c.example/").body["title"], "Once")
        self.web.pages[("c.example", "/")] = page("Twice")
        self.assertEqual(self.card("https://c.example/").body["title"], "Once")  # from the cache
        self.card("https://c.example/missing")
        self.card("https://c.example/missing")
        self.assertEqual(sum(1 for o in self.web.opened if o[1] == "/missing"), 1)  # a no-card answer is cached
        self.card("https://c.example/err")
        self.card("https://c.example/err")
        self.assertEqual(sum(1 for o in self.web.opened if o[1] == "/err"), 2)  # ask-later is not


class ReadLoopTests(TestCase):
    """The real `_open` read loop with a fake connection (no socket): the 64 KB cap and the deadline."""

    class FakeResponse:
        def __init__(self, chunks: int, slow: bool = False) -> None:
            self.status = 200
            self.left = chunks
            self.slow = slow

        def getheaders(self) -> list[tuple[str, str]]:
            return [("Content-Type", "text/html")]

        def read1(self, n: int) -> bytes:
            if self.slow:
                import time

                time.sleep(0.02)
            if self.left <= 0:
                return b""
            self.left -= 1
            return b"a" * n

    def conn(self, response: Any) -> Any:
        class FakeConn:
            sock = None

            def __init__(self, *args: Any) -> None:
                self.sent: list[Any] = []

            def request(self, method: str, path: str, headers: dict[str, str]) -> None:
                self.sent.append((method, path, headers))
                FakeConn.headers = headers

            def getresponse(self) -> Any:
                return response

            def close(self) -> None:
                pass

        return FakeConn

    def run_open(self, response: Any, cap: int, seconds: float = 3.0) -> Any:
        import time

        fake = self.conn(response)
        with mock.patch.object(preview.sys, "argv", ["manage.py", "runserver"]), \
                mock.patch.object(preview, "_PinnedHTTPS", fake):
            reply = preview._open(preview.parse("https://example.com/p"), "93.184.216.34",
                                  time.monotonic() + seconds, cap)
        return reply, fake

    def test_it_stops_at_the_cap_and_says_there_was_more(self) -> None:
        reply, fake = self.run_open(self.FakeResponse(chunks=100), 64 * 1024)
        self.assertEqual((len(reply.body), reply.truncated), (64 * 1024, True))
        self.assertEqual(fake.headers["Accept-Encoding"], "identity")  # never a compressed body
        reply, _ = self.run_open(self.FakeResponse(chunks=2), 64 * 1024)
        self.assertEqual((len(reply.body), reply.truncated), (2 * 8192, False))

    def test_a_slow_drip_hits_the_deadline(self) -> None:
        with self.assertRaises(TimeoutError):
            self.run_open(self.FakeResponse(chunks=10 ** 6, slow=True), 10 ** 9, seconds=0.1)


class WallClockDeadlineTests(TestCase):
    """Finding be-int17 #1/#9: the real `_open` against a local server on 127.0.0.1 (loopback only, the guard is
    bypassed on purpose by calling `_open` with the address): a server that drips the status line, the headers, a chunk
    size or the TLS handshake a byte at a time is cut off at the deadline, not after each byte's own timeout."""

    DEADLINE = 0.6
    # DECISIONS L76 be-core18 (3): 1.5 s of slack, so a PC busy with other lanes' suites stays green; the per-byte
    # failure these tests guard against took 12.9 s, far above DEADLINE + SLACK.
    SLACK = 1.5

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        # The process's one TLS context is built before the clock starts (a running server built it on its first
        # fetch): loading the OS certificate store took 2-9 s on a busy PC and failed the TLS case (core18 fixer).
        preview._tls_context()

    def test_the_tls_context_is_built_once_and_keeps_the_certificate_check(self) -> None:
        a, b = preview._tls_context(), preview._tls_context()
        self.assertIs(a, b)
        self.assertIs(a.sslsocket_class, preview._DeadlineSSLSocket)
        self.assertEqual((a.verify_mode, a.check_hostname), (ssl.CERT_REQUIRED, True))
        self.assertIs(preview._PinnedHTTPS("203.0.113.5", "example.com", 443, 10**9)._context, a)

    def serve(self, handler: Any) -> int:
        import threading

        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        stop = threading.Event()

        def run() -> None:
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                threading.Thread(target=self._guarded, args=(handler, conn, stop), daemon=True).start()

        threading.Thread(target=run, daemon=True).start()

        def close() -> None:
            stop.set()
            srv.close()

        self.addCleanup(close)
        return srv.getsockname()[1]

    @staticmethod
    def _guarded(handler: Any, conn: socket.socket, stop: Any) -> None:
        try:
            handler(conn, stop)
        except OSError:
            pass
        finally:
            conn.close()

    @staticmethod
    def drip(data: bytes, every: float = 0.15) -> Any:
        def handler(conn: socket.socket, stop: Any) -> None:
            conn.recv(4096)
            for b in data:
                if stop.wait(every):
                    return
                conn.sendall(bytes([b]))
            stop.wait(10)

        return handler

    def run_open(self, port: int, scheme: str = "http") -> float:
        import time

        target = preview._Target(scheme, "example.com", port, "/", f"{scheme}://example.com/")
        start = time.monotonic()
        with mock.patch.object(preview.sys, "argv", ["manage.py", "runserver"]), self.assertRaises(TimeoutError):
            preview._open(target, "127.0.0.1", start + self.DEADLINE, 64 * 1024)
        return time.monotonic() - start

    def test_a_status_line_and_headers_drip(self) -> None:
        port = self.serve(self.drip(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nX-Pad: " + b"a" * 200))
        self.assertLess(self.run_open(port), self.DEADLINE + self.SLACK)

    def test_a_chunk_size_drip(self) -> None:
        head = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nTransfer-Encoding: chunked\r\n\r\n"

        def handler(conn: socket.socket, stop: Any) -> None:
            conn.recv(4096)
            conn.sendall(head)
            for b in b"0" * 200:
                if stop.wait(0.15):
                    return
                conn.sendall(bytes([b]))

        self.assertLess(self.run_open(self.serve(handler)), self.DEADLINE + self.SLACK)

    def test_a_few_bytes_then_silence(self) -> None:
        port = self.serve(self.drip(b"HTTP/1.1 200 OK\r\nX", every=0.02))
        self.assertLess(self.run_open(port), self.DEADLINE + self.SLACK)

    def test_a_tls_handshake_that_never_answers(self) -> None:
        def silent(conn: socket.socket, stop: Any) -> None:
            stop.wait(10)

        self.assertLess(self.run_open(self.serve(silent), "https"), self.DEADLINE + self.SLACK)

    def test_a_fast_page_still_reads(self) -> None:
        import time

        def handler(conn: socket.socket, stop: Any) -> None:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nTransfer-Encoding: chunked\r\n\r\n"
                         b"5\r\nhello\r\n6\r\n world\r\n0\r\n\r\n")

        port = self.serve(handler)
        target = preview._Target("http", "example.com", port, "/", "http://example.com/")
        with mock.patch.object(preview.sys, "argv", ["manage.py", "runserver"]):
            reply = preview._open(target, "127.0.0.1", time.monotonic() + 3, 64 * 1024)
        self.assertEqual((reply.status, reply.body, reply.truncated), (200, b"hello world", False))


class ViewTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.c = make_company("acme")
        self.web.site("example.com", **{"/": page("Example"), "/favicon.ico": _Reply(200, {}, ICO)})

    def get(self, auth: str | None, url: str = "https://example.com/") -> Any:
        client = APIClient()
        if auth:
            client.credentials(HTTP_AUTHORIZATION=auth)
        return client.get(URL, {"url": url})

    def test_owner_member_session_and_a_pc_with_a_member(self) -> None:
        for auth in (f"Token {self.c.owner_token}", f"Member {self.c.member_token}", f"Device {self.c.device_token}"):
            r = self.get(auth)
            self.assertEqual(r.status_code, 200, (auth, r.content))
            self.assertEqual((r.json()["title"], r.json()["site"]), ("Example", "example.com"))
            self.assertTrue(r.json()["icon"].startswith("data:image/x-icon;base64,"))

    def test_who_is_refused(self) -> None:
        self.assertEqual(self.get(None).status_code, 401)
        self.assertEqual(self.get(f"Device {self.c.bare_device_token}").status_code, 403)  # a PC without a member
        _, no_consent = make_session(self.c.member, consent_version="")
        r = self.get(f"Member {no_consent}")
        self.assertEqual((r.status_code, r.json().get("code")), (403, "consent_required"))
        self.assertEqual(self.web.opened, [])

    def test_no_card_and_ask_later_answers(self) -> None:
        owner = f"Token {self.c.owner_token}"
        r = self.get(owner, "http://169.254.169.254/latest/meta-data/")
        self.assertEqual((r.status_code, r.json()), (422, {"detail": "No preview for this link."}))
        self.assertEqual(self.get(owner, "").status_code, 400)
        self.assertEqual(self.get(owner, "ftp://example.com/").status_code, 400)
        self.web.site("busy.example", **{"/": _Reply(429, {"retry-after": "90"})})
        with self.assertNoLogs("django.request", "ERROR"):
            r = self.get(owner, "https://busy.example/")
        self.assertEqual((r.status_code, r["Retry-After"]), (503, "90"))
        self.assertEqual(self.web.opened[-1][0], "busy.example")

    def test_the_throttle_per_caller(self) -> None:
        with mock.patch.dict(SimpleRateThrottle.THROTTLE_RATES, {"chat_preview": "2/min"}):
            for auth in (f"Member {self.c.member_token}", f"Token {self.c.owner_token}"):
                cache.clear()
                self.assertEqual([self.get(auth).status_code for _ in range(3)], [200, 200, 429], auth)
