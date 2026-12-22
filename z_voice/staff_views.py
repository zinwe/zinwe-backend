"""
Staff AI voice API (v1.9 BD10, BE-09; specs/v19.md §11). Staff only (`IsAdminUser`, under `/api/admin/`, so the auth
sweep's staff rules cover it). Numbers only: there is no route here, or anywhere, for audio, transcripts, notes or
Secret cards.

- `GET /api/admin/ai-voice/?month=2026-12` -> `{"month", "results": [{owner_id, company, plan, limit_s, extra_s,
  used_s, calls, failed, extra_note}]}`, the companies with AI voice use or extra minutes that month, most used first.
- `PUT /api/admin/ai-voice/<owner_id>/extra/` `{"month": "2026-12", "extra_minutes": 60, "note": "Launch week"}` -> the
  row; logged with who (`admin.ai_voice_extra`, like the app version rules).
- `GET /api/admin/ai-voice/health/` -> `{provider, configured, model_set, enabled, calls_today, failed_today,
  last_error_code}`; never a key, a path or a file's content.
"""
from __future__ import annotations

import re
from datetime import date, datetime, time
from typing import Any

from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.permissions import IsAdminUser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from z_auth.entitlements import Entitlements, entitlements_for, entitlements_for_many
from z_auth.models import User

from . import ledger, providers
from .models import AiUsageEvent, AiUsageMonth

MONTH = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
MAX_ROWS = 500


def parse_month(value: str) -> date | None:
    match = MONTH.match((value or "").strip())
    return date(int(match.group(1)), int(match.group(2)), 1) if match else None


def row_json(owner: User, month: date, row: AiUsageMonth | None, counts: dict[str, int] | None,
             ent: Entitlements | None = None) -> dict[str, Any]:
    from z_apps.services import company_name

    ent = ent or entitlements_for(owner)
    extra = row.extra_s if row is not None else 0
    return {
        "owner_id": owner.pk,
        "company": company_name(owner),
        "plan": ent.plan.code if ent.plan else "",
        "limit_s": ent.ai_voice_seconds + extra,
        "extra_s": extra,
        "used_s": row.used_s if row is not None else 0,
        "calls": (counts or {}).get("calls", 0),
        "failed": (counts or {}).get("failed", 0),
        "extra_note": row.extra_note if row is not None else "",
    }


class StaffAiVoiceView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request: Request) -> Response:
        raw = request.query_params.get("month", "")
        month = parse_month(raw) if raw else ledger.month_of(request.user)
        if month is None:
            return Response({"month": ["Use a month like 2026-12."]}, status=status.HTTP_400_BAD_REQUEST)
        counts = ledger.month_counts(month)
        rows = {r.owner_id: r for r in AiUsageMonth.objects.filter(month=month)}

        def order(owner_id: int) -> tuple[int, int, int]:
            row = rows.get(owner_id)
            return (-(row.used_s if row is not None else 0), -counts.get(owner_id, {}).get("calls", 0), owner_id)

        # Cut to MAX_ROWS before building any row, then plans in one go (wave 9 finding 7): a fixed number of queries
        # however many companies used AI voice, not ~3 per company.
        owner_ids = sorted(set(rows) | set(counts), key=order)[:MAX_ROWS]
        owners = {o.pk: o for o in User.objects.filter(pk__in=owner_ids).select_related("owned_company")}
        plans = entitlements_for_many([owners[i] for i in owner_ids if i in owners])
        results = [row_json(owners[i], month, rows.get(i), counts.get(i), plans[i]) for i in owner_ids if i in owners]
        return Response({"month": f"{month:%Y-%m}", "results": results})


class ExtraSerializer(serializers.Serializer):
    month = serializers.CharField(max_length=7)
    extra_minutes = serializers.IntegerField(min_value=0, max_value=100000)
    note = serializers.CharField(max_length=200, allow_blank=True, required=False, default="", trim_whitespace=True)

    def validate_month(self, value: str) -> date:
        month = parse_month(value)
        if month is None:
            raise serializers.ValidationError("Use a month like 2026-12.")
        return month


class StaffAiVoiceExtraView(APIView):
    permission_classes = [IsAdminUser]

    def put(self, request: Request, owner_id: int) -> Response:
        from z_analytics.services import track

        owner = get_object_or_404(User, pk=owner_id)
        data = ExtraSerializer(data=request.data if isinstance(request.data, dict) else {})
        data.is_valid(raise_exception=True)
        month: date = data.validated_data["month"]
        if month < ledger.month_of(owner):
            return Response({"month": ["That month is over. Pick this month or a later one."]},
                            status=status.HTTP_400_BAD_REQUEST)
        minutes, note = data.validated_data["extra_minutes"], data.validated_data["note"]
        now = timezone.now()
        with transaction.atomic():
            row = ledger._locked_row(owner, month)
            row.extra_s, row.extra_note, row.extra_by, row.extra_at, row.updated_at = (
                minutes * 60, note, request.user, now, now)
            row.save(update_fields=["extra_s", "extra_note", "extra_by", "extra_at", "updated_at"])
        track("admin.ai_voice_extra", {"owner_id": owner.pk, "month": f"{month:%Y-%m}", "extra_minutes": minutes,
                                       "note": note}, actor_email=request.user.email, ref=owner)
        counts = ledger.month_counts(month).get(owner.pk)
        return Response(row_json(owner, month, row, counts))


class StaffAiVoiceHealthView(APIView):
    permission_classes = [IsAdminUser]

    def get(self, request: Request) -> Response:
        state = providers.status()
        start = timezone.make_aware(datetime.combine(timezone.localdate(), time.min))
        today = AiUsageEvent.objects.filter(created_at__gte=start).exclude(status=AiUsageEvent.Status.REFUSED)
        last = (AiUsageEvent.objects.filter(status=AiUsageEvent.Status.FAILED).exclude(error="")
                .order_by("-created_at", "-id").values_list("error", flat=True).first())
        return Response({
            "provider": state.provider,
            "configured": state.configured,
            "model_set": state.model_set,
            "enabled": bool(getattr(settings, "ZINWE_AI_VOICE_ENABLED", False)),
            "calls_today": today.count(),
            "failed_today": today.filter(status=AiUsageEvent.Status.FAILED).count(),
            "last_error_code": last or "",
        })
