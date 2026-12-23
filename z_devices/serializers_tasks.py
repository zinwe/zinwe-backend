"""
BE-02 / TASK-04 (v1.7, be-tasks D3): request and answer shapes of `/api/tasks/` (contract tasks 5, 6.5, 7; C31).

The serializers only check types and sizes; the rules (who may do what, limits with their plain sentences, `client_id`,
`source`) live in `task_service`, so the legacy views and these views refuse the same things the same way.
"""
from __future__ import annotations

from typing import Any

from rest_framework import serializers

from .models import Task, TaskRemoval
from .serializers import TaskSerializer, _iso, _validate_step_items

OWNER_ACTIONS = ["approve", "reopen", "cancel", "restore", "nudge", "reply", "reassign", "move_due"]
MEMBER_ACTIONS = ["seen", "accept", "start", "tick", "untick", "help", "cantdo", "finish", "done", "note"]


class TaskV2Serializer(TaskSerializer):
    """
    Task JSON v2 (contract 5): today's Task (every old field, same meaning) + kind, visibility, due, created_by,
    created_by_member_id, created_via, source, client_id, deleted (+ deleted_at, the tombstone's time, L20).
    Context: `request`, `viewer_member_id` (a PC's or a member session's member; None = the owner): it drives `me`,
    `chat.unread` and `my_undo`. Never the pre-1.4 "cantdo as help" mapping (no `device` in the context).
    """

    kind = serializers.CharField(read_only=True)
    visibility = serializers.CharField(read_only=True)
    due = serializers.SerializerMethodField()
    created_by = serializers.CharField(read_only=True)
    created_by_member_id = serializers.IntegerField(read_only=True, allow_null=True)
    created_via = serializers.CharField(read_only=True)
    source = serializers.SerializerMethodField()
    client_id = serializers.CharField(read_only=True, allow_null=True)
    deleted = serializers.SerializerMethodField()
    deleted_at = serializers.DateTimeField(read_only=True, allow_null=True)
    # D5 (contract 5, 6.6): the task's files, FileJSON + who added them, routes per caller (R4, member-api 2.4).
    attachments = serializers.SerializerMethodField()

    def to_representation(self, instance: Any) -> dict[str, Any]:
        data = super().to_representation(instance)
        viewer = self.context.get("viewer_member_id")
        if viewer is not None:
            from .work_tasks import me_block

            data["me"] = me_block(instance, viewer)
        boards = self.context.get("boards")
        if boards is not None:  # D6: only with view=day (contract 5), for the caller
            data["board"] = boards.get(instance.pk)
        return data

    def get_attachments(self, obj: Task) -> list[dict[str, Any]]:
        if getattr(obj, "_files", None) is None:
            attachment_summaries([obj])
        route = self.context.get("file_route") or file_route(self.context.get("request"),
                                                             self.context.get("viewer_member_id"))
        return [attachment_json(f, self.context.get("request"), route, self.context.get("viewer_member_id"))
                for f in obj._files]  # type: ignore[attr-defined]

    def get_due(self, obj: Task) -> dict[str, str | None] | None:
        from .task_service import due_json

        return due_json(obj)

    def get_source(self, obj: Task) -> dict[str, Any] | None:
        from .task_service import source_json

        return source_json(obj)

    def get_deleted(self, obj: Task) -> bool:
        return obj.deleted_at is not None


def v2_context(request: Any, viewer_member_id: int | None, tasks: list[Task],
               boards: dict[int, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Serializer context; loads the tasks' chat summaries for this viewer in two queries and their files in one.
    `boards` (D6, view=day): {task_id: board} for the caller."""
    from .work_tasks import chat_summaries

    if tasks:
        chat_summaries(list(tasks), viewer_member_id)
        attachment_summaries(list(tasks))
    context = {"request": request, "device": None, "viewer_member_id": viewer_member_id}
    if boards is not None:
        context["boards"] = boards
    return context


def attachment_summaries(tasks: list[Task]) -> None:
    """Sets `task._files` = its ChatFile rows (oldest added first), for every task in one query."""
    from z_chat.models import ChatFile

    by_task: dict[int, list[Any]] = {t.pk: [] for t in tasks}
    if by_task:
        for f in (ChatFile.objects.filter(task_id__in=list(by_task)).select_related("owner", "by_member")
                  .order_by("attached_at", "created_at")):
            by_task[f.task_id].append(f)
    for t in tasks:
        t._files = by_task.get(t.pk, [])  # type: ignore[attr-defined]


def file_route(request: Any, viewer_member_id: int | None) -> str:
    """Which file routes this caller uses (member-api 2.4, R4): the owner's, a PC's (`Device`) or a member session's."""
    if request is not None:
        from z_apps.actor import actor

        try:
            return {"owner": "owner", "device": "device", "member": "member"}[actor(request).kind]
        except Exception:  # noqa: BLE001 -- a stand-in request the actor rule doesn't know: decide by the viewer
            pass
    return "owner" if viewer_member_id is None else "device"


def attachment_json(f: Any, request: Any, route: str, viewer_member_id: int | None) -> dict[str, Any]:
    """FileJSON (`z_chat.files.file_json`) + `added_by` (owner / member), `by_member_id` and `added_at`."""
    from z_chat import files

    data = files.file_json(f, request, route=route, viewer_member_id=viewer_member_id)
    data.update(added_by=f.task_added_by or ("owner" if f.by_member_id is None else "member"),
                by_member_id=f.by_member_id, added_at=_iso(f.attached_at))
    return data


def removal_json(row: TaskRemoval) -> dict[str, Any]:
    """
    A removal tombstone (L22 b): the task left this caller's set without a delete. Same `id` as the task. Shape frozen
    by tasks C33 (DECISIONS L46): `{id, rev, kind, removed: true, reason, updated_at}`, `reason` in the 8 `task.removed`
    words (deleted / unassigned / taken). No `deleted` key: that stays the personal-task delete flag of the Task JSON.
    """
    return {"id": row.task_id, "rev": row.rev, "kind": row.kind, "removed": True, "reason": row.reason,
            "updated_at": _iso(row.at)}


class DueSerializer(serializers.Serializer):
    date = serializers.DateField()
    time = serializers.TimeField(required=False, allow_null=True, default=None)


class WhoSerializer(serializers.Serializer):
    member_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, default=list,
                                       max_length=50)
    group_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    me = serializers.BooleanField(required=False, default=False)


class SourceField(serializers.JSONField):
    """`source` = {kind, id?, url?} (contract 6.5); `task_service._check_source` checks the line can be seen."""

    def to_internal_value(self, data: Any) -> Any:
        value = super().to_internal_value(data)
        if value is None:
            return None
        if not isinstance(value, dict) or not isinstance(value.get("kind"), str):
            raise serializers.ValidationError("Send the source as {kind, id, url}.")
        line_id = value.get("id")
        if line_id is not None and (not isinstance(line_id, int) or isinstance(line_id, bool)):
            raise serializers.ValidationError("The source id is a number.")
        if value.get("url") is not None and not isinstance(value["url"], str):
            raise serializers.ValidationError("The source url is text.")
        return value


class TaskListQuery(serializers.Serializer):
    """GET /api/tasks/ (contract 7)."""

    scope = serializers.ChoiceField(choices=["all", "assigned", "personal"], required=False, default="all")
    status = serializers.ChoiceField(choices=["open", "done", "all"], required=False, default="open")
    member = serializers.IntegerField(min_value=1, required=False, default=None)
    group = serializers.IntegerField(min_value=1, required=False, default=None)
    order = serializers.ChoiceField(choices=["newest", "due", "updated"], required=False, default="newest")
    view = serializers.ChoiceField(choices=["list", "day"], required=False, default="list")
    changed_since = serializers.DateTimeField(required=False, default=None)
    cursor = serializers.CharField(required=False, allow_blank=True, max_length=2000, default="")
    limit = serializers.IntegerField(min_value=1, required=False, default=100)



class TaskCreateV2Serializer(serializers.Serializer):
    """POST /api/tasks/ -- the one add-task sheet (contract 6.5)."""

    title = serializers.CharField(max_length=400, allow_blank=True, trim_whitespace=True)
    who = WhoSerializer(required=False, allow_null=True, default=None)
    note = serializers.CharField(max_length=4000, required=False, allow_blank=True, default="")
    due = DueSerializer(required=False, allow_null=True, default=None)
    priority = serializers.ChoiceField(choices=Task.Priority.choices, required=False, default=Task.Priority.NORMAL)
    checklist = serializers.ListField(child=serializers.JSONField(), required=False, allow_null=True, default=list,
                                      max_length=50)
    attachment_ids = serializers.ListField(child=serializers.CharField(max_length=64), required=False, default=list,
                                           max_length=20)
    # v1.8 (spec v18 §3.8, tasks C36): ready Drive files the caller may already open, attached as copies.
    attachment_refs = serializers.ListField(child=serializers.CharField(max_length=64), required=False, default=list,
                                            max_length=20)
    mode = serializers.ChoiceField(choices=Task.Mode.choices, required=False, allow_null=True, allow_blank=True,
                                   default=None)
    in_order = serializers.BooleanField(required=False, default=False)
    repeat = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=16, default="")
    post_in_group = serializers.BooleanField(required=False, default=True)
    source = SourceField(required=False, allow_null=True, default=None)
    created_via = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=16,
                                        default=None)
    client_id = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=64,
                                      default=None)
    # tasks C37 (DECISIONS L74(2)): a PC's own clock for its personal task (last write wins, as the legacy PUT). Read
    # for a Device caller only; an owner or member session sending it changes nothing.
    client_updated_at = serializers.DateTimeField(required=False, allow_null=True, default=None)

    def validate_checklist(self, value: list[Any] | None) -> list[Any]:
        return _validate_step_items(value or [], allow_done=False)


class TaskEditV2Serializer(serializers.Serializer):
    """PATCH /api/tasks/<id>/ -- any of these (contract 7); `if_rev` -> 409 conflict when it isn't the task's rev."""

    title = serializers.CharField(max_length=400, allow_blank=True, trim_whitespace=True, required=False)
    note = serializers.CharField(max_length=4000, allow_blank=True, required=False)
    due = DueSerializer(required=False, allow_null=True)
    priority = serializers.ChoiceField(choices=Task.Priority.choices, required=False)
    checklist = serializers.ListField(child=serializers.JSONField(), required=False, max_length=50)
    repeat = serializers.CharField(required=False, allow_blank=True, allow_null=True, max_length=16)
    in_order = serializers.BooleanField(required=False)
    mode = serializers.ChoiceField(choices=Task.Mode.choices, required=False, allow_blank=True)
    if_rev = serializers.IntegerField(min_value=1, required=False)
    client_updated_at = serializers.DateTimeField(required=False, allow_null=True)  # tasks C37, Device callers only

    def validate_checklist(self, value: list[Any]) -> list[Any]:
        return _validate_step_items(value, allow_done=True)


class TaskPlaceSerializer(serializers.Serializer):
    """PUT /api/tasks/<id>/place/ (contract 6.3, 7): the lane and the tile to put it after (null = first)."""

    lane = serializers.ChoiceField(choices=["today", "next", "done"])
    after_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    client_updated_at = serializers.DateTimeField(required=False, allow_null=True, default=None)  # C38, PCs only


class TaskAttachSerializer(serializers.Serializer):
    """POST /api/tasks/<id>/attachments/ (contract 6.6): a file the caller registered and hasn't attached yet, or
    (v1.8, spec v18 §3.8) `file_ref`: a ready Drive file the caller may already open (a copy row goes on the task).
    Exactly one of the two."""

    file_id = serializers.CharField(max_length=64, required=False)
    file_ref = serializers.CharField(max_length=64, required=False)
    client_updated_at = serializers.DateTimeField(required=False, allow_null=True, default=None)  # C37, PCs only

    def validate(self, attrs: dict) -> dict:
        if bool(attrs.get("file_id")) == bool(attrs.get("file_ref")):
            if attrs.get("file_id"):
                raise serializers.ValidationError({"file_ref": ["Send file_id or file_ref, not both."]})
            raise serializers.ValidationError({"file_id": ["This field is required."]})
        return attrs


class TaskActionV2Serializer(serializers.Serializer):
    """POST /api/tasks/<id>/action/ (contract 7): the service decides which actions the caller may use."""

    action = serializers.ChoiceField(choices=OWNER_ACTIONS + MEMBER_ACTIONS + ["undo"])
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")
    step_id = serializers.IntegerField(required=False, allow_null=True, default=None)
    step_done = serializers.BooleanField(required=False, allow_null=True, default=None)
    member_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    from_member_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    due = DueSerializer(required=False, allow_null=True, default=None)
    undo_of = serializers.IntegerField(required=False, allow_null=True, default=None)
    # tasks C37 (wave 9 findings 1/8): a PC's own clock for an action on its personal task, so the PC's later PATCH is
    # compared on one clock. It dates the action only (never refuses it). Owner and member sessions: ignored.
    client_updated_at = serializers.DateTimeField(required=False, allow_null=True, default=None)
