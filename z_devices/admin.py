from typing import Any

from django.contrib import admin, messages
from django.db.models import QuerySet
from django.http import HttpRequest

from .events import build_title
from .models import (
    Device,
    DeviceEvent,
    EnrollmentKey,
    Member,
    MemberTodo,
    Message,
    Policy,
    Holiday,
    Leave,
    PolicyOverride,
    Task,
    TaskActivity,
    TaskPerson,
    TaskStep,
    WorkSchedule,
    UsageMetric,
)


@admin.register(Member)
class MemberAdmin(admin.ModelAdmin):
    list_display = ("name", "email", "member_code", "owner", "is_active", "created_at")
    list_filter = ("is_active",)
    search_fields = ("name", "email", "member_code", "owner__email")
    raw_id_fields = ("owner",)
    readonly_fields = ("member_code", "created_at")

    def save_model(self, request: HttpRequest, obj: Member, form: Any, change: bool) -> None:
        """v1.7 BE-03 (core §4.4): staff edits go through z_apps.revoke like the owner's own actions. Switching the
        member off ends every session, PC and live socket of theirs (path 5); moving them to another company or
        changing their email signs out their phones and member web (`member_changed`), which belonged to the old
        company / address. A move to another company also unlinks the PCs enrolled in the old company (L53); an email
        change keeps them (a PC is not bound to the email)."""
        from django.db import transaction

        from z_apps import revoke
        from z_apps.models import MemberSession

        with transaction.atomic():
            old = None
            if change and obj.pk:
                old = Member.objects.filter(pk=obj.pk).values("owner_id", "email", "is_active").first()
            super().save_model(request, obj, form, change)
            if old is None:
                return
            if old["is_active"] and not obj.is_active:
                revoke.member(obj, MemberSession.RevokeReason.MEMBER_INACTIVE)
            elif old["owner_id"] != obj.owner_id or (old["email"] or "").lower() != (obj.email or "").lower():
                revoke.member_sessions(MemberSession.objects.filter(member=obj),
                                       MemberSession.RevokeReason.MEMBER_CHANGED)
                if old["owner_id"] != obj.owner_id:
                    # L53 (core C41): the PCs enrolled in the old company stop acting for the member who moved.
                    revoke.device_links(Device.objects.filter(member=obj).exclude(owner_id=obj.owner_id),
                                        MemberSession.RevokeReason.MEMBER_CHANGED)


@admin.register(EnrollmentKey)
class EnrollmentKeyAdmin(admin.ModelAdmin):
    list_display = ("key", "owner", "is_active", "created_at", "last_used_at", "revoked_at")
    list_filter = ("is_active",)
    search_fields = ("key", "owner__email")
    raw_id_fields = ("owner",)
    readonly_fields = ("created_at", "last_used_at", "revoked_at")


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    list_display = (
        "hostname", "owner", "member", "platform", "agent_version",
        "last_seen_at", "online", "is_revoked",
    )
    list_filter = ("platform", "is_revoked")
    search_fields = ("hostname", "machine_id", "owner__email", "member__email")
    raw_id_fields = ("owner", "enrollment_key", "member")
    readonly_fields = ("token_hash", "enrolled_at", "last_seen_at", "last_ip")
    actions = ["revoke"]

    @admin.display(boolean=True)
    def online(self, obj: Device) -> bool:
        return obj.is_online

    @admin.action(description="Revoke (device must re-enroll)")
    def revoke(self, request: HttpRequest, queryset: QuerySet) -> None:
        # v1.7 BE-03 (core §4.4 path 6): through z_apps.revoke, never a bare .update(), so live sockets close too.
        from z_apps import revoke

        updated = revoke.devices(queryset, "staff_revoked")
        self.message_user(request, f"{updated} device(s) revoked.", messages.SUCCESS)

    def save_model(self, request: HttpRequest, obj: Device, form: Any, change: bool) -> None:
        """v1.7 BE-03 (core §4.4 path 7b, X-01): staff changing a PC's member closes its socket, as a re-enrol does;
        ticking "is revoked" here revokes it like the action above."""
        from django.db import transaction

        from z_apps import revoke

        with transaction.atomic():
            if change and obj.pk:
                old = Device.objects.filter(pk=obj.pk).values("member_id", "token_hash", "is_revoked").first()
                if old and "member" in form.changed_data and old["member_id"] != obj.member_id:
                    revoke.device_reenrolled(obj, old["token_hash"], old_member_id=old["member_id"],
                                             reason="member_changed")
                if old and obj.is_revoked and not old["is_revoked"]:
                    obj.is_revoked = False  # revoke.devices() sets it, with the live control
                    super().save_model(request, obj, form, change)
                    revoke.devices(Device.objects.filter(pk=obj.pk), "staff_revoked")
                    obj.is_revoked = True
                    return
            super().save_model(request, obj, form, change)


@admin.register(Policy)
class PolicyAdmin(admin.ModelAdmin):
    list_display = ("owner", "usb_mode", "web_mode", "version", "updated_at")
    list_filter = ("usb_mode", "web_mode", "remote_software_blocking_enabled")
    search_fields = ("owner__email",)
    raw_id_fields = ("owner",)
    # Edit rules from the dashboard (PUT /api/devices/policy/) so the version bumps
    # and the change is tracked; admin is read-only for them.
    readonly_fields = (
        "owner", "version", "created_at", "updated_at",
        "usb_mode",
        "web_enabled", "web_mode", "web_categories", "web_custom_domains", "web_allow_domains", "web_upload_warn_bytes",
        "data_transfer_enabled", "data_transfer_usb_warn_bytes",
        "data_transfer_lan_warn_bytes", "data_transfer_email_warn_bytes",
        "data_transfer_include_details",
        "remote_software_enabled", "remote_software_blocking_enabled",
        "remote_software_blocked_tools", "remote_software_extra_tool_executables",
    )


@admin.register(Message)
class MessageAdmin(admin.ModelAdmin):
    list_display = ("created_at", "title", "severity", "member", "owner")
    list_filter = ("severity",)
    search_fields = ("title", "body", "member__name", "member__email", "owner__email")
    raw_id_fields = ("owner", "member")
    date_hierarchy = "created_at"
    list_select_related = ("member", "owner")
    # Messages are sent from the dashboard (POST .../message/) so the send is
    # tracked; admin is a read-only audit view.
    readonly_fields = ("owner", "member", "title", "body", "severity", "created_at")

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj=None) -> bool:  # type: ignore[no-untyped-def]
        return False


class TaskStepInline(admin.TabularInline):
    model = TaskStep
    extra = 0
    readonly_fields = ("title", "done", "position", "owner", "done_by", "done_at")
    can_delete = False


class TaskPersonInline(admin.TabularInline):
    model = TaskPerson
    extra = 0
    readonly_fields = ("member", "position", "seen_at", "started_at", "done_at", "flag", "flag_note")
    can_delete = False


class TaskActivityInline(admin.TabularInline):
    model = TaskActivity
    extra = 0
    readonly_fields = ("at", "by", "member", "action", "note")
    can_delete = False


@admin.register(Task)
class TaskAdmin(admin.ModelAdmin):
    """FR-20 tasks: a read-only audit view (owners and members change them from the dashboard and the PC)."""

    list_display = ("updated_at", "title", "status", "member", "owner")
    list_filter = ("status", "priority")
    search_fields = ("title", "member__name", "member__email", "owner__email")
    list_select_related = ("member", "owner")
    raw_id_fields = ("owner", "member", "message")
    inlines = [TaskPersonInline, TaskStepInline, TaskActivityInline]
    readonly_fields = (
        "owner", "member", "message", "title", "note", "due_at", "priority", "status", "help_note",
        "mode", "in_order", "repeat", "next_on", "repeat_of", "group", "cantdo_note", "reopen_note",
        "status_changed_at", "status_changed_by", "nudged_at", "created_at", "updated_at",
    )

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj=None) -> bool:  # type: ignore[no-untyped-def]
        return False


@admin.register(MemberTodo)
class MemberTodoAdmin(admin.ModelAdmin):
    """A member's own to-dos: a read-only audit view (only their Zinwe window changes them)."""

    list_display = ("updated_at", "title", "status", "deleted_at", "member", "owner")
    list_filter = ("status",)
    search_fields = ("title", "member__name", "member__email", "owner__email")
    list_select_related = ("member", "owner")
    raw_id_fields = ("owner", "member")
    readonly_fields = (
        "owner", "member", "client_id", "title", "due_date", "steps", "status", "done_at", "updated_at",
        "deleted_at", "created_at",
    )

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj=None) -> bool:  # type: ignore[no-untyped-def]
        return False


@admin.register(DeviceEvent)
class DeviceEventAdmin(admin.ModelAdmin):
    list_display = ("occurred_at", "title", "type", "severity", "device", "received_at")
    list_filter = ("severity", "type")
    search_fields = ("device__hostname", "device__owner__email", "type")
    raw_id_fields = ("device",)
    date_hierarchy = "occurred_at"
    list_select_related = ("device",)
    readonly_fields = (
        "device", "client_id", "type", "severity", "occurred_at", "received_at", "data",
    )

    @admin.display(description="Title")
    def title(self, obj: DeviceEvent) -> str:
        return build_title(obj.type, obj.data, obj.device.hostname)

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False  # events only come from agents


@admin.register(UsageMetric)
class UsageMetricAdmin(admin.ModelAdmin):
    list_display = ("bucket_start", "category", "key", "count", "bytes", "seconds", "device")
    list_filter = ("category",)
    search_fields = ("device__hostname", "device__owner__email", "category", "key")
    raw_id_fields = ("device",)
    date_hierarchy = "bucket_start"
    list_select_related = ("device",)
    # Metrics only come from agents (POST metrics/upload/); admin is a read-only view.
    readonly_fields = ("device", "bucket_start", "category", "key", "count", "bytes", "seconds")

    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj=None) -> bool:  # type: ignore[no-untyped-def]
        return False


# --- v1.4 rules ------------------------------------------------------------------------


@admin.register(WorkSchedule)
class WorkScheduleAdmin(admin.ModelAdmin):
    list_display = ("owner", "scope_kind", "scope_key", "days", "start", "end", "break_allowed_min", "updated_at")
    list_filter = ("scope_kind",)
    search_fields = ("owner__email",)
    raw_id_fields = ("owner",)


@admin.register(Holiday)
class HolidayAdmin(admin.ModelAdmin):
    list_display = ("owner", "date", "name")
    search_fields = ("owner__email", "name")
    raw_id_fields = ("owner",)


@admin.register(Leave)
class LeaveAdmin(admin.ModelAdmin):
    list_display = ("member", "date", "half", "status", "owner", "created_at")
    list_filter = ("status", "half")
    search_fields = ("member__name", "member__email", "owner__email")
    raw_id_fields = ("owner", "member")


@admin.register(PolicyOverride)
class PolicyOverrideAdmin(admin.ModelAdmin):
    list_display = ("owner", "scope_kind", "scope_key", "updated_at")
    list_filter = ("scope_kind",)
    search_fields = ("owner__email",)
    raw_id_fields = ("owner",)
