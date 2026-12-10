"""
The company's folders in Drive (v18 §3.2, DR4): `Zinwe` in My Drive of the connected account, with `Chat files` and
`Task files` inside (v1.9 adds `Note files`). Zinwe never creates a Drive permission or a share link.

`ensure(conn, access)`: keeps the stored ids that `files.get` still finds (a folder, not trashed); makes the rest.
On a reconnect with another Google account the caller clears the ids first, so all three are made new.
"""
from __future__ import annotations

import logging
from typing import Any

from django.conf import settings

from .google import FOLDER_MIME, GoogleError, client
from .models import DriveConnection

logger = logging.getLogger("zinwe.drive")

CHAT_FOLDER = "Chat files"
TASK_FOLDER = "Task files"


def _alive(access: str, folder_id: str) -> bool:
    if not folder_id:
        return False
    try:
        meta = client().get_file(access, folder_id, "id,trashed,mimeType")
    except GoogleError as exc:
        if exc.code == "not_found":
            return False
        raise
    return not meta.get("trashed") and meta.get("mimeType", FOLDER_MIME) == FOLDER_MIME


def ensure(conn: DriveConnection, access: str, log_recreate: bool = False) -> list[str]:
    """Make sure the three folders exist; sets their ids on `conn` (not saved). Returns the names made."""
    google = client()
    owner = str(conn.owner_id)
    made: list[str] = []
    if not _alive(access, conn.root_folder_id):
        conn.root_folder_id = google.create_folder(access, settings.ZINWE_DRIVE_ROOT_NAME, "", {"zinwe_root": owner})
        conn.chat_folder_id = conn.task_folder_id = ""
        made.append("root")
    for attr, name, key in (("chat_folder_id", CHAT_FOLDER, "chat"), ("task_folder_id", TASK_FOLDER, "task")):
        if not _alive(access, getattr(conn, attr)):
            setattr(conn, attr, google.create_folder(access, name, conn.root_folder_id,
                                                     {"zinwe_folder": key, "zinwe_owner": owner}))
            made.append(key)
    if made and log_recreate:
        logger.warning("drive: folder_recreated owner=%s folders=%s", conn.owner_id, ",".join(made))
    return made


def forget(conn: DriveConnection) -> None:
    conn.root_folder_id = conn.chat_folder_id = conn.task_folder_id = ""


def ids(conn: DriveConnection) -> dict[str, Any]:
    return {"root": conn.root_folder_id, "chat": conn.chat_folder_id, "task": conn.task_folder_id}
