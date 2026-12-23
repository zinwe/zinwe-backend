"""
Member team chat and chat files for the phone app and member web (contract `member-api.md` §3 C1–C10, F1–F6;
DECISIONS L86, the 2.12 journeys' M-1).

Thin views over the PC routes (member-api M2): each one is the `/api/devices/chat/…` view with the member auth code
`M` (§2.1: a member session only, consent gate, per-member throttle `member-<id>`, same scope `device_chat` and rate as
the PC). The service calls, the audience rules, the plan check (`team_chat`: lists `[]`, the rest 403
`feature_locked`), the live events (`z_chat.services` → `z_live.events`, so every subject `m<id>` gets them on its PC,
phone and member web) and core C49 (`client_ref` de-duplicated per member for 10 minutes, the same bucket as their PC)
are the PC route's own. What differs: the file routes in line JSON are the member ones (`route="member"`, §2.4), and
F1–F6 answer as `member-api` says for v1.7 (Q-M1 B: a member session never registers a file, F2 = 403
`files_need_pc`).

v1.8 join note: `v2/be-drive` builds F1–F8 with Drive in `z_chat/views.py` + `z_chat/member_urls.py` (DECISIONS L76(1)).
At that merge its `member_urls.py` wins and the v1.7 file views below (`MemberFilesView` … `MemberFileThumbView`) go.
"""
from __future__ import annotations

from typing import Any

from django.http import Http404
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response

from z_apps.authentication import IsMemberApp, MemberScopedThrottle, MemberTokenAuthentication
from z_apps.consent import ConsentGate
from z_apps.views import MemberView
from z_auth import entitlements as plan

from . import files, services, views


class _Member:
    """`M` (member-api §2.1) on top of a PC view: the session has `.owner`, `.member` and `.member_id` like a `Device`,
    so the PC view's code runs unchanged for the member it belongs to."""

    authentication_classes = [MemberTokenAuthentication]
    permission_classes = [IsMemberApp, ConsentGate]
    throttle_classes = [MemberScopedThrottle]
    throttle_scope = "device_chat"


# --- C1–C10: groups and direct chats ---------------------------------------------------------------------------------


class MemberConversationsView(_Member, views.DeviceConversationsView):
    """C1 `GET /api/member/chat/` -> [ConversationJSON]: the member's groups and direct chats."""


class MemberConversationView(_Member, views.DeviceConversationView):
    """C2 `GET`, C3 `PATCH /api/member/chat/<id>/` {pinned?, muted?, unread?} -> ConversationJSON; 404 if not theirs."""


class MemberMessagesView(_Member, views.DeviceMessagesView):
    """C4 `GET /api/member/chat/<id>/messages/?after=&before=&limit=` -> [Line]; C5 `POST` {body, reply_to?, file_id?,
    client_ref?} -> 201 Line (200 for a C49 repeat)."""


class MemberMessageView(_Member, views.DeviceMessageView):
    """C6 `PATCH` {body} / C7 `DELETE /api/member/chat/<id>/messages/<line>/` -> Line (own lines, within 15 minutes)."""


class MemberReadView(_Member, views.DeviceReadView):
    """C8 `POST /api/member/chat/<id>/read/` -> {"ok": true}."""


class MemberDirectView(_Member, views.DeviceDirectView):
    """C9 `POST /api/member/chat/direct/` {member_id} -> ConversationJSON (201 new, 200 existing)."""


class MemberPeopleView(_Member, views.DevicePeopleView):
    """C10 `GET /api/member/chat/people/` -> teammates this member can message, with `picture`."""


# --- F1, F3–F6: chat files (v1.7, Q-M1 B) ------------------------------------------------------------------------------


class _MemberFileView(MemberView):
    throttle_scope = "device_chat"

    def require(self) -> None:
        if not plan.entitlements_for(self.session.owner).has(plan.TEAM_CHAT):
            raise plan.FeatureLocked(plan.TEAM_CHAT)

    def file(self, file_id: Any) -> Any:
        """Chats the member can see, their admin chat, their tasks and their own files; anything else 404."""
        self.require()
        row = files.find(file_id)
        if row is None or not files.member_may_get(self.session.member, row):
            raise Http404
        return row

    def json(self, request: Request, row: Any) -> dict[str, Any] | None:
        return files.file_json(row, request, route="member", viewer_member_id=self.session.member_id)


class MemberFilesView(_MemberFileView):
    """F1 `GET /api/member/chat/files/` -> {allowed, max_bytes, keep_days, send}; `send` = "none" in v1.7 (Q-M1 B,
    core §4.3). F2 `POST` (register) -> 403 `files_need_pc`: a phone or member web never holds a file before Drive."""

    def get(self, request: Request) -> Response:
        owner = self.session.owner
        return Response({"allowed": services.files_allowed(owner),
                         "max_bytes": plan.entitlements_for(owner).file_max_bytes,
                         "keep_days": files.FILE_KEEP_DAYS, "send": "none"})

    def post(self, request: Request) -> Response:
        self.require()
        return Response({"code": "files_need_pc", "detail": "Send files from the Zinwe app on your PC."},
                        status=status.HTTP_403_FORBIDDEN)


class MemberFileView(_MemberFileView):
    """F3 `GET /api/member/chat/files/<uuid>/` -> FileJSON with the member routes."""

    def get(self, request: Request, file_id: Any) -> Response:
        return Response(self.json(request, self.file(file_id)))


class MemberFileStopView(_MemberFileView):
    """F6 `POST /api/member/chat/files/<uuid>/stop/`: the member who shared it (from any of their devices, so a phone
    can stop a file its PC shared) -> FileJSON."""

    def post(self, request: Request, file_id: Any) -> Response:
        row = self.file(file_id)
        if not files.is_sender(row, None, self.session.member):
            raise Http404
        return Response(self.json(request, files.stop(row)))


class MemberFileTicketView(_MemberFileView):
    """F4 `POST /api/member/chat/files/<uuid>/ticket/` -> {url, inline_url, status_url, expires_at}; 410 not shared."""

    def post(self, request: Request, file_id: Any) -> Response:
        return views._ticket(request, self.file(file_id))


class MemberFileThumbView(_MemberFileView):
    """F5 `GET /api/member/chat/files/<uuid>/thumb/` -> the preview picture; 404."""

    def get(self, request: Request, file_id: Any) -> Any:
        return views._thumb(self.file(file_id))
