"""
Member admin chat, picture and Help for the phone app and member web (contract `member-api.md` §3 A1–A3, P1–P3, P6;
DECISIONS L86, the 2.12 journeys' M-1).

Thin views over the PC routes (member-api M2) with the member auth code `M` (§2.1: a member session only, consent gate,
per-member throttle). The admin chat services take the member (E9: `messages_for_member`, `mark_delivered_for_member`,
`mark_read_for_member`, `reply_as_member`; the PC names are one-line wrappers), so the PC and the phone run one code
path: the same live events (`admin_chat.message.new` / `admin_chat.read` to the owner and `m<id>`, the task thread
line for `about_task`, L7), the owner's push and core C49 `client_ref` de-duplication.
"""
from __future__ import annotations

from typing import Any

from django.core.files.base import ContentFile
from rest_framework import serializers, status
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response

from z_apps.authentication import MemberScopedThrottle
from z_apps.views import MemberView
from z_auth import entitlements as plan

from . import pictures, services
from .serializers import MemberIssueSerializer, MemberReplySerializer, MessageSerializer
from .views import _apply_picture, member_admin_post

# --- A1–A3: admin chat (the member and the owner) ---------------------------------------------------------------------


class AdminChatQuerySerializer(serializers.Serializer):
    before = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)


class MemberAdminChatView(MemberView):
    """
    A1 `GET /api/member/admin-chat/?before=<id>` -> bare [MessageJSON], newest first, 50 per page (§4.4: `before` = the
    50 lines older than that id); the member's devices have the owner's lines now ("Delivered", `admin_chat.read` to
    the owner). No `team_chat` on the plan: `[]`, as the PC route.
    A2 `POST /api/member/admin-chat/` {body, file_id?, about_task?, client_ref?} -> 201 MessageJSON (200 for a C49
    repeat). `about_todo` is not taken (to-dos are personal tasks since v1.7, tasks §9.1 C): 400.
    """

    throttle_scope = "device_chat"

    def get(self, request: Request) -> Response:
        if not plan.entitlements_for(self.session.owner).has(plan.TEAM_CHAT):
            return Response([])
        query = AdminChatQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        member = self.session.member
        services.mark_delivered_for_member(member)
        lines = services.messages_for_member(member, query.validated_data["before"])
        return Response(MessageSerializer(lines, many=True, context={"request": request}).data)

    def post(self, request: Request) -> Response:
        plan.require(self.session.owner, plan.TEAM_CHAT)
        if hasattr(request.data, "get") and request.data.get("about_todo") not in (None, ""):
            return Response({"about_todo": ["Use about_task: a to-do is a task now."]},
                            status=status.HTTP_400_BAD_REQUEST)
        data = MemberReplySerializer(data=request.data)
        data.is_valid(raise_exception=True)
        v = {**data.validated_data, "about_todo": None}
        return member_admin_post(request, self.session.member, v)


class MemberAdminChatReadView(MemberView):
    """A3 `POST /api/member/admin-chat/read/` -> {"marked": n}: the member opened the owner's lines ("Seen")."""

    throttle_scope = "device_chat"

    def post(self, request: Request) -> Response:
        return Response({"marked": services.mark_read_for_member(self.session.member)})


# --- P1–P3: the member's own picture -----------------------------------------------------------------------------------


class MemberMePictureView(MemberView):
    """P1 `GET /api/member/me/picture/` -> {picture}; P2 `PUT` (JSON {kind: avatar, key} or multipart `file`) -> 200
    {picture}, 400 {code, detail}; P3 `DELETE` -> 204. The PC route's rules (`_apply_picture`); writes 30/hour per
    member (`device_picture`), reads unthrottled as on the PC."""

    parser_classes = [JSONParser, MultiPartParser]
    throttle_scope = "device_picture"

    def get_throttles(self):  # type: ignore[no-untyped-def]
        return [] if self.request.method in ("GET", "HEAD", "OPTIONS") else [MemberScopedThrottle()]

    def get(self, request: Request) -> Response:
        return Response({"picture": pictures.picture_payload(self.session.member, request)})

    def put(self, request: Request) -> Response:
        return _apply_picture(request, self.session.member)

    def delete(self, request: Request) -> Response:
        pictures.clear(self.session.member)
        return Response(status=status.HTTP_204_NO_CONTENT)


# --- P6: Help (report a problem, ask a question, request a feature) --------------------------------------------------


def app_label(session: Any) -> str:
    """Where a member's message came from, in the Zinwe team's words (member-api P5/P6)."""
    return "Zinwe web" if (session.platform or "").lower() == "web" else "Zinwe app"


class MemberIssueView(MemberView):
    """
    P6 `POST /api/member/issues/` {description, kind?, page?, context?, screenshot_b64?} -> 201 {id}. The PC route's
    intake (`MemberIssueSerializer`; kind problem | question | idea, v1.6 HOME-01): the Zinwe team's Issues inbox,
    filed under the company, never shown to the owner, nobody emails the member. `context.app` / `app_version` /
    `platform` come from the session; no PC (`device` null). 10/hour per member (`member_issues`).
    """

    throttle_scope = "member_issues"

    def post(self, request: Request) -> Response:
        from z_auth.models import Issue

        serializer = MemberIssueSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        v = serializer.validated_data
        session = self.session
        label = app_label(session)
        context = {**v["context"], "app": label, "app_version": session.app_version, "platform": session.platform}
        issue = Issue(
            owner=session.owner, source=Issue.Source.MEMBER, kind=v["kind"], member=session.member, device=None,
            description=v["description"], page=v["page"] or label, context=context, contact_ok=False,
        )
        if v.get("screenshot_b64"):
            raw, ext = v["screenshot_b64"]
            issue.screenshot.save(f"screenshot{ext}", ContentFile(raw), save=False)
        issue.save()
        return Response({"id": issue.pk}, status=status.HTTP_201_CREATED)
