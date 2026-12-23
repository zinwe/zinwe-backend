"""
BE-02 / TASK-04 (v1.7, be-tasks D3): `/api/tasks/` (contract tasks 2, 5, 6.4, 6.5, 7; C31 = DECISIONS L17-L22).

Auth T·D·M (member-api 2.1, R3): owner `Token`, `Device` (a PC with a member), `Member` session. No session cookies.
Permission `IsOwner | IsMemberActor` plus `ConsentGate` (core 4.5: a member session that hasn't accepted the current
notice gets 403 consent_required); every view branches on `z_apps.actor.actor(request).kind` with one arm per kind and
nothing else (the actor rule, member-api 2.2). Throttle `device_tasks`: per PC for a `Device`, per member for a
`Member` session, none for the owner.

Thin layer: the task service (`task_service`) decides who may see and do what; these views parse, call it and map its
exceptions to the contract's answers:
- TaskRefused -> 400 {"<field>": ["Plain sentence."]}
- TaskForbidden -> 403 {"detail"} (+ "code", e.g. assign_not_allowed, files_need_pc)
- TaskNotFound -> 404 {"detail"} (a task the caller can't see answers exactly like a wrong id)
- TaskConflict (if_rev) and UndoRefused -> 409 {"code", "detail", "task"}

Every call needs the account's plan module `team_chat`: the owner gets 403 (FeatureLocked); a PC or a member session
gets an empty list on `GET /api/tasks/` (as the legacy device list does) and the same FeatureLocked 403 elsewhere.

Also (be-tasks D5-D7): attachments (`POST …/attachments/`, `DELETE …/attachments/<file_id>/`, `attachment_ids` on
create; a member session gets 403 files_need_pc on adding, R4), the day board (`view=day`, `PUT …/place/`) and the live
events, which the task service writes in each write's own transaction.
"""
from __future__ import annotations

from typing import Any

from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from z_apps.actor import actor
from z_apps.authentication import IsMemberActor, MemberScopedThrottle, MemberTokenAuthentication
from z_apps.consent import ConsentGate
from z_auth import entitlements as plan

from . import task_service, work_tasks
from .authentication import DeviceScopedThrottle, DeviceTokenAuthentication, IsOwner
from .models import Task
from .serializers_tasks import (
    TaskActionV2Serializer,
    TaskAttachSerializer,
    TaskCreateV2Serializer,
    TaskEditV2Serializer,
    TaskListQuery,
    TaskPlaceSerializer,
    TaskV2Serializer,
    removal_json,
    v2_context,
)
from z_chat.files import FileBindError

from .task_service import Actor, TaskConflict, TaskForbidden, TaskNotFound
from .task_undo import UndoRefused
from .work_tasks import TaskRefused

NOT_FOUND = {"detail": "Not found."}
FILES_NEED_PC = {"code": "files_need_pc", "detail": "Add files from the Zinwe app on your PC."}


def _member_without_drive(request: Request, caller: Actor) -> bool:
    """R4 as amended for v1.8 (core C47 A4, tasks C36): a member session attaches files only while the company's
    Google Drive is connected (each file was registered for Drive; `files.bind` checks it at attach)."""
    if actor(request).kind != "member":
        return False
    from z_drive.status import is_connected

    return not is_connected(caller.owner.pk)


def _bind_refused(exc: Any) -> Response:
    """v1.8 attach rules (z_chat.files.bind): 400 wrong_target, 409 upload_not_done, as `{code, detail}`."""
    return Response(exc.body(), status=exc.http_status())


def session_via(session: Any) -> str:
    """DECISIONS L19: a member session's default `created_via` from its app kind (phone app / member web)."""
    if (getattr(session, "app", "") or "") == "extension":
        return Task.Via.EXTENSION
    if (getattr(session, "platform", "") or "") == "web":
        return Task.Via.MEMBER_WEB
    return Task.Via.MEMBER_APP


def service_actor(request: Request) -> Actor:
    """The task service's caller, one explicit arm per token kind (member-api 2.2 rule 1)."""
    who = actor(request)
    if who.kind == "owner":
        return Actor.for_owner(who.owner)
    if who.kind == "device":
        if who.device is None or who.member is None:  # IsMemberActor refuses a PC without a member already
            raise PermissionDenied("This PC isn't linked to a member.")
        return Actor.for_device(who.device)
    if who.kind == "member" and who.member is not None:
        return Actor.for_member(who.member, via=session_via(who.session))
    raise PermissionDenied("Unknown caller.")


def _feature_on(caller: Actor) -> bool:
    return plan.entitlements_for(caller.owner).has(plan.TEAM_CHAT)


def _require_feature(caller: Actor) -> None:
    """
    403 FeatureLocked when the account's plan has no team tasks, for every caller (the owner as the legacy task
    views, a PC or member session as the device chat routes, `z_chat/views.py` `_DeviceView.conv`): one body with
    the plan code and `module`, so a member client can tell a plan lock from any other 403 (contract 7, X-21).
    """
    plan.require(caller.owner, plan.TEAM_CHAT)


def task_json(request: Request, caller: Actor, task: Task) -> dict[str, Any]:
    return TaskV2Serializer(task, context=v2_context(request, caller.member_id, [task])).data


def _refused(exc: TaskRefused) -> Response:
    return Response({exc.field: [exc.message]}, status=status.HTTP_400_BAD_REQUEST)


def _clock_skew(exc: TaskRefused) -> Response:
    """tasks C37 (wave 9 finding 10): a PC clock more than a day ahead; `server_time` lets the client see how far."""
    from django.utils import timezone

    return Response({exc.field: [exc.message], "code": "clock_skew", "server_time": timezone.now().isoformat()},
                    status=status.HTTP_400_BAD_REQUEST)


def _query_clock(request: Request) -> tuple[Any, Response | None]:
    """`?client_updated_at=` on a DELETE (tasks C37: a PC's clock; a DELETE carries no body). Absent = None."""
    from rest_framework import serializers

    raw = request.query_params.get("client_updated_at")
    if raw in (None, ""):
        return None, None
    try:
        return serializers.DateTimeField().to_internal_value(raw), None
    except serializers.ValidationError as exc:
        return None, Response({"client_updated_at": exc.detail}, status=status.HTTP_400_BAD_REQUEST)


def _forbidden(exc: TaskForbidden) -> Response:
    body = {"detail": exc.detail}
    if exc.code:
        body["code"] = exc.code
    return Response(body, status=status.HTTP_403_FORBIDDEN)


def _conflict(request: Request, caller: Actor, task_id: int, code: str, detail: str) -> Response:
    now = task_service.get_task(caller, task_id)
    return Response(
        {"code": code, "detail": detail, "task": task_json(request, caller, now) if now is not None else None},
        status=status.HTTP_409_CONFLICT,
    )


class _TasksView(APIView):
    """T·D·M (member-api 2.1). Subclasses get `self.caller` (the service Actor) and the plan check in `initial`."""

    authentication_classes = [TokenAuthentication, DeviceTokenAuthentication, MemberTokenAuthentication]
    # ConsentGate (core 4.5, K2): a member session that hasn't accepted the current member notice gets 403
    # consent_required on every task route; the owner and a PC pass it.
    permission_classes = [IsOwner | IsMemberActor, ConsentGate]
    throttle_scope = "device_tasks"
    # GET /api/tasks/ answers an empty list (not 403) to a PC or member session without the plan module.
    soft_plan_methods: tuple[str, ...] = ()

    def get_throttles(self):  # type: ignore[no-untyped-def]
        kind = actor(self.request).kind
        if kind == "member":
            return [MemberScopedThrottle()]
        if kind == "device":
            return [DeviceScopedThrottle()]
        if kind == "owner":
            return []
        raise PermissionDenied("Unknown caller.")

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)  # authentication, permissions, throttles
        self.caller = service_actor(request)
        self.feature_on = True
        if request.method.lower() in self.soft_plan_methods and not self.caller.is_owner:
            self.feature_on = _feature_on(self.caller)
        else:
            _require_feature(self.caller)

    def task(self, task_id: int) -> Task | None:
        return task_service.get_task(self.caller, task_id)


class TasksView(_TasksView):
    """
    GET /api/tasks/?scope&status&member&group&order&view&changed_since&cursor&limit
      -> {"results": [Task, ... tombstones], "next_cursor": str|null, "server_time": iso}
    POST /api/tasks/ (contract 6.5) -> 201 Task; 200 with the existing task for a repeated `client_id` (L20: a deleted
    one comes back as its tombstone, `deleted: true`). A PC's `client_updated_at` (tasks C37) is stored as the new
    personal task's clock.
    """

    soft_plan_methods = ("get",)

    def get(self, request: Request) -> Response:
        query = TaskListQuery(data=request.query_params)
        query.is_valid(raise_exception=True)
        q = query.validated_data
        if not self.feature_on:
            return Response({"results": [], "next_cursor": None, "server_time": _now_iso()})
        if q["view"] == "day":
            return self.day(request, q)
        try:
            page = task_service.list_tasks(
                self.caller, scope=q["scope"], status=q["status"], member_id=q["member"], group_id=q["group"],
                order=q["order"], changed_since=q["changed_since"], cursor=q["cursor"] or None, limit=q["limit"],
            )
        except TaskRefused as exc:
            return _refused(exc)
        tasks = page["results"]
        results = list(TaskV2Serializer(tasks, many=True,
                                        context=v2_context(request, self.caller.member_id, tasks)).data)
        results += [removal_json(row) for row in page["removed"]]
        return Response({"results": results, "next_cursor": page["next_cursor"],
                         "server_time": page["server_time"].isoformat()})

    def day(self, request: Request, q: dict[str, Any]) -> Response:
        """`view=day` (D6, contract 6.3): the whole board for the caller, each task with its `board`; no cursor.
        `truncated` (tasks C34, DECISIONS L71, additive): True when a cap left tiles out (500 open, newest
        first; 100 done today, latest first)."""
        if q["changed_since"] is not None or q["cursor"]:
            return Response({"view": ["The day board loads in full: no changed_since or cursor."]},
                            status=status.HTTP_400_BAD_REQUEST)
        try:
            page = task_service.day_board(self.caller, scope=q["scope"], member_id=q["member"], group_id=q["group"])
        except TaskRefused as exc:
            return _refused(exc)
        tasks = page["results"]
        results = TaskV2Serializer(tasks, many=True,
                                   context=v2_context(request, self.caller.member_id, tasks, page["boards"])).data
        return Response({"results": list(results), "next_cursor": None,
                         "server_time": page["server_time"].isoformat(), "truncated": bool(page["truncated"])})

    def post(self, request: Request) -> Response:
        serializer = TaskCreateV2Serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        if (data["attachment_ids"] or data["attachment_refs"]) and _member_without_drive(request, self.caller):
            return Response(FILES_NEED_PC, status=status.HTTP_403_FORBIDDEN)  # R4, tasks 6.6 (v1.8: with Drive, ok)
        try:
            task, created = task_service.create(
                self.caller, title=data["title"], who=data["who"], note=data["note"], due=data["due"],
                priority=data["priority"], checklist=data["checklist"], mode=data["mode"] or None,
                in_order=data["in_order"], repeat=data["repeat"] or "", post_in_group=data["post_in_group"],
                source=data["source"], created_via=data["created_via"], client_id=data["client_id"],
                attachment_ids=data["attachment_ids"], attachment_refs=data["attachment_refs"],
                client_updated_at=data["client_updated_at"],
            )
        except TaskRefused as exc:
            if exc.field == "file_id":  # a file of `attachment_ids` (D5): answered on the field the client sent
                return Response({"attachment_ids": [exc.message]}, status=status.HTTP_400_BAD_REQUEST)
            if exc.field == "file_ref":  # v1.8: a file of `attachment_refs`
                return Response({"attachment_refs": [exc.message]}, status=status.HTTP_400_BAD_REQUEST)
            return _refused(exc)
        except TaskForbidden as exc:
            return _forbidden(exc)
        except FileBindError as exc:
            return _bind_refused(exc)
        return Response(task_json(request, self.caller, task),
                        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class TaskView(_TasksView):
    """
    GET /api/tasks/<id>/ -> Task.
    PATCH /api/tasks/<id>/ -- {title?, note?, due?, priority?, checklist?, repeat?, in_order?, mode?, if_rev?} -> Task
      (owner: assigned tasks; member: their own personal task; 409 conflict when `if_rev` is stale). A PC (Device) may
      add `client_updated_at` (tasks C37): an edit older than the task's stored one answers 200 with the task as it is
      and writes nothing (last write wins, as the legacy to-do PUT); one more than a day ahead -> 400 `clock_skew`.
    DELETE /api/tasks/<id>/[?client_updated_at=] -> 204 (a member's own personal task; assigned -> 403 "Cancel it
      instead."). A PC's `client_updated_at` dates the delete on its own clock (C37).
    """

    def get(self, request: Request, task_id: int) -> Response:
        task = self.task(task_id)
        if task is None:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        return Response(task_json(request, self.caller, task))

    def patch(self, request: Request, task_id: int) -> Response:
        if self.task(task_id) is None:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        serializer = TaskEditV2Serializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        if_rev = data.pop("if_rev", None)
        client_updated_at = data.pop("client_updated_at", None)
        try:
            task = task_service.edit(self.caller, task_id, data, if_rev=if_rev, client_updated_at=client_updated_at)
        except task_service.ClockSkew as exc:
            return _clock_skew(exc)
        except TaskRefused as exc:
            return _refused(exc)
        except TaskForbidden as exc:
            return _forbidden(exc)
        except TaskNotFound:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        except TaskConflict as exc:
            return _conflict(request, self.caller, task_id, exc.code, exc.detail)
        return Response(task_json(request, self.caller, task))

    def delete(self, request: Request, task_id: int) -> Response:
        clock, bad = _query_clock(request)
        if bad is not None:
            return bad
        try:
            task_service.delete(self.caller, task_id, client_updated_at=clock)
        except TaskForbidden as exc:
            return _forbidden(exc)
        except TaskNotFound:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class TaskActionV2View(_TasksView):
    """
    POST /api/tasks/<id>/action/ -- {action, note?, step_id?, step_done?, member_id?, from_member_id?, due?, undo_of?}
    -> Task (+ `my_undo`). Owner: approve, reopen, cancel, restore, nudge, reply, reassign, move_due, undo (assigned).
    Member on an assigned task: seen, accept, start, tick, untick, help, cantdo, finish, done, note, undo. Member on their
    own personal task: tick, untick, done, reopen, note, undo. A refused undo -> 409 {code, detail, task}.
    """

    def post(self, request: Request, task_id: int) -> Response:
        if self.task(task_id) is None:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        serializer = TaskActionV2Serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            due_at = task_service.due_at_for(self.caller.owner, data["due"]) if data["due"] else None
            task = task_service.act(
                self.caller, task_id, data["action"], note=data["note"], step_id=data["step_id"],
                step_done=data["step_done"], member_id=data["member_id"], from_member_id=data["from_member_id"],
                due_at=due_at, undo_of=data["undo_of"], client_updated_at=data["client_updated_at"],
            )
        except TaskRefused as exc:
            return _refused(exc)
        except TaskForbidden as exc:
            return _forbidden(exc)
        except TaskNotFound:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        except UndoRefused as exc:
            return _conflict(request, self.caller, task_id, exc.code, exc.detail)
        return Response(task_json(request, self.caller, task))


class TaskPlaceView(_TasksView):
    """
    PUT /api/tasks/<id>/place/ -- {lane: today|next|done, after_id?} -> {task_id, board, updated_at} (D6, contract 6.3).
    Today / Next: the caller's own placement for today; the due date never changes (L37). Done: the matching action
    with its undo, answered with `task` too (its `my_undo`). Out of Done: the undo (a member after 5 min: 409
    undo_locked), the owner reopens after the window. A PC may add `client_updated_at` (tasks C38): its clock dates
    the done / undo the drag runs on its member's personal task.
    """

    def put(self, request: Request, task_id: int) -> Response:
        if self.task(task_id) is None:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        serializer = TaskPlaceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        try:
            answer = task_service.place(self.caller, task_id, data["lane"], data["after_id"],
                                        client_updated_at=data["client_updated_at"])
        except TaskRefused as exc:
            return _refused(exc)
        except TaskForbidden as exc:
            return _forbidden(exc)
        except TaskNotFound:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        except UndoRefused as exc:
            return _conflict(request, self.caller, task_id, exc.code, exc.detail)
        body: dict[str, Any] = {"task_id": answer["task_id"], "board": answer["board"],
                                "updated_at": answer["updated_at"].isoformat() if answer["updated_at"] else None}
        if "task" in answer:
            body["task"] = task_json(request, self.caller, answer["task"])
        return Response(body)


class TaskAttachmentsView(_TasksView):
    """POST /api/tasks/<id>/attachments/ -- {file_id} -> Task (D5, contract 6.6). A member session: 403 files_need_pc."""

    def post(self, request: Request, task_id: int) -> Response:
        if self.task(task_id) is None:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        if _member_without_drive(request, self.caller):
            return Response(FILES_NEED_PC, status=status.HTTP_403_FORBIDDEN)  # R4 (v1.8: with Drive, ok)
        serializer = TaskAttachSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            task = task_service.attach(self.caller, task_id, serializer.validated_data.get("file_id"),
                                       file_ref=serializer.validated_data.get("file_ref"),
                                       client_updated_at=serializer.validated_data["client_updated_at"])
        except FileBindError as exc:
            return _bind_refused(exc)
        except TaskRefused as exc:
            return _refused(exc)
        except TaskForbidden as exc:
            return _forbidden(exc)
        except TaskNotFound:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        return Response(task_json(request, self.caller, task))


class TaskAttachmentView(_TasksView):
    """DELETE /api/tasks/<id>/attachments/<file_id>/ -> Task: the file leaves the task and stops being shared (D5)."""

    def delete(self, request: Request, task_id: int, file_id: Any) -> Response:
        clock, bad = _query_clock(request)
        if bad is not None:
            return bad
        try:
            task = task_service.detach(self.caller, task_id, file_id, client_updated_at=clock)
        except TaskForbidden as exc:
            return _forbidden(exc)
        except TaskNotFound:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        return Response(task_json(request, self.caller, task))


class TaskChatV2View(_TasksView):
    """
    GET /api/tasks/<id>/chat/?after=<line id> -> [Line] oldest first; POST {body} -> Line (201). Line = the
    `task_chat_line` shape {id, by: {kind, member_id, name}, body, at}. A `private` personal task has no chat: POST ->
    403 (its lines would sit in the owner's admin chat with the member, DECISIONS L7).
    """

    def get(self, request: Request, task_id: int) -> Response:
        from .serializers import TaskChatQuerySerializer, task_chat_line

        task = self.task(task_id)
        if task is None:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        query = TaskChatQuerySerializer(data=request.query_params)
        query.is_valid(raise_exception=True)
        name = self.caller.owner.full_name or "Admin"
        return Response([task_chat_line(line, name) for line in work_tasks.chat_lines(task, query.validated_data["after"])])

    def post(self, request: Request, task_id: int) -> Response:
        from .serializers import TaskChatPostSerializer, task_chat_line

        task = self.task(task_id)
        if task is None:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        if task.kind == Task.Kind.PERSONAL and task.visibility == Task.Visibility.PRIVATE:
            return Response({"detail": "Private tasks have no chat."}, status=status.HTTP_403_FORBIDDEN)
        serializer = TaskChatPostSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            line = work_tasks.post_task_chat(task, serializer.validated_data["body"], self.caller.member,
                                             via=serializer.validated_data["via"])
        except TaskRefused as exc:
            return _refused(exc)
        return Response(task_chat_line(line, self.caller.owner.full_name or "Admin"), status=status.HTTP_201_CREATED)


class TaskChatReadV2View(_TasksView):
    """POST /api/tasks/<id>/chat/read/ -- the caller has read the task's chat (unread -> 0) -> {"ok": true}."""

    def post(self, request: Request, task_id: int) -> Response:
        task = self.task(task_id)
        if task is None:
            return Response(NOT_FOUND, status=status.HTTP_404_NOT_FOUND)
        work_tasks.mark_task_chat_read(task, self.caller.member)
        return Response({"ok": True})


def _now_iso() -> str:
    from django.utils import timezone

    return (timezone.now() - task_service.SYNC_OVERLAP).isoformat()
