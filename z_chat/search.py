"""
Drive file search `GET {P}search/` (v1.8 CHAT-05 / FILE-05, spec v18 §3.8; item Z6).

The index is the `ChatFile` rows themselves: nothing is read from Google. A result is a file that is in the company's
connected Drive (`store = drive`, `drive_state = ready`, the connected Google account), still `ok`, attached somewhere
the caller may open (the ticket rules: `files.owner_may_get` / `files.member_may_get`). The original and its copies
(`reuse_of`) collapse to one row whose `place` is the newest place the caller can see. The owner never gets a direct
chat's place or a `private` personal task's (guards (a), (b), (c)).
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.db.models import Q

from . import files
from .models import ChatFile

LIMIT_DEFAULT = 20
LIMIT_MAX = 50
SCAN_MAX = 500  # rows read to fill one page (collapsed copies and a member's out-of-window lines are skipped)
KINDS = ("image", "video", "audio", "document", "file")


class SearchRefused(Exception):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field
        self.message = message

    def body(self) -> dict[str, Any]:
        return {self.field: [self.message]}


def _params(params: Any) -> tuple[str, str, int]:
    q = (params.get("q") or "").strip()[:200]
    kind = params.get("kind") or ""
    if kind and kind not in KINDS:
        raise SearchRefused("kind", "image, video, audio, document or file.")
    raw = params.get("limit")
    if raw in (None, ""):
        return q, kind, LIMIT_DEFAULT
    if not str(raw).isdigit() or not 1 <= int(raw) <= LIMIT_MAX:
        raise SearchRefused("limit", f"From 1 to {LIMIT_MAX}.")
    return q, kind, int(raw)


def _base(owner_id: int, sub: str, q: str, kind: str) -> Any:
    qs = ChatFile.objects.filter(owner_id=owner_id, store=files.STORE_DRIVE, drive_state=files.DRIVE_READY,
                                 drive_sub=sub, stopped_at__isnull=True, deleted_at__isnull=True,
                                 attached_at__isnull=False)
    if q:
        qs = qs.filter(name__icontains=q)
    if kind:
        qs = qs.filter(kind=kind)
    return qs.select_related("owner", "by_member", "task", "chat_line__conversation", "member_message__member")


def _member_scope(member: Any) -> tuple[Q, dict[int, Any]]:
    """A coarse SQL filter for a member (tasks they see, chats they are in, their admin chat) + their chat rows, for
    the exact per-line window check (`visible_lines`)."""
    from z_devices.task_service import member_visible

    from . import services

    convs = {conv.pk: (conv, row) for conv, row in services.conversations_for_member(member)}
    scope = (Q(task__in=member_visible(member).values("pk")) | Q(task__isnull=False, by_member_id=member.pk)
             | Q(task__isnull=True, chat_line__conversation_id__in=list(convs))
             | Q(task__isnull=True, chat_line__isnull=True, member_message__member_id=member.pk))
    return scope, convs


def _member_sees_line(f: ChatFile, convs: dict[int, Any], floor: Any) -> bool:
    line = f.chat_line
    found = convs.get(line.conversation_id)
    if found is None or line.deleted_at is not None:
        return False
    _conv, row = found
    if floor is not None and line.created_at < floor:
        return False
    if line.created_at < row.joined_at - timedelta(seconds=1):
        return False
    return row.left_at is None or line.created_at <= row.left_at


def _place(f: ChatFile, member: Any, convs: dict[int, Any]) -> dict[str, Any] | None:
    from z_drive.storage import place_json

    if f.chat_line_id and f.chat_line.conversation.kind == "direct":
        conv, _row = convs[f.chat_line.conversation_id]
        other = next((p.member for p in conv.people.all() if p.member_id != member.pk), None)
        return {"kind": "direct", "id": conv.pk, "name": other.name if other is not None else ""}
    if f.member_message_id and member is not None:
        from .services import owner_name

        return {"kind": "admin", "member_id": member.pk, "name": owner_name(f.owner)}
    return place_json(f)


def search(owner: Any, member: Any, params: Any, request: Any, route: str) -> dict[str, Any]:
    """`member` None = the owner (route "owner"); else that member on a PC ("device") or a member session ("member")."""
    from z_drive.status import brief, memo

    q, kind, limit = _params(params)
    connected, sub = brief(owner.pk, request)
    if not connected or not sub:
        return {"results": []}
    qs = _base(owner.pk, sub, q, kind)
    convs: dict[int, Any] = {}
    floor = None
    if member is None:
        from z_drive.storage import owner_files

        qs = qs.filter(pk__in=owner_files(owner).values("pk"))
    else:
        from .services import chat_floor

        scope, convs = _member_scope(member)
        qs = qs.filter(scope)
        floor = chat_floor(owner)
    results: list[dict[str, Any]] = []
    seen: set[Any] = set()
    with memo():
        for f in qs.order_by("-attached_at", "-id")[:SCAN_MAX]:
            root = f.reuse_of_id or f.pk
            if root in seen:
                continue
            if member is not None and f.chat_line_id and not _member_sees_line(f, convs, floor):
                continue
            seen.add(root)
            results.append({
                "file": files.file_json(f, request, viewer_member_id=getattr(member, "pk", None), route=route),
                "place": _place(f, member, convs),
                "shared_at": files._iso(f.attached_at),
            })
            if len(results) >= limit:
                break
    return {"results": results}
