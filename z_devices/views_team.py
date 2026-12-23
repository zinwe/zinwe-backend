"""
v2.0 Business app owner routes (specs/v20.md V3, V4). Auth `O`: the owner's DRF `Token` only (never a session cookie,
a PC or member token, or a staff account), like `GET /api/owner/today/`; throttle `owner_team` per owner account.

- `GET /api/devices/approvals/` (V3)
- `GET /api/devices/members/<id>/day/?date=YYYY-MM-DD` (V4)
- `GET /api/devices/activity/?member=&kinds=&before=&limit=` (V4)
"""
from __future__ import annotations

from typing import Any

from django.http import Http404
from rest_framework import serializers, status
from rest_framework.authentication import TokenAuthentication
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import team_day
from .authentication import IsOwner
from .models import Member


class IsCompanyOwner(IsOwner):
    """A real owner account on a `Token` that is not a staff account (z_apps.views_today.IsCompanyOwner)."""

    def has_permission(self, request: Request, view: Any) -> bool:
        return super().has_permission(request, view) and not request.user.is_staff


class _OwnerTeamView(APIView):
    authentication_classes = [TokenAuthentication]
    permission_classes = [IsCompanyOwner]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "owner_team"


def _bad(exc: team_day.BadQuery) -> Response:
    return Response({exc.field: [exc.message]}, status=status.HTTP_400_BAD_REQUEST)


class ApprovalsView(_OwnerTeamView):
    """V3: `{server_time, pending: [...], answered_today: [...]}`."""

    def get(self, request: Request) -> Response:
        return Response(team_day.approvals(request.user, request))


class DayQuerySerializer(serializers.Serializer):
    date = serializers.DateField(required=False, default=None, allow_null=True)


class MemberDayView(_OwnerTeamView):
    """V4: one member's day (numbers, bar, timeline). Another owner's member -> 404."""

    def get(self, request: Request, member_id: int) -> Response:
        member = Member.objects.filter(owner=request.user, pk=member_id).first()
        if member is None:
            raise Http404
        query = DayQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        try:
            return Response(team_day.member_day(request.user, member, query.validated_data["date"], request))
        except team_day.BadQuery as exc:
            return _bad(exc)


class ActivityQuerySerializer(serializers.Serializer):
    member = serializers.IntegerField(min_value=1, required=False, default=None)
    kinds = serializers.CharField(max_length=60, required=False, allow_blank=True, default="")
    before = serializers.CharField(max_length=200, required=False, allow_blank=True, default="")
    limit = serializers.IntegerField(min_value=1, max_value=team_day.ACTIVITY_MAX, required=False,
                                     default=team_day.ACTIVITY_DEFAULT)

    def validate_kinds(self, value: str) -> list[str] | None:
        if not value.strip():
            return None
        kinds = [k.strip() for k in value.split(",") if k.strip()]
        bad = [k for k in kinds if k not in team_day.KINDS]
        if bad:
            raise serializers.ValidationError(f"Use one or more of {', '.join(team_day.KINDS)}.")
        return kinds


class ActivityView(_OwnerTeamView):
    """V4: `{results, next_before, server_time}`, newest first."""

    def get(self, request: Request) -> Response:
        query = ActivityQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        data = query.validated_data
        if data["member"] is not None and not Member.objects.filter(owner=request.user, pk=data["member"]).exists():
            raise Http404
        try:
            return Response(team_day.activity(request.user, member_id=data["member"], kinds=data["kinds"],
                                              before=data["before"] or None, limit=data["limit"]))
        except team_day.BadQuery as exc:
            return _bad(exc)
