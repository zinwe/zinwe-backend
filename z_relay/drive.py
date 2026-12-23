"""
The relay's Drive client (v1.8 FILE-04, spec v18 §3.7.3; item Z4b): two HTTPS calls per download, both async.

1. `open()`: `POST {ZINWE_API_INTERNAL_URL}/api/internal/drive/open/` with `X-Zinwe-Internal: <ZINWE_INTERNAL_KEY>`
   -> Django re-checks the ticket and the file and answers the company's access token + the Drive file id.
2. `media()`: `GET https://www.googleapis.com/drive/v3/files/<id>?alt=media` with `Authorization: Bearer`, forwarding
   only a valid Range. No other Google URL is ever built; never `acknowledgeAbuse=true`. Redirects are never followed
   blindly (§9: only that URL on www.googleapis.com): at most `MAX_REDIRECTS` hops, each to an `https` host under
   googleapis.com or googleusercontent.com on port 443; `Authorization` goes only to www.googleapis.com. Any other
   redirect is answered as Google's 3xx, which the relay turns into a 502.

The token lives in memory for this one transfer and is never logged. `aiohttp` is pinned in requirements.txt (it
came in through pywebpush only). Tests swap the whole client (`Relay(drive_client=...)`): no test reaches Google.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, AsyncIterator
from urllib.parse import urljoin, urlsplit

GOOGLE_MEDIA = "https://www.googleapis.com/drive/v3/files/{id}?alt=media"
DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{10,128}$")
CHUNK = 256 * 1024
BROKER_PATH = "/api/internal/drive/open/"
ERROR_BODY_MAX = 64 * 1024
MAX_REDIRECTS = 3
REDIRECTS = (301, 302, 303, 307, 308)
GOOGLE_API_HOST = "www.googleapis.com"
REDIRECT_HOSTS = (".googleapis.com", ".googleusercontent.com")


def redirect_target(current: str, location: str) -> str | None:
    """The absolute URL a Google redirect may lead to, or None: only `https` on port 443 to a host under
    googleapis.com / googleusercontent.com, with no user info. A relative `Location` is resolved against `current`."""
    if not location or len(location) > 4096:
        return None
    target = urljoin(current, location.strip())
    try:
        parts = urlsplit(target)
        port = parts.port
    except ValueError:
        return None
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme != "https" or parts.username is not None or parts.password is not None:
        return None
    if port not in (None, 443) or not host.endswith(REDIRECT_HOSTS):
        return None
    return target


def sends_token(url: str) -> bool:
    """The bearer token goes only to Google's API host over https (never to a content host a redirect named)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and (parts.hostname or "").lower() == GOOGLE_API_HOST


@dataclass
class BrokerAnswer:
    status: int
    body: dict[str, Any] = field(default_factory=dict)


class Media:
    """Google's answer to one media GET: `status`, the error `reason` (non-2xx), and the body in chunks."""

    status: int = 0
    reason: str = ""

    def chunks(self) -> AsyncIterator[bytes]:  # pragma: no cover - interface
        raise NotImplementedError

    async def close(self) -> None:  # pragma: no cover - interface
        return None


def _setting(name: str) -> str:
    try:
        from django.conf import settings

        value = getattr(settings, name, "") or ""
    except Exception:  # noqa: BLE001 - settings not configured: fall back to the environment
        value = ""
    return str(value or os.environ.get(name, "") or "")


def error_reason(raw: bytes) -> str:
    """Google's first error `reason` (e.g. `cannotDownloadAbusiveFile`), or ""."""
    try:
        data = json.loads(raw[:ERROR_BODY_MAX].decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return ""
    error = data.get("error") if isinstance(data, dict) else None
    if not isinstance(error, dict):
        return ""
    for item in error.get("errors") or []:
        if isinstance(item, dict) and item.get("reason"):
            return str(item["reason"])
    for item in error.get("details") or []:
        if isinstance(item, dict) and item.get("reason"):
            return str(item["reason"])
    return ""


class _AiohttpMedia(Media):
    def __init__(self, response: Any) -> None:
        self._response = response
        self.status = response.status

    async def read_reason(self) -> None:
        try:
            self.reason = error_reason(await self._response.content.read(ERROR_BODY_MAX))
        except Exception:  # noqa: BLE001 - a broken error body: no reason
            self.reason = ""

    async def chunks(self) -> AsyncIterator[bytes]:
        async for chunk in self._response.content.iter_chunked(CHUNK):
            yield chunk

    async def close(self) -> None:
        self._response.release()


class HttpDriveClient:
    """The real client (aiohttp). One session per relay process, made on first use inside the running loop."""

    def __init__(self, api_base: str | None = None, key: str | None = None, google_media: str = GOOGLE_MEDIA) -> None:
        self.api_base = (api_base if api_base is not None else _setting("ZINWE_API_INTERNAL_URL")).rstrip("/")
        self.key = key if key is not None else _setting("ZINWE_INTERNAL_KEY")
        self.google_media = google_media
        self._session: Any = None

    def _client(self) -> Any:
        import aiohttp

        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=None, connect=10, sock_connect=10, sock_read=60),
                auto_decompress=False,
            )
        return self._session

    async def aclose(self) -> None:
        """The relay's lifespan shutdown: close the one HTTP session (nothing to do when none was made)."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def open(self, file_id: str, ticket: str, *, force_refresh: bool = False, length: int = 0,
                   report: str = "") -> BrokerAnswer:
        import aiohttp

        if not self.api_base or not self.key:
            return BrokerAnswer(503, {"detail": "The relay can't reach Zinwe."})
        body: dict[str, Any] = {"file_id": file_id, "ticket": ticket, "force_refresh": force_refresh,
                                "length": length}
        if report:
            body["report"] = report
        try:
            async with self._client().post(self.api_base + BROKER_PATH, json=body,
                                           headers={"X-Zinwe-Internal": self.key},
                                           timeout=aiohttp.ClientTimeout(total=15)) as response:
                raw = await response.content.read(ERROR_BODY_MAX)
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                except ValueError:
                    data = {}
                return BrokerAnswer(response.status, data if isinstance(data, dict) else {})
        except (aiohttp.ClientError, TimeoutError, OSError):
            return BrokerAnswer(503, {"detail": "The relay can't reach Zinwe."})

    async def media(self, access_token: str, drive_file_id: str, range_header: str | None) -> Media:
        import aiohttp

        if not DRIVE_ID.match(drive_file_id or ""):
            raise ValueError("not a Drive file id")
        base = {"Accept-Encoding": "identity"}
        if range_header:
            base["Range"] = range_header
        url = self.google_media.format(id=drive_file_id)
        first = True
        hops = 0
        while True:
            headers = dict(base)
            if first or sends_token(url):  # the configured media URL always gets it (tests point it at loopback)
                headers["Authorization"] = f"Bearer {access_token}"
            try:
                response = await self._client().get(url, headers=headers, allow_redirects=False)
            except (aiohttp.ClientError, TimeoutError, OSError):
                failed = Media()
                failed.status = 599
                return failed
            if response.status not in REDIRECTS or hops >= MAX_REDIRECTS:
                break
            target = redirect_target(url, response.headers.get("Location", ""))
            if target is None:
                break  # a redirect we don't follow: answered as Google's 3xx (the relay says 502)
            response.release()
            url, first, hops = target, False, hops + 1
        media = _AiohttpMedia(response)
        if response.status not in (200, 206):
            await media.read_reason()
        return media
