"""
BE-07 routes (contract `core.md` §6, member-api X5):

- `GET /api/app/version/?app=zinwe&platform=android&version=1.7.0` -- AllowAny, no credential (X5 `Pub`), throttled
  per IP (`app_version`), cacheable 60 s: `{app, platform, min_version, latest_version, update, store_url, message,
  tasks_lww}` (`tasks_lww`: tasks C37, always true on this server).
- `GET /api/admin/app-versions/` and `PUT /api/admin/app-versions/<app>/<platform>/` -- staff only (console lane),
  every change logged with who (`admin.app_version`).
"""
from __future__ import annotations

from typing import Any

from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import versions
from .models import AppVersionRule


def _iso(value: Any) -> str | None:
    return value.isoformat().replace("+00:00", "Z") if value is not None else None


class AppVersionQuerySerializer(serializers.Serializer):
    app = serializers.CharField(max_length=24)
    platform = serializers.CharField(max_length=16)
    version = serializers.CharField(max_length=32, required=False, allow_blank=True, default="")


class AppVersionView(APIView):
    """X5 `GET /api/app/version/`: never gated, open while consent is pending (core §4.5, §6)."""

    authentication_classes: list = []
    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "app_version"
    consent_exempt = True

    def get(self, request: Request) -> Response:
        query = AppVersionQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        app = query.validated_data["app"].strip().lower()
        platform = query.validated_data["platform"].strip().lower()
        rule = versions.rule_for(app, platform)
        response = Response({
            "app": app,
            "platform": platform,
            "min_version": rule.min_version if rule else "",
            "latest_version": rule.latest_version if rule else "",
            "update": versions.update_state(rule, query.validated_data["version"].strip()),
            "store_url": rule.store_url if rule else "",
            "message": rule.message if rule else "",
            # tasks C37 (DECISIONS L74(2)): this server applies a PC's `client_updated_at` on PATCH / POST
            # /api/tasks/ (last write wins; > 1 day ahead on PATCH = 400 clock_skew) and dates the PC's actions, file
            # add / remove and DELETE (`?client_updated_at=`) on the same clock (wave 9 findings 1/8/10), so the
            # Windows app may drop its legacy to-do PUT and go PATCH-only.
            "tasks_lww": True,
            # core C49 (v2.0 V8): a chat POST's `client_ref` is kept, and the same ref from the same sender within 10
            # minutes answers 200 with the line already made, so a phone may resend an unsent bubble safely.
            "chat_client_ref_dedupe": True,
        })
        response["Cache-Control"] = "public, max-age=60"
        return response


# --- staff (admin console) -------------------------------------------------------------------------------------------


def rule_json(row: AppVersionRule) -> dict[str, Any]:
    return {
        "app": row.app,
        "platform": row.platform,
        "min_version": row.min_version,
        "latest_version": row.latest_version,
        "store_url": row.store_url,
        "message": row.message,
        "updated_at": _iso(row.updated_at),
        "updated_by": row.updated_by.email if row.updated_by_id and row.updated_by else None,
    }


class RuleSerializer(serializers.Serializer):
    min_version = serializers.CharField(max_length=32, allow_blank=True, default="")
    latest_version = serializers.CharField(max_length=32, allow_blank=True, default="")
    store_url = serializers.URLField(max_length=300, allow_blank=True, default="")
    message = serializers.CharField(max_length=200, allow_blank=True, default="", trim_whitespace=True)

    def validate_min_version(self, value: str) -> str:
        value = value.strip()
        if value and not versions.is_version(value):
            raise serializers.ValidationError("Use up to 4 numbers with dots, like 1.7.2.")
        return value

    def validate_latest_version(self, value: str) -> str:
        value = value.strip()
        if value and not versions.is_version(value):
            raise serializers.ValidationError("Use up to 4 numbers with dots, like 1.8.0.")
        return value

    def validate_store_url(self, value: str) -> str:
        if value and not value.lower().startswith("https://"):
            raise serializers.ValidationError("Use an https:// link.")
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        low, high = versions.parse_version(attrs["min_version"]), versions.parse_version(attrs["latest_version"])
        if low is not None and high is not None and high < low:
            raise serializers.ValidationError({"latest_version": ["The latest version can't be below the minimum."]})
        return attrs


class StaffAppVersionsView(APIView):
    """`GET /api/admin/app-versions/`: every rule, plus the apps and platforms a rule may name."""

    permission_classes = [IsAdminUser]

    def get(self, request: Request) -> Response:
        rows = AppVersionRule.objects.select_related("updated_by").order_by("app", "platform")
        return Response({"results": [rule_json(r) for r in rows], "apps": list(versions.APPS),
                         "platforms": list(versions.PLATFORMS)})


class StaffAppVersionView(APIView):
    """`PUT /api/admin/app-versions/<app>/<platform>/`: create or replace one rule (staff only; logged)."""

    permission_classes = [IsAdminUser]

    def put(self, request: Request, app: str, platform: str) -> Response:
        from z_analytics.services import track

        app, platform = app.lower(), platform.lower()
        if app in versions.NEVER_GATED_APPS:
            return Response({"app": ["The Windows app updates through its releases, not a rule here."]},
                            status=status.HTTP_400_BAD_REQUEST)
        if app not in versions.APPS:
            return Response({"app": [f"Use one of: {', '.join(versions.APPS)}."]}, status=status.HTTP_400_BAD_REQUEST)
        if platform not in versions.PLATFORMS:
            return Response({"platform": [f"Use one of: {', '.join(versions.PLATFORMS)}."]},
                            status=status.HTTP_400_BAD_REQUEST)
        data = RuleSerializer(data=request.data if isinstance(request.data, dict) else {})
        data.is_valid(raise_exception=True)
        values = dict(data.validated_data)
        row, created = AppVersionRule.objects.update_or_create(
            app=app, platform=platform,
            defaults={**values, "updated_by": request.user, "updated_at": timezone.now()},
        )
        versions.clear_cache()
        track("admin.app_version", {"app": app, "platform": platform, **values, "created": created},
              actor_email=request.user.email)
        return Response(rule_json(row), status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)
