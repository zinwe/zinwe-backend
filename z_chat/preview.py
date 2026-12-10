"""
CHAT-03 (v1.7 D9): link preview for chat bubbles (contract `core.md` C43, DECISIONS L33 / L65).

`GET /api/chat/preview/?url=<http(s) url>` answers 200 `{title, site, icon}` or a no-card / ask-later status:

- 200: `title` (og:title, else <title>), `site` = the host the link opens (after redirects, ASCII / punycode),
  `icon` = a `data:image/(png|jpeg|gif|webp|x-icon);base64,…` URI of at most 12000 chars, or "".
- 400 the url itself is unusable (missing, not http/https, user:pass@, too long); 404 / 410 the page said so (or the
  name doesn't exist); 422 no card can be made (a private / non-public host, also after a redirect, an odd port, not
  an HTML page, no title, too many redirects). Clients may cache these.
- 502 / 503 / 504 ask later (the site failed, asked us to slow down, or was too slow). Never cached; `Retry-After`.

SSRF guard (the whole point of doing this on the server): only http / https on ports 80, 443, 8080, 8443; the name
is resolved here and EVERY address it resolves to must be public (`is_global`, no private, loopback, link-local
(incl. the cloud metadata address 169.254.169.254), shared CGNAT, multicast, reserved, unspecified, ULA, or an IPv6
address that embeds one of those); the connection goes to that checked address (no second lookup, so DNS rebinding
can't swap it) with the real name for Host and TLS (certificates are verified); redirects are followed by hand, at most
3, and each hop is checked the same way. One deadline of 3 s covers the page and its icon; at most 64 KB of the page is
read, never decompressed (`Accept-Encoding: identity`). Answers are cached per URL.

Tests never touch the network: `_open` (one HTTP exchange with a checked address) and `_resolve` are the seams the
tests replace, and in the test run the real `_open` refuses to run.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import re
import socket
import ssl
import sys
import time
from dataclasses import dataclass, field
from html.parser import HTMLParser
from http import client as http_client
from typing import Any
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

from django.core.cache import cache

logger = logging.getLogger("zinwe.chat.preview")

TIMEOUT_S = 3.0
READ_CAP = 64 * 1024
ICON_MAX_CHARS = 12000
ICON_READ_CAP = (ICON_MAX_CHARS - len("data:image/x-icon;base64,")) // 4 * 3  # the most bytes that can still fit
MAX_REDIRECTS = 3
URL_MAX = 2048
TITLE_MAX = 200
PORTS = {"http": {80, 8080}, "https": {443, 8443}}
CACHE_OK_S = 24 * 3600
CACHE_NO_CARD_S = 6 * 3600
RETRY_AFTER_S = 60
USER_AGENT = "ZinweLinkPreview/1.0 (+https://zinwe.io)"
NO_CARD = (400, 404, 410, 422)
_PATH_SAFE = "/%:@!$&'()*+,;=-._~"


@dataclass
class Answer:
    status: int
    body: dict[str, Any] | None = None
    retry_after: int | None = None


class _Stop(Exception):
    """End the preview with this answer."""

    def __init__(self, status: int, detail: str, retry_after: int | None = None) -> None:
        super().__init__(detail)
        self.answer = Answer(status, {"detail": detail}, retry_after)


@dataclass
class _Reply:
    status: int
    headers: dict[str, str]
    body: bytes = b""
    truncated: bool = False


@dataclass
class _Target:
    scheme: str
    host: str  # ASCII (IDNA), lower case
    port: int
    path: str  # path + query, never the fragment
    url: str = field(default="")


# --- the url ---------------------------------------------------------------------------------------------------------


def _ascii_host(host: str) -> str:
    host = host.strip().rstrip(".").lower()
    if not host:
        raise _Stop(400, "That isn't a web link.")
    try:
        ipaddress.ip_address(host.strip("[]"))
        return host.strip("[]")
    except ValueError:
        pass
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        raise _Stop(400, "That isn't a web link.") from None


def parse(url: str) -> _Target:
    """The checked parts of an http(s) URL (400 / 422 `_Stop` otherwise). No network."""
    url = (url or "").strip()
    if not url or len(url) > URL_MAX or any(c in url for c in "\r\n\t\x00 "):
        raise _Stop(400, "That isn't a web link.")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise _Stop(400, "That isn't a web link.") from None
    scheme = parts.scheme.lower()
    if scheme not in PORTS or not parts.hostname:
        raise _Stop(400, "That isn't a web link.")
    if parts.username is not None or parts.password is not None:
        raise _Stop(400, "That isn't a web link.")
    host = _ascii_host(parts.hostname)
    port = port or (443 if scheme == "https" else 80)
    if port not in PORTS[scheme]:
        raise _Stop(422, "No preview for this link.")
    if _is_ip(host) and not is_public(ipaddress.ip_address(host)):
        raise _Stop(422, "No preview for this link.")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".home.arpa")):
        raise _Stop(422, "No preview for this link.")
    # Non-ASCII in the path or query is sent percent-encoded (http.client sends ASCII only); `%xx` stays as it was.
    raw_path = quote(parts.path or "/", safe=_PATH_SAFE)
    raw_query = quote(parts.query, safe=_PATH_SAFE + "?/")
    path = raw_path + ("?" + raw_query if raw_query else "")
    netloc = f"[{host}]" if ":" in host else host
    if parts.port:
        netloc += f":{port}"
    return _Target(scheme, host, port, path, urlunsplit((scheme, netloc, raw_path, raw_query, "")))


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def is_public(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Only globally routable unicast addresses; an IPv6 address that carries an IPv4 one is judged by it too."""
    if isinstance(ip, ipaddress.IPv6Address):
        for inner in (ip.ipv4_mapped, ip.sixtofour, (ip.teredo or (None, None))[1]):
            if inner is not None and not is_public(inner):
                return False
        if ip.ipv4_mapped is not None:
            return True
    return bool(ip.is_global) and not ip.is_multicast and not ip.is_reserved and not ip.is_unspecified


# --- the network seams (replaced in tests) ----------------------------------------------------------------------------


def _resolve(host: str, port: int) -> list[str]:
    """Every address the name has (A + AAAA)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


class _PinnedHTTPS(http_client.HTTPSConnection):
    """HTTPS to an address already checked, with the real name for SNI and the certificate check."""

    def __init__(self, ip: str, host: str, port: int, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ip = ip

    def connect(self) -> None:
        sock = socket.create_connection((self._ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)  # type: ignore[attr-defined]


class _PinnedHTTP(http_client.HTTPConnection):
    def __init__(self, ip: str, host: str, port: int, timeout: float) -> None:
        super().__init__(host, port, timeout=timeout)
        self._ip = ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._ip, self.port), self.timeout)


def _open(target: _Target, ip: str, deadline: float, cap: int) -> _Reply:
    """One GET to `ip` (already checked public) for `target`; reads at most `cap` bytes before `deadline`."""
    if sys.argv[1:2] == ["test"]:  # the test run never reaches the internet
        raise RuntimeError("link preview tried the network in a test: mock z_chat.preview._open")
    left = max(deadline - time.monotonic(), 0.05)
    conn_cls = _PinnedHTTPS if target.scheme == "https" else _PinnedHTTP
    conn = conn_cls(ip, target.host, target.port, left)
    try:
        conn.request("GET", target.path, headers={
            "User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml;q=0.9,image/*;q=0.8",
            "Accept-Encoding": "identity", "Accept-Language": "en-IN,en;q=0.8", "Connection": "close",
        })
        resp = conn.getresponse()
        headers = {k.lower(): v for k, v in resp.getheaders()}
        chunks: list[bytes] = []
        size = 0
        truncated = False
        if 200 <= resp.status < 300:
            while size < cap:
                if time.monotonic() > deadline:
                    raise TimeoutError("preview read deadline")
                if conn.sock is not None:
                    conn.sock.settimeout(max(deadline - time.monotonic(), 0.05))
                chunk = resp.read1(min(8192, cap - size))
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            else:
                truncated = bool(resp.read1(1))
        return _Reply(resp.status, headers, b"".join(chunks), truncated)
    finally:
        conn.close()


# --- fetch with the guard ---------------------------------------------------------------------------------------------


def _checked_ip(target: _Target) -> str:
    """The address to connect to: every address of the name must be public (422 otherwise; 404 when none)."""
    if _is_ip(target.host):
        return target.host
    try:
        addresses = _resolve(target.host, target.port)
    except socket.gaierror as exc:
        if exc.errno == getattr(socket, "EAI_AGAIN", object()):  # the DNS server didn't answer: ask later
            raise _Stop(502, "Couldn't reach that site. Try again later.", RETRY_AFTER_S) from None
        raise _Stop(404, "That site wasn't found.") from None
    except UnicodeError:
        raise _Stop(404, "That site wasn't found.") from None
    except OSError:
        raise _Stop(502, "Couldn't reach that site. Try again later.", RETRY_AFTER_S) from None
    if not addresses:
        raise _Stop(404, "That site wasn't found.")
    ips = []
    for a in addresses:
        try:
            ips.append(ipaddress.ip_address(a.split("%", 1)[0]))
        except ValueError:
            raise _Stop(422, "No preview for this link.") from None
    if not all(is_public(ip) for ip in ips):
        logger.info("link preview refused a non-public address for %s", target.host)
        raise _Stop(422, "No preview for this link.")
    return str(ips[0])


def fetch(url: str, deadline: float, cap: int, page: bool = True) -> tuple[_Target, _Reply]:
    """GET with redirects followed by hand (each hop parsed and checked again). `page`: the status words for the
    page itself (a 404 / 410 there is the answer); for an icon every failure is just "no icon"."""
    target = parse(url)
    for _hop in range(MAX_REDIRECTS + 1):
        ip = _checked_ip(target)
        try:
            reply = _open(target, ip, deadline, cap)
        except (TimeoutError, socket.timeout):
            raise _Stop(504, "That site was too slow. Try again later.", RETRY_AFTER_S) from None
        except ssl.SSLError:
            raise _Stop(422, "No preview for this link.") from None
        except (OSError, http_client.HTTPException):
            raise _Stop(502, "Couldn't reach that site. Try again later.", RETRY_AFTER_S) from None
        except ValueError:  # a header or URL http.client won't send / parse
            raise _Stop(422, "No preview for this link.") from None
        if reply.status in (301, 302, 303, 307, 308):
            location = reply.headers.get("location", "")
            if not location:
                raise _Stop(422, "No preview for this link.")
            try:
                target = parse(urljoin(target.url, location))
            except _Stop as stop:  # the link was fine; where it leads isn't: no card (never "bad link")
                raise _Stop(422 if stop.answer.status == 400 else stop.answer.status, "No preview for this link.") \
                    from None
            continue
        if page:
            if reply.status in (404, 410):
                raise _Stop(reply.status, "That page wasn't found." if reply.status == 404 else "That page is gone.")
            if reply.status in (429, 503):
                retry = _retry_after(reply.headers.get("retry-after"))
                raise _Stop(503, "That site is busy. Try again later.", retry)
            if reply.status >= 500:
                raise _Stop(502, "Couldn't reach that site. Try again later.", RETRY_AFTER_S)
            if not 200 <= reply.status < 300:
                raise _Stop(422, "No preview for this link.")
        return target, reply
    raise _Stop(422, "No preview for this link.")


def _retry_after(value: str | None) -> int:
    try:
        return min(max(int(value or ""), 1), 3600)
    except ValueError:
        return RETRY_AFTER_S


# --- the page -----------------------------------------------------------------------------------------------------------


class _Head(HTMLParser):
    """The few things a card needs from the page's head."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.og_title = ""
        self.tw_title = ""
        self.title = ""
        self.icons: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self.done = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.done:
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "title" and not self.title:
            self._in_title = True
        elif tag == "meta":
            key = (a.get("property") or a.get("name") or "").strip().lower()
            if key == "og:title" and not self.og_title:
                self.og_title = a.get("content", "")
            elif key == "twitter:title" and not self.tw_title:
                self.tw_title = a.get("content", "")
        elif tag == "link":
            rel = set((a.get("rel") or "").lower().split())
            if rel & {"icon", "apple-touch-icon"} and a.get("href") and "image/svg" not in a.get("type", "").lower():
                self.icons.append(a["href"])
        elif tag == "body":
            self.done = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._in_title:
            self._in_title = False
            self.title = "".join(self._title_parts)
        elif tag == "head":
            self.done = True

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)


def _clean(text: str) -> str:
    """One line, at most TITLE_MAX characters (the parser already turned `&amp;` etc. into characters)."""
    text = " ".join((text or "").split())
    return text if len(text) <= TITLE_MAX else text[: TITLE_MAX - 1].rstrip() + "…"


_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([A-Za-z0-9_\-]+)""", re.I)


def _decode(body: bytes, content_type: str) -> str:
    charset = ""
    m = re.search(r"charset\s*=\s*\"?([A-Za-z0-9_\-]+)", content_type or "", re.I)
    if m:
        charset = m.group(1)
    else:
        m2 = _META_CHARSET.search(body[:4096])
        if m2:
            charset = m2.group(1).decode("ascii", "ignore")
    try:
        return body.decode(charset or "utf-8", errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def read_head(text: str) -> _Head:
    head = _Head()
    try:
        head.feed(text)
        head.close()
    except Exception:  # noqa: BLE001 -- a broken page gives what was read before the break
        pass
    if head._in_title and not head.title:
        head.title = "".join(head._title_parts)
    return head


# --- the icon -------------------------------------------------------------------------------------------------------------


def icon_type(data: bytes) -> str:
    """The image type from the bytes themselves (never the server's Content-Type), or ""."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "x-icon"
    return ""


def data_uri(data: bytes) -> str:
    kind = icon_type(data)
    if not kind:
        return ""
    uri = f"data:image/{kind};base64,{base64.b64encode(data).decode('ascii')}"
    return uri if len(uri) <= ICON_MAX_CHARS else ""


def _icon(page: _Target, head: _Head, deadline: float) -> str:
    candidates = [urljoin(page.url, href) for href in head.icons[:3]]
    candidates.append(urljoin(page.url, "/favicon.ico"))
    for url in dict.fromkeys(candidates):
        if time.monotonic() >= deadline:
            return ""
        try:
            _target, reply = fetch(url, deadline, ICON_READ_CAP + 1, page=False)
        except _Stop:
            continue
        if not 200 <= reply.status < 300 or reply.truncated or len(reply.body) > ICON_READ_CAP:
            continue
        uri = data_uri(reply.body)
        if uri:
            return uri
    return ""


# --- the answer (cached per URL) ------------------------------------------------------------------------------------------


def _cache_key(url: str) -> str:
    return "chatpreview:" + hashlib.sha256(url.encode("utf-8", "surrogatepass")).hexdigest()


def build(url: str) -> Answer:
    deadline = time.monotonic() + TIMEOUT_S
    try:
        target, reply = fetch(url, deadline, READ_CAP)
        content_type = reply.headers.get("content-type", "").lower()
        if "text/html" not in content_type and "application/xhtml+xml" not in content_type:
            raise _Stop(422, "No preview for this link.")
        head = read_head(_decode(reply.body, content_type))
        title = _clean(head.og_title) or _clean(head.tw_title) or _clean(head.title)
        if not title:
            raise _Stop(422, "No preview for this link.")
        return Answer(200, {"title": title, "site": target.host, "icon": _icon(target, head, deadline)})
    except _Stop as stop:
        return stop.answer


def preview(url: str) -> Answer:
    """The card for `url`, from the cache when it was made before (200 and no-card answers are cached)."""
    key = _cache_key((url or "").strip())
    hit = cache.get(key)
    if hit is not None:
        return Answer(hit[0], hit[1])
    answer = build(url)
    if answer.status == 200:
        cache.set(key, (answer.status, answer.body), CACHE_OK_S)
    elif answer.status in NO_CARD:
        cache.set(key, (answer.status, answer.body), CACHE_NO_CARD_S)
    return answer
