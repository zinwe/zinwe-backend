"""
v2.0 member routes (specs/v20.md V5, V6, V7; member-api §3 rows W1, W2, P4, P5, C11). All `M` (member-api §2.1): a
`Member` token only, the consent gate, a per-member throttle; the app version gate covers them (core §6).

- W1 `GET /api/member/work/today/` (throttle `member_work` 60/min): the Work tab (`WorkToday`, member-api §4.1).
- W2 `POST /api/member/work/ask/ {kind, reason?, note?}` (throttle `member_work_ask` 20/hour): 202 `{ask}`; 409
  `no_pc_online` / `not_working` / `ask_waiting`.
- P4 `GET /api/member/me/hours/`: the member's work hours (read only), as their PC gets them.
- P5 `POST /api/member/feedback/ {rating, message?}` (throttle `member_feedback`): 201 `{id}`, page "Zinwe app",
  "Zinwe web" or "Zinwe extension" (the session's platform).
- C11 `POST /api/member/chat/<id>/report/ {message_id?, note?}` (throttle `device_chat`, member-api §2.3): 201
  `{id, ok}` (z_chat `report`, as the PC's route).
"""
from __future__ import annotations

from django.http import Http404
from rest_framework import serializers, status
from rest_framework.request import Request
from rest_framework.response import Response

from z_auth import entitlements as plan
from z_devices import work_phone
from z_devices.models import WorkAsk

from .views import MemberView

# P5 `Feedback.page` by the session's platform (z_apps.services.PLATFORMS); anything else is the phone app.
FEEDBACK_PAGE = {"web": "Zinwe web", "chrome": "Zinwe extension"}


class WorkTodayView(MemberView):
    """W1: the member's own PC, day, log, phone asks, health items and critical alerts of their own PCs."""

    throttle_scope = "member_work"

    def get(self, request: Request) -> Response:
        member = self.session.member
        member.owner = self.session.owner
        return Response(work_phone.work_today(member))


class WorkAskSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=WorkAsk.Kind.values)
    reason = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")


class WorkAskView(MemberView):
    """W2 (Q-M3 A): the ask goes to the PC that owns today; the PC switches on its next heartbeat and logs it."""

    throttle_scope = "member_work_ask"

    def post(self, request: Request) -> Response:
        owner = self.session.owner
        if not plan.entitlements_for(owner).has(plan.WORK_TIME):
            raise plan.FeatureLocked(plan.WORK_TIME)
        data = WorkAskSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        member = self.session.member
        member.owner = owner
        try:
            row = work_phone.ask(member, data.validated_data["kind"], data.validated_data["reason"],
                                 data.validated_data["note"], session_id=self.session.pk)
        except work_phone.AskRefused as exc:
            return Response({"code": exc.code, "detail": exc.detail}, status=status.HTTP_409_CONFLICT)
        return Response({"ask": work_phone.ask_json(row)}, status=status.HTTP_202_ACCEPTED)


class HoursView(MemberView):
    """P4: `{days, start, end, late_grace_min, break_allowed_min, break_ok_over_min, tell_member_over, full_day_hours,
    working_today, holiday_today, leave_today}`, the same values the member's PC gets in `work_rules`."""

    def get(self, request: Request) -> Response:
        from django.utils import timezone

        from z_devices import work_rules
        from z_devices.models import Holiday, Leave
        from z_devices.work_time import work_zone

        owner = self.session.owner
        if not plan.entitlements_for(owner).has(plan.WORK_TIME):
            raise plan.FeatureLocked(plan.WORK_TIME)
        member = self.session.member
        member.owner = owner
        eff = work_rules.effective_for_member(owner, member)
        out = {f: work_rules._wire(eff[f]) for f in work_rules.WIRE_FIELDS}
        today = timezone.localdate(timezone.now(), work_zone(owner))
        holiday = Holiday.objects.filter(owner=owner, date=today).order_by("id").values_list("name", flat=True).first()
        leave = Leave.objects.filter(member=member, date=today, status=Leave.Status.APPROVED).order_by("-id").first()
        leave_today = None if leave is None else ("half" if leave.half else "full")
        out["working_today"] = eff["days"][today.weekday()] == "1" and holiday is None and leave_today != "full"
        out["holiday_today"] = holiday
        out["leave_today"] = leave_today
        return Response(out)


class FeedbackView(MemberView):
    """P5: the member's feedback on Zinwe, to the Zinwe team (admin app, Feedback); the owner doesn't see it."""

    throttle_scope = "member_feedback"

    def post(self, request: Request) -> Response:
        from z_auth.models import Feedback
        from z_devices.serializers import MemberFeedbackSerializer

        data = MemberFeedbackSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        session = self.session
        row = Feedback.objects.create(
            owner=session.owner, source=Feedback.Source.MEMBER, member=session.member, device=None,
            rating=data.validated_data["rating"], message=data.validated_data.get("message", ""),
            page=FEEDBACK_PAGE.get(session.platform, "Zinwe app"),
        )
        return Response({"id": row.pk}, status=status.HTTP_201_CREATED)


class ChatReportView(MemberView):
    """C11: a member reports a line (or the chat) to the owner; only that line goes to the owner."""

    throttle_scope = "device_chat"  # member-api §2.3: chat routes share the chat bucket (per member)

    def post(self, request: Request, conversation_id: int) -> Response:
        from z_chat import services as chat
        from z_chat.views import ReportInSerializer, _refused

        owner = self.session.owner
        if not plan.entitlements_for(owner).has(plan.TEAM_CHAT):
            raise plan.FeatureLocked(plan.TEAM_CHAT)
        member = self.session.member
        member.owner = owner
        found = chat.conversation_for_member(member, conversation_id)
        if found is None:
            raise Http404
        conv, row = found
        data = ReportInSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            report = chat.report(conv, row, member, data.validated_data["message_id"], data.validated_data["note"])
        except chat.ChatRefused as exc:
            return _refused(exc)
        return Response({"id": report.pk, "ok": True}, status=status.HTTP_201_CREATED)
