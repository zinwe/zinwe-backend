"""Django admin: member sessions and app access, read only (staff see `signed_in_via`, core §4.1.1).

Revoking goes through `z_apps/revoke.py` (K2, core §4.4), never a bare edit here, so these pages are read only.
"""
from __future__ import annotations

from typing import Any

from django.contrib import admin

from .models import AppVersionRule, MemberAppAccess, MemberSession, PushDevice


class _ReadOnly(admin.ModelAdmin):
    def has_add_permission(self, request: Any) -> bool:
        return False

    def has_change_permission(self, request: Any, obj: Any = None) -> bool:
        return False

    def has_delete_permission(self, request: Any, obj: Any = None) -> bool:
        return False


@admin.register(MemberSession)
class MemberSessionAdmin(_ReadOnly):
    list_display = ("member", "owner", "app", "platform", "device_name", "app_version", "signed_in_via",
                    "last_used_at", "revoked_at", "revoke_reason")
    list_filter = ("app", "platform", "signed_in_via", "revoke_reason")
    search_fields = ("member__email", "member__name", "owner__email", "device_name", "install_id")
    raw_id_fields = ("member", "owner")
    # The token hash never leaves the database.
    exclude = ("token_hash",)


@admin.register(MemberAppAccess)
class MemberAppAccessAdmin(_ReadOnly):
    list_display = ("member", "enabled", "changed_at", "changed_by")
    list_filter = ("enabled",)
    search_fields = ("member__email", "member__name")
    raw_id_fields = ("member", "changed_by")


@admin.register(AppVersionRule)
class AppVersionRuleAdmin(_ReadOnly):
    """Edited in the admin console (`PUT /api/admin/app-versions/<app>/<platform>/`, logged), shown here only."""

    list_display = ("app", "platform", "min_version", "latest_version", "updated_at", "updated_by")
    list_filter = ("app", "platform")


@admin.register(PushDevice)
class PushDeviceAdmin(_ReadOnly):
    """Phone push installs (core §5.1). The Firebase token is a secret address: never shown."""

    list_display = ("subject", "app", "platform", "app_version", "owner", "updated_at", "last_success_at")
    list_filter = ("app", "platform")
    search_fields = ("subject", "install_id", "owner__email")
    raw_id_fields = ("owner", "member", "session", "user")
    exclude = ("fcm_token",)
