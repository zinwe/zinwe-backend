"""Django admin: the per-company live switch (staff) and a read-only outbox view (never the payload)."""
from __future__ import annotations

from typing import Any

from django.contrib import admin

from .models import LiveEvent, LiveSwitch


@admin.register(LiveSwitch)
class LiveSwitchAdmin(admin.ModelAdmin):
    list_display = ("owner", "mode", "changed_at", "changed_by")
    list_filter = ("mode",)
    search_fields = ("owner__email",)
    raw_id_fields = ("owner",)
    readonly_fields = ("changed_at", "changed_by")

    def save_model(self, request: Any, obj: LiveSwitch, form: Any, change: bool) -> None:
        """Through `switch.set_mode`, so turning a company off closes its sockets (`live.off`, core §7.1)."""
        from . import switch

        switch.set_mode(obj.owner, obj.mode, by=request.user)


@admin.register(LiveEvent)
class LiveEventAdmin(admin.ModelAdmin):
    list_display = ("id", "type", "recipient", "owner", "ref", "fetch", "created_at")
    list_filter = ("type", "fetch")
    search_fields = ("recipient", "ref", "owner__email")
    # The payload can hold message text: never shown to staff.
    exclude = ("data",)

    def has_add_permission(self, request: Any) -> bool:
        return False

    def has_change_permission(self, request: Any, obj: Any = None) -> bool:
        return False
