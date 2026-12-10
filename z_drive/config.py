"""
Is Google Drive on for this server (v18 §3.3)? Only with ZINWE_DRIVE_ENABLED, a client id and secret, an exact
redirect URI and a readable token key. Anything missing = off, everywhere (fail closed): Drive routes answer 503
`drive_off`, the callback redirects with `drive_error=off`, and `files_send` stays "none".

The shared error type of the Drive routes lives here too: `DriveRefused(status, code, detail)` -> `{"code", "detail"}`
(core §3.13).
"""
from __future__ import annotations

from typing import Any

from django.conf import settings

from . import crypto

# Words (v18 §3.12; the owner reads these).
OFF = "Google Drive isn't available right now."
NOT_CONNECTED = "Google Drive isn't connected."
BROKEN = "Google Drive got disconnected from Zinwe. Connect it again on the Storage page."
PENDING_EXPIRED = "This link has expired. Connect Google Drive again."
NOT_YOUR_PENDING = "This Google Drive link was started from another Zinwe account. Connect Google Drive again."
GOOGLE_DOWN = "We couldn't reach Google Drive. Try again in a minute."


class DriveRefused(Exception):
    """A Drive call that can't go on: answered `{"code": code, "detail": detail}` with `status` (+ `extra` keys)."""

    def __init__(self, status: int, code: str, detail: str, **extra: Any) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.detail = detail
        self.extra = extra

    def body(self) -> dict[str, Any]:
        return {"code": self.code, "detail": self.detail, **self.extra}


def drive_off() -> DriveRefused:
    return DriveRefused(503, "drive_off", OFF)


def drive_enabled() -> bool:
    return bool(
        getattr(settings, "ZINWE_DRIVE_ENABLED", False)
        and getattr(settings, "ZINWE_DRIVE_CLIENT_ID", "")
        and getattr(settings, "ZINWE_DRIVE_CLIENT_SECRET", "")
        and getattr(settings, "ZINWE_DRIVE_REDIRECT_URI", "")
        and crypto.keys() is not None
    )


def require_enabled() -> None:
    if not drive_enabled():
        raise drive_off()


def portal_url(path: str) -> str:
    return f"{settings.ZINWE_PORTAL_URL}{path}"
