"""
The relay's loopback broker `POST /api/internal/drive/open/` (v1.8 FILE-04, spec v18 §3.7.3; item Z4b).

The relay checks a `drive` ticket's signature, then asks Django here for what one download needs: the company's
short-lived Google access token and the Drive file id (neither is ever in a ticket). Django re-checks the ticket AND
the file, so a file stopped one second ago fails even with a live ticket.

Who may call: whoever sends `X-Zinwe-Internal: <ZINWE_INTERNAL_KEY>` (compared in constant time). No key configured =
every call is refused. It never relies on `REMOTE_ADDR`; nginx also answers 404 for `/api/internal/` on every public
server block. No authentication class (no cookie or token is ever read), no throttle, no version gate.

Body `{"file_id", "ticket", "force_refresh"?, "length"?, "report"?}`:
- open (default) -> 200 `{"access_token", "drive_file_id", "size", "name", "inline_type", "first_name"}`; 410 when the
  file no longer opens; 409 `drive_not_ready` / `drive_disconnected`; the Drive refusals of `tokens.access_token`
  (409 `drive_not_connected` / `drive_broken`, 503 `drive_unreachable` / `drive_off`). `length` (the bytes this
  download asks for) is added to the company's daily relay total (an alert line above 50 GB a day, no cap).
- `"report": "missing"` (Google answered 404 to the download) -> the broker asks Google itself (`files.get`); a file
  gone or in the bin is marked `drive_state = missing` (G3: its line / task hears it) -> 410. Still there -> 200
  `{"missing": false}`.

The access token is read BEFORE any transaction (`tokens.access_token` commits a broken connection on its own). The
answer carries a token, so it is never cached and never logged.
"""
from __future__ import annotations

import hmac
import logging
import uuid
from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from z_relay import tickets

from .config import DriveRefused
from .google import DRIVE_ID, GoogleError, client

logger = logging.getLogger("zinwe.drive")

HEADER = "X-Zinwe-Internal"
FORBIDDEN = "Forbidden."
BAD_TICKET = "This link has expired. Ask for a new one."
GONE_FROM_DRIVE = "This file isn't in Google Drive any more."
DAY_SECONDS = 26 * 60 * 60  # the counter outlives its day a little (time zones, a late download)


def key_ok(given: str) -> bool:
    key = getattr(settings, "ZINWE_INTERNAL_KEY", "") or ""
    return bool(key) and hmac.compare_digest(given.encode("utf-8"), key.encode("utf-8"))


def count_bytes(owner_id: int, length: Any) -> int:
    """Add `length` to the company's relay Drive bytes for today; one warning line when the day crosses the alert."""
    try:
        n = int(length)
    except (TypeError, ValueError):
        return 0
    if n <= 0:
        return 0
    key = f"zinwe:drive:relay-bytes:{owner_id}:{timezone.localdate().isoformat()}"
    cache.add(key, 0, DAY_SECONDS)
    try:
        total = cache.incr(key, n)
    except ValueError:  # evicted between add and incr
        cache.set(key, n, DAY_SECONDS)
        total = n
    alert = int(getattr(settings, "ZINWE_DRIVE_RELAY_ALERT_BYTES", 50 * 1024 ** 3))
    if total - n < alert <= total:
        logger.warning("drive: relay Drive downloads of owner %s passed %s bytes today (%s)", owner_id, alert, total)
    return total


def _missing(f: Any) -> Response:
    """Google said 404 to the download: confirm with `files.get`, then mark the file `missing` (G3)."""
    from z_chat import files

    from .tokens import access_token
    from .uploads import _mark

    access = access_token(f.owner_id)  # outside any transaction
    try:
        meta = client().get_file(access, f.drive_file_id, "id,trashed")
        gone = bool(meta.get("trashed"))
    except GoogleError as exc:
        if exc.code not in ("not_found", "forbidden"):
            logger.info("drive: a missing report was not confirmed (%s)", exc.code)
            return Response({"missing": False})
        gone = True
    if not gone:
        return Response({"missing": False})
    with transaction.atomic():
        _mark(f, files.DRIVE_MISSING)
    logger.info("drive: a file of owner %s is gone from Drive", f.owner_id)
    return Response({"detail": GONE_FROM_DRIVE}, status=410)


class DriveOpenView(APIView):
    authentication_classes: list[Any] = []
    permission_classes = [AllowAny]
    throttle_classes: list[Any] = []

    def post(self, request: Request) -> Response:
        from z_chat import files
        from z_chat.models import ChatFile

        from .tokens import access_token

        if not key_ok(request.headers.get(HEADER, "")):
            return Response({"detail": FORBIDDEN}, status=403)
        data = request.data if isinstance(request.data, dict) else {}
        file_id = str(data.get("file_id") or "")
        ticket = tickets.read(data.get("ticket") if isinstance(data.get("ticket"), str) else None, tickets.DRIVE)
        try:
            pk = uuid.UUID(file_id)
        except ValueError:
            pk = None
        if ticket is None or pk is None or ticket.get("f") != file_id:
            return Response({"detail": BAD_TICKET}, status=403)
        f = ChatFile.objects.filter(pk=pk).select_related("owner", "by_member").first()
        if f is None or not files.is_available(f):
            return Response({"detail": files.NOT_SHARED}, status=410)
        if not files.is_drive_ready(f) or not DRIVE_ID.match(f.drive_file_id or ""):
            return Response({"code": "drive_not_ready", "detail": files.DRIVE_NOT_READY}, status=409)
        _, reachable = files.drive_view(f)
        if not reachable:
            return Response({"code": "drive_disconnected", "detail": files.DRIVE_DISCONNECTED}, status=409)
        try:
            if data.get("report") == "missing":
                return _missing(f)
            access = access_token(f.owner_id, force_refresh=data.get("force_refresh") is True)
        except DriveRefused as exc:
            return Response(exc.body(), status=exc.status)
        count_bytes(f.owner_id, data.get("length"))
        name = files.sender_name(f)
        response = Response({
            "access_token": access, "drive_file_id": f.drive_file_id, "size": f.size, "name": f.name,
            "inline_type": files.inline_type(f), "first_name": files.first_name(name),
        })
        response["Cache-Control"] = "no-store"
        return response
