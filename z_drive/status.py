"""
What the clients read about a company's Drive (v18 §3.5, §3.7.1, §3.9.1):

- `status_json(owner)`: `GET /api/drive/` (owner only): DriveStatus. Never a token.
- `drive_block(owner_id, can_hold)`: the `drive` key added to `GET {P}` on every file prefix (no email, no folder).
- `files_send(owner_id)`: "drive" when Drive is connected, else "none" (member `GET /api/member/me/`, F1 `send`,
  `drive.changed`). `files_send_for(state)` is the same answer for a state the caller already read (H1 reads it
  inside its one scalar query, so `files_send` costs H1 no query: z_apps.services docstring).
- `brief(owner_id, request)`: (connected, google_sub) for FileJSON's `drive` / `opens` and the ticket order, read at
  most once per request (memo on the request) or per `memo()` block (events render one line for many people).
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Iterator

from django.conf import settings

from . import rules as rules_mod
from .config import drive_enabled
from .models import DriveConnection

FOLDER_URL = "https://drive.google.com/drive/folders/{id}"


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


def connection(owner_id: int) -> DriveConnection | None:
    return DriveConnection.objects.filter(owner_id=owner_id).first()


def state_of(row: DriveConnection | None) -> str:
    return row.state if row is not None else "never"


def is_connected(owner_id: int, row: DriveConnection | None = None) -> bool:
    """Drive is on for this server and the company's connection is `connected` (not broken, not disconnected)."""
    if not drive_enabled():
        return False
    row = row if row is not None else connection(owner_id)
    return row is not None and row.state == DriveConnection.State.CONNECTED


def files_send(owner_id: int, row: DriveConnection | None = None) -> str:
    return "drive" if is_connected(owner_id, row) else "none"


def files_send_for(state: str | None) -> str:
    """`files_send` for a connection state already read ("connected", "broken", "disconnected", or None = no row)."""
    return "drive" if drive_enabled() and state == DriveConnection.State.CONNECTED else "none"


_MEMO: ContextVar[dict[int, tuple[bool, str]] | None] = ContextVar("zinwe_drive_brief", default=None)
_REQUEST_ATTR = "_zinwe_drive_brief"


@contextmanager
def memo() -> Iterator[None]:
    """Read each company's connection at most once inside this block (a nested block shares the outer one)."""
    token = _MEMO.set({}) if _MEMO.get() is None else None
    try:
        yield
    finally:
        if token is not None:
            _MEMO.reset(token)


def brief(owner_id: int, request: Any = None) -> tuple[bool, str]:
    """(connected, google_sub of the connected account). Drive off for this server -> (False, "")."""
    cache = getattr(request, _REQUEST_ATTR, None) if request is not None else None
    if cache is None and request is not None:
        cache = {}
        try:
            setattr(request, _REQUEST_ATTR, cache)
        except (AttributeError, TypeError):
            cache = None
    if cache is None:
        cache = _MEMO.get()
    if cache is not None and owner_id in cache:
        return cache[owner_id]
    value = (False, "")
    if drive_enabled():
        row = DriveConnection.objects.filter(owner_id=owner_id).values_list("state", "google_sub").first()
        if row is not None and row[0] == DriveConnection.State.CONNECTED:
            value = (True, row[1] or "")
    if cache is not None:
        cache[owner_id] = value
    return value


def unreachable(row: DriveConnection | None) -> dict[str, Any]:
    """Ready Drive files in a Google account other than the connected one (owner switched accounts, v18 §3.3)."""
    if row is None or not row.google_sub:
        return {"files": 0, "google_email": None}
    from z_chat.models import ChatFile

    count = (ChatFile.objects.filter(owner_id=row.owner_id, store="drive", drive_state="ready", reuse_of__isnull=True)
             .exclude(drive_sub="").exclude(drive_sub=row.google_sub).count())
    email = (row.previous_email or None) if count else None
    return {"files": count, "google_email": email}


def picker_json() -> dict[str, Any]:
    client_id = str(getattr(settings, "ZINWE_DRIVE_CLIENT_ID", "") or "")
    api_key = str(getattr(settings, "ZINWE_GOOGLE_PICKER_API_KEY", "") or "")
    app_id = str(getattr(settings, "ZINWE_GOOGLE_APP_ID", "") or "")
    enabled = bool(drive_enabled() and client_id and api_key and app_id)
    return {"enabled": enabled, "client_id": client_id if enabled else "", "api_key": api_key if enabled else "",
            "app_id": app_id if enabled else ""}


def status_json(owner: Any) -> dict[str, Any]:
    """DriveStatus (v18 §3.9.1). `enabled` false = this server has no Drive config (Connect can't work)."""
    row = DriveConnection.objects.select_related("connected_by").filter(owner_id=owner.pk).first()
    state = state_of(row)
    connected = state == DriveConnection.State.CONNECTED
    folder = None
    if row is not None and connected and row.root_folder_id:
        folder = {"name": settings.ZINWE_DRIVE_ROOT_NAME, "url": FOLDER_URL.format(id=row.root_folder_id)}
    last_error = None
    if row is not None and row.last_error_code:
        last_error = {"code": row.last_error_code, "at": _iso(row.last_error_at)}
    by = row.connected_by if row is not None else None
    return {
        "enabled": drive_enabled(),
        "state": state,
        "google_email": (row.google_email or None) if row is not None and state != "never" else None,
        "connected_at": _iso(row.connected_at) if row is not None else None,
        "connected_by": {"name": by.full_name or by.email.split("@")[0]} if by is not None else None,
        "folder": folder,
        "last_error": last_error,
        "rules": rules_mod.rules_for(owner.pk).json(),
        "unreachable": unreachable(row),
        "picker": picker_json(),
    }


def drive_block(owner_id: int, can_hold: bool) -> dict[str, Any]:
    """The `drive` key of `GET {P}` (v18 §3.5). Same for every caller of the company except `can_hold`."""
    snapshot = rules_mod.rules_for(owner_id)
    return {
        "connected": is_connected(owner_id),
        "mode": snapshot.mode,
        "version": snapshot.version,
        "rules": [dict(r) for r in snapshot.rules],
        "never_drive": list(rules_mod.NEVER_DRIVE),
        "can_hold": bool(can_hold),
    }
