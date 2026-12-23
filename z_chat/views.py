"""
Team chat HTTP layer (brief section 1b). Owner routes (/api/chat/) only ever reach GROUPS; device routes
(/api/devices/chat/) reach the PC member's own groups and direct chats. Rules: services.py.
"""
from __future__ import annotations

from typing import Any

from django.http import Http404, HttpResponse
from rest_framework import serializers, status
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from django.utils import timezone

from z_apps.actor import actor
from z_apps.authentication import IsMemberActor, MemberScopedThrottle, MemberTokenAuthentication
from z_apps.consent import ConsentGate
from z_apps.views import MemberView
from z_auth import entitlements as plan
from z_devices.authentication import DeviceScopedThrottle, DeviceTokenAuthentication, IsDevice, IsNotStaff, IsOwner
from z_drive import status as drive_status
from z_drive.config import DriveRefused
from z_relay import tickets

from . import files, preview, services
from .models import ChatFile, ChatMessage


def _refused(exc: services.ChatRefused) -> Response:
    body: dict[str, Any] = {"detail": exc.message} if exc.forbidden else {exc.field: [exc.message]}
    if exc.code:
        body["code"] = exc.code  # e.g. pin_limit (core C48(d)): clients branch on the code, not on the words
    return Response(body, status=status.HTTP_403_FORBIDDEN if exc.forbidden else status.HTTP_400_BAD_REQUEST)


class GroupInSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=60, trim_whitespace=True, required=False, allow_blank=True)
    icon = serializers.CharField(max_length=400, required=False, allow_blank=True)
    member_ids = serializers.ListField(child=serializers.IntegerField(min_value=1), required=False, max_length=500)
    announce = serializers.BooleanField(required=False)
    pinned = serializers.BooleanField(required=False)
    muted = serializers.BooleanField(required=False)


class FileOptionalMixin:
    """v1.5: with a `file_id` the text field (`optional_with_file`) may be blank or left out (it becomes the caption).
    Without one it stays required exactly as before, so old clients see the same errors."""

    optional_with_file: tuple[str, ...] = ()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[call-arg]
        data = kwargs.get("data")
        if hasattr(data, "get") and (data.get("file_id") or data.get("file_ref")):  # v1.8: a reused Drive file too
            for name in self.optional_with_file:
                f = self.fields[name]  # type: ignore[attr-defined]
                f.required = False
                f.allow_blank = True
                f.default = ""


def file_id_field() -> serializers.UUIDField:
    return serializers.UUIDField(required=False, allow_null=True, default=None,
                                 error_messages={"invalid": files.NOT_FOUND})


def file_ref_field() -> serializers.UUIDField:
    """v1.8 (spec v18 §3.8): a ready Drive file to share again (a copy row is made for this place)."""
    return serializers.UUIDField(required=False, allow_null=True, default=None,
                                 error_messages={"invalid": files.NOT_FOUND})


def no_file_and_ref(attrs: dict[str, Any]) -> dict[str, Any]:
    if attrs.get("file_id") and attrs.get("file_ref"):
        raise serializers.ValidationError({"file_ref": [files.BOTH_FILE_AND_REF]})
    return attrs


def client_ref_field() -> serializers.RegexField:
    """v1.7 (core §3.7): the id the sender made for its optimistic bubble; echoed in the POST answer and the live event.
    v2.0 (core C49): stored, so the same ref from the same sender within 10 minutes answers the line already made."""
    return serializers.RegexField(r"^[A-Za-z0-9_.:-]{1,64}$", required=False, allow_null=True, default=None)


def with_client_ref(data: dict[str, Any], client_ref: str | None) -> dict[str, Any]:
    """The POST answer echoes `client_ref` only when the sender gave one (additive; older clients send none)."""
    if client_ref:
        data["client_ref"] = client_ref
    return data


def via_field() -> serializers.ChoiceField:
    """v2.0 WA-01 (specs/v20.md V8): the "from WhatsApp" label; old clients send nothing."""
    return serializers.ChoiceField(choices=list(services.VIA_VALUES), required=False, default="",
                                   error_messages={"invalid_choice": 'Use "whatsapp" or leave it out.'})


def line_answer(data: dict[str, Any], line: Any, client_ref: str | None) -> Response:
    """201 with the new line, or 200 with the line a repeated `client_ref` already made (core C49)."""
    code = status.HTTP_200_OK if getattr(line, "repeat", False) else status.HTTP_201_CREATED
    return Response(with_client_ref(data, client_ref), status=code)


class LineInSerializer(FileOptionalMixin, serializers.Serializer):
    optional_with_file = ("body",)

    body = serializers.CharField(max_length=services.BODY_MAX, trim_whitespace=True)
    reply_to = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    file_id = file_id_field()
    # v1.8 (spec v18 §3.8, CHAT-05): a Drive file the sender may already open (`/drive`, "From Drive", Share). The
    # line gets a COPY row of it (z_chat.files.copy_ref). One of file_id / file_ref, never both.
    file_ref = file_ref_field()
    client_ref = client_ref_field()

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        return no_file_and_ref(attrs)



class OwnerLineInSerializer(LineInSerializer):
    """The owner's group line (v2.0 V8): + `via`."""

    via = via_field()

class LineEditSerializer(serializers.Serializer):
    body = serializers.CharField(max_length=services.BODY_MAX, trim_whitespace=True)


class PageQuerySerializer(serializers.Serializer):
    before = serializers.IntegerField(min_value=1, required=False, default=None)
    after = serializers.IntegerField(min_value=1, required=False, default=None)
    limit = serializers.IntegerField(min_value=1, max_value=services.MAX_PAGE, required=False, default=services.PAGE)


# --- Owner ---------------------------------------------------------------------------


class _OwnerView(APIView):
    permission_classes = [IsOwner]

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        super().initial(request, *args, **kwargs)
        plan.require(request.user, plan.TEAM_CHAT)

    def group(self, request: Request, group_id: int):  # type: ignore[no-untyped-def]
        group = services.group_for_owner(request.user, group_id)
        if group is None:  # a direct chat's id is "not found" too: the owner never reaches one
            raise Http404
        return group


class GroupListView(_OwnerView):
    """GET /api/chat/groups/ -> [Group]; POST {name, icon?, member_ids, announce?} -> Group (201)."""

    def get(self, request: Request) -> Response:
        return Response([services.group_json(g, request) for g in services.groups_for_owner(request.user)])

    def post(self, request: Request) -> Response:
        data = GroupInSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        v = data.validated_data
        try:
            group = services.create_group(request.user, v.get("name", ""), v.get("icon", ""), v.get("member_ids", []),
                                          v.get("announce", False))
        except services.ChatRefused as exc:
            return _refused(exc)
        return Response(services.group_json(group, request), status=status.HTTP_201_CREATED)


class GroupDetailView(_OwnerView):
    """GET /api/chat/groups/<id>/; PATCH {name?, icon?, member_ids?, announce?, pinned?, muted?} -> Group; DELETE -> 204."""

    def get(self, request: Request, group_id: int) -> Response:
        return Response(services.group_json(self.group(request, group_id), request))

    def patch(self, request: Request, group_id: int) -> Response:
        group = self.group(request, group_id)
        data = GroupInSerializer(data=request.data, partial=True)
        data.is_valid(raise_exception=True)
        try:
            group = services.update_group(request.user, group, dict(data.validated_data))
        except services.ChatRefused as exc:
            return _refused(exc)
        return Response(services.group_json(group, request))

    def delete(self, request: Request, group_id: int) -> Response:
        services.delete_group(request.user, self.group(request, group_id))
        return Response(status=status.HTTP_204_NO_CONTENT)


class GroupMessagesView(_OwnerView):
    """GET /api/chat/groups/<id>/messages/?before=<id>&after=<id> -> [Line]; POST {body, reply_to?} -> Line (201)."""

    def get(self, request: Request, group_id: int) -> Response:
        group = self.group(request, group_id)
        q = PageQuerySerializer(data=request.query_params)
        q.is_valid(raise_exception=True)
        lines = services.page(group, None, q.validated_data["before"], q.validated_data["after"], q.validated_data["limit"])
        return Response(services.lines_json(lines, group, None, request))

    def post(self, request: Request, group_id: int) -> Response:
        group = self.group(request, group_id)
        data = OwnerLineInSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            line = services.post(group, data.validated_data["body"], None, None, data.validated_data["reply_to"],
                                 file_id=data.validated_data["file_id"], client_ref=data.validated_data["client_ref"],
                                 file_ref=data.validated_data["file_ref"], via=data.validated_data["via"])
        except services.ChatRefused as exc:
            return _refused(exc)
        except files.FileRefused as exc:  # v1.8 attach rules: wrong_target / upload_not_done (files.bind)
            return _file_refused(exc)
        return line_answer(services.line_json(line, group, None, services.readers(group), request), line,
                           data.validated_data["client_ref"])


def _line(group: Any, line_id: int) -> ChatMessage:
    line = ChatMessage.objects.filter(conversation=group, pk=line_id).select_related(
        "sender_member", "reply_to__sender_member", "chat_file__by_member", "chat_file__owner").first()
    if line is None:
        raise Http404
    return line


class GroupMessageView(_OwnerView):
    """PATCH /api/chat/groups/<id>/messages/<mid>/ {body} | DELETE -> Line (own lines, within 15 minutes)."""

    def patch(self, request: Request, group_id: int, line_id: int) -> Response:
        group = self.group(request, group_id)
        data = LineEditSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            line = services.edit(_line(group, line_id), data.validated_data["body"], None)
        except services.ChatRefused as exc:
            return _refused(exc)
        return Response(services.line_json(line, group, None, services.readers(group), request))

    def delete(self, request: Request, group_id: int, line_id: int) -> Response:
        group = self.group(request, group_id)
        try:
            line = services.delete(_line(group, line_id), None)
        except services.ChatRefused as exc:
            return _refused(exc)
        return Response(services.line_json(line, group, None, services.readers(group), request))


class GroupReadView(_OwnerView):
    """POST /api/chat/groups/<id>/read/."""

    def post(self, request: Request, group_id: int) -> Response:
        services.mark_read(self.group(request, group_id), None)
        return Response({"ok": True})


class ReadAllView(_OwnerView):
    """POST /api/chat/read-all/ -- Mark all as read (every group)."""

    def post(self, request: Request) -> Response:
        return Response({"ok": True, "groups": services.mark_all_read_by_owner(request.user)})


class ReportListView(_OwnerView):
    """GET /api/chat/reports/ -> [Report] (only the reported line, never the rest of a direct chat)."""

    def get(self, request: Request) -> Response:
        return Response([services.report_json(r) for r in services.reports_for_owner(request.user)[:200]])


class ReportHandledView(_OwnerView):
    """POST /api/chat/reports/<id>/handled/ -> Report."""

    def post(self, request: Request, report_id: int) -> Response:
        row = services.handle_report(request.user, report_id)
        if row is None:
            raise Http404
        return Response(services.report_json(row))


class SettingsView(_OwnerView):
    """GET|PATCH /api/chat/settings/ -- {allow_member_dm, allow_files, file_max_bytes, file_keep_days}; the last two
    are read-only. A PATCH sends either switch or both."""

    def get(self, request: Request) -> Response:
        return Response(services.settings_json(services.settings_for(request.user)))

    def patch(self, request: Request) -> Response:
        data = request.data if hasattr(request.data, "get") else {}
        keys = [k for k in ("allow_member_dm", "allow_files") if k in data]
        if not keys:
            return Response({"allow_member_dm": ["true or false."]}, status=status.HTTP_400_BAD_REQUEST)
        for k in keys:
            if not isinstance(data.get(k), bool):
                return Response({k: ["true or false."]}, status=status.HTTP_400_BAD_REQUEST)
        row = services.update_settings(request.user, {k: data[k] for k in keys})
        return Response(services.settings_json(row))

    put = patch


# --- Files (v1.5 round 2: the file stays on the sender's device) -----------------------------------------------------


class FileRegisterSerializer(serializers.Serializer):
    """POST .../files/ (JSON): the record of a file the sender holds. No bytes ever come here."""

    name = serializers.CharField(max_length=1000, trim_whitespace=False)  # made safe by files.safe_name
    size = serializers.IntegerField(min_value=0, max_value=2 ** 53)
    mime = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")
    sha256 = serializers.CharField(max_length=128, required=False, allow_blank=True, allow_null=True, default="")
    # Required from a caller that keeps the file (a PC, the owner's browser); a phone or member web sends none (v1.8).
    local_ref = serializers.CharField(max_length=files.LOCAL_REF_MAX, trim_whitespace=False, required=False,
                                      allow_blank=True, default="")
    thumb_b64 = serializers.CharField(required=False, allow_blank=True, allow_null=True, default=None)
    width = serializers.IntegerField(min_value=1, max_value=100000, required=False, allow_null=True, default=None)
    height = serializers.IntegerField(min_value=1, max_value=100000, required=False, allow_null=True, default=None)
    duration_s = serializers.FloatField(min_value=0, max_value=10 ** 7, required=False, allow_null=True, default=None)
    batch_id = serializers.UUIDField(required=False, allow_null=True, default=None)
    browser_id = serializers.CharField(max_length=64, required=False, allow_blank=True, allow_null=True, default=None)
    # CHAT-04 (v1.7 D8): sent by the recorder. Needs an allowed audio type and `duration_s` of at most 2 minutes.
    voice_note = serializers.BooleanField(required=False, default=False)
    # v1.8 (spec v18 §3.6): where the file goes (z_chat.targets) and the ask-sheet answer. No `target` = v1.7.
    target = serializers.JSONField(required=False, allow_null=True, default=None)
    store_choice = serializers.ChoiceField(choices=["drive", "pc"], required=False, allow_null=True, default=None)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs.get("target") is None and not attrs.get("local_ref"):  # v1.7: always required
            raise serializers.ValidationError({"local_ref": ["This field is required."]})
        return attrs


class DriveDoneSerializer(serializers.Serializer):
    drive_file_id = serializers.CharField(max_length=200, trim_whitespace=False)


class DriveFailedSerializer(serializers.Serializer):
    reason = serializers.CharField(max_length=20)


class FilePatchSerializer(serializers.Serializer):
    sha256 = serializers.CharField(max_length=128, required=False, allow_blank=True)
    gone = serializers.BooleanField(required=False)


def _file_refused(exc: files.FileRefused) -> Response:
    """`{field: [msg]}` (400), `{detail}` (403), or `{code, detail}` with its status (v1.8 codes, e.g. wrong_target)."""
    return Response(exc.body(), status=exc.http_status())


def _drive_refused(exc: DriveRefused) -> Response:
    return Response(exc.body(), status=exc.status)


def _route_of(member: Any, device: Any, session: bool) -> str:
    if session:
        return "member"
    return "device" if device is not None else "owner"


def _json(request: Request, row: Any, member: Any, device: Any, session: bool = False) -> dict[str, Any] | None:
    return files.file_json(row, request, viewer_member_id=member.pk if member is not None else None,
                           route=_route_of(member, device, session))


# The v1.7 member answer for a file the phone / member web can't send (tasks R4, member-api Q-M1 B).
FILES_NEED_PC = {"code": "files_need_pc", "detail": "Add files from the Zinwe app on your PC."}


def _register(request: Request, owner: Any, member: Any, device: Any, session: bool = False) -> Response:
    """POST -> 201 FileJSON, not attached yet.

    v1.7 (no `target`): the holder is the device, or the owner's browser (browser_id); a member session gets 403
    files_need_pc. v1.8 (spec v18 §3.6, `target` given): the caller must be able to post there (else 404); the
    company's upload rules decide (`z_drive.rules.decide`): `pc` keeps the bytes on the caller (a PC, or the owner's
    browser with a valid browser_id), `drive` registers a Drive upload and answers `upload` (the session URL, only to
    this caller); `ask` needs `store_choice`. A caller that can't keep files (a phone, member web, the owner without a
    browser_id) gets 403 files_need_pc + `reason` when the answer is `pc`."""
    from z_devices.task_service import FILE_KINDS, FILE_TYPE_REFUSED, Actor
    from z_drive import rules as drive_rules

    from . import targets

    if not services.settings_for(owner).allow_files:
        return Response({"detail": files.SHARING_OFF}, status=status.HTTP_403_FORBIDDEN)
    if session and (not hasattr(request.data, "get") or request.data.get("target") is None):
        # v1.7 body, before any field check: a phone or member web sends no `local_ref` (v18 §2 rule 7, core C47 A4).
        return Response(FILES_NEED_PC, status=status.HTTP_403_FORBIDDEN)
    data = FileRegisterSerializer(data=request.data)
    data.is_valid(raise_exception=True)
    v = data.validated_data
    by_member = member.pk if member is not None else None
    max_mb = plan.entitlements_for(owner).file_max_mb
    if v["target"] is None:  # v1.7, byte for byte (a member session was answered above)
        try:
            holder = files.device_holder(device) if device is not None else files.browser_holder(owner.pk,
                                                                                                 v["browser_id"])
            row = files.register(owner.pk, by_member, holder, max_mb, v)
        except files.FileRefused as exc:
            return _file_refused(exc)
        row.owner, row.by_member = owner, member
        return Response(_json(request, row, member, device, session), status=status.HTTP_201_CREATED)

    if session:
        actor = Actor.for_member(member)
    elif device is not None:
        actor = Actor.for_device(device)
    else:
        actor = Actor.for_owner(owner)
    try:
        holder = ""
        if device is not None:
            holder = files.device_holder(device)
        elif not session and v["browser_id"]:
            holder = files.browser_holder(owner.pk, v["browser_id"])
        resolved = targets.resolve(v["target"], actor)
    except files.FileRefused as exc:
        return _file_refused(exc)
    except targets.TargetRefused as exc:
        return Response(exc.body(), status=exc.status)
    can_hold = bool(holder)
    name = files.safe_name(v.get("name"))
    kind = ChatFile.Kind.AUDIO if v["voice_note"] else files.kind_for(name, (v.get("mime") or "")[:100])
    if resolved.is_task and (files.is_risky(name) or kind not in FILE_KINDS):
        return Response({"name": [FILE_TYPE_REFUSED]}, status=status.HTTP_400_BAD_REQUEST)
    if resolved.is_note and files.is_risky(name):  # v1.9 BD5b: the note route's own refusal, asked up front
        return Response({"name": [targets.NOTE_RISKY]}, status=status.HTTP_400_BAD_REQUEST)
    decision = drive_rules.decide(owner, kind, v["size"], resolved.target, can_hold, bool(v["voice_note"]))
    if decision.refused:
        return Response(decision.refusal(), status=status.HTTP_403_FORBIDDEN)
    try:
        store = drive_rules.apply_choice(decision, v["store_choice"])
    except drive_rules.ChoiceRequired as exc:
        return Response(exc.body(), status=status.HTTP_400_BAD_REQUEST)
    if can_hold and not v.get("local_ref"):
        return Response({"local_ref": ["This field is required."]}, status=status.HTTP_400_BAD_REQUEST)

    access = ""
    if store == "drive":
        from z_drive.tokens import access_token

        try:
            access = access_token(owner.pk)  # before any transaction (it commits a broken connection on its own)
        except DriveRefused as exc:
            if not can_hold:
                return _drive_refused(exc)
            store = "pc"  # Drive broke just now: a PC or browser keeps the file, as with Drive off
    extra: dict[str, Any] = dict(resolved.fields, store=store)
    if store == "drive":
        extra.update(drive_state=files.DRIVE_UPLOADING, drive_sessions=1, drive_started_at=timezone.now())
    try:
        row = files.register(owner.pk, by_member, holder, max_mb, v, **extra)
    except files.FileRefused as exc:
        return _file_refused(exc)
    row.owner, row.by_member = owner, member
    upload = None
    if store == "drive":
        from z_drive import uploads
        from z_drive.google import GoogleError

        try:
            upload = uploads.upload_json(uploads.open_session(owner.pk, row, access, uploads.upload_origin(request)))
        except (GoogleError, DriveRefused) as exc:
            code = getattr(exc, "code", "google_error")
            if not can_hold:
                row.delete()
                return _drive_refused(uploads.google_down())
            # The PC / browser keeps serving its copy; it may ask for a new session later.
            ChatFile.objects.filter(pk=row.pk).update(drive_state=files.DRIVE_FAILED, state_at=timezone.now())
            row.refresh_from_db()
            row.owner, row.by_member = owner, member
            import logging

            logging.getLogger("zinwe.drive").warning("drive: upload session not opened at register (%s)", code)
    body = _json(request, row, member, device, session)
    if upload is not None:
        body["upload"] = upload
    return Response(body, status=status.HTTP_201_CREATED)


def _patch(request: Request, row: Any, owner: Any, member: Any, device: Any) -> Response:
    """PATCH .../files/<id>/ {sha256?} | {gone: true} -- the holder only (anyone else: 404)."""
    if not files.is_holder(row, owner, device):
        raise Http404
    data = FilePatchSerializer(data=request.data)
    data.is_valid(raise_exception=True)
    v = data.validated_data
    if "sha256" not in v and not v.get("gone"):
        return Response({"sha256": ["Send sha256, or gone: true."]}, status=status.HTTP_400_BAD_REQUEST)
    try:
        files.patch(row, v.get("sha256"), bool(v.get("gone")))
    except files.FileRefused as exc:
        return _file_refused(exc)
    return Response(_json(request, row, member, device))


def _ticket(request: Request, row: Any) -> Response:
    """v1.8 order (spec v18 §3.7.2): 410 not shared; a Drive ticket; a holder ticket; 409 drive_disconnected /
    drive_not_ready. The access check (404) ran before (the view's `file`)."""
    code, body = files.ticket_for(row, request)
    return Response(body, status=code)


def _drive_call(request: Request, row: Any, action: str, session: bool = False, member: Any = None,
                device: Any = None) -> Response:
    """POST {P}<uuid>/drive/{session,done,failed}/ after the caller check (registrant or holder)."""
    from z_drive import uploads

    try:
        if action == "session":
            return Response(uploads.new_session(row, request))
        if action == "done":
            data = DriveDoneSerializer(data=request.data)
            data.is_valid(raise_exception=True)
            uploads.done(row, data.validated_data["drive_file_id"])
        else:
            data = DriveFailedSerializer(data=request.data)
            data.is_valid(raise_exception=True)
            uploads.failed(row, data.validated_data["reason"])
    except DriveRefused as exc:
        return _drive_refused(exc)
    row.refresh_from_db()
    return Response(_json(request, row, member, device, session))


def _thumb(row: Any) -> Any:
    data = bytes(row.thumb) if row.thumb is not None else b""
    if not data or not files.is_available(row):
        raise Http404
    response = HttpResponse(data, content_type=files.sniff_thumb(data) or "application/octet-stream")
    response["Cache-Control"] = "private, max-age=86400"
    response["X-Content-Type-Options"] = "nosniff"
    return response


class _OwnerFileView(_OwnerView):
    """An owner route on one file: groups, the owner's admin chats and own files. Never a direct chat's file (404)."""

    def file(self, request: Request, file_id: Any, *, sender_ok: bool = False) -> Any:
        """The file when the owner may get it. `sender_ok` (stop, holder PATCH): the owner's own file is reachable
        even when the read rules say no, e.g. a note re-shared away from them (v1.9 BD5a, review finding 9): who
        shared a file can always stop it and report it gone, while downloads stay with the audience."""
        row = files.find(file_id)
        if row is None:
            raise Http404
        if sender_ok and files.is_sender(row, request.user, None):
            return row
        if not files.owner_may_get(request.user, row):
            raise Http404
        return row


def _owner_can_hold(request: Request) -> bool:
    """v1.8 (spec v18 §3.5): the owner's browser can hold a file when it sends a valid `?browser_id=`; without one (the
    Business app) it can't, so its files go to Drive."""
    browser_id = request.query_params.get("browser_id") or ""
    return bool(browser_id) and bool(tickets.BROWSER_ID_RE.match(browser_id))


class FilesView(_OwnerView):
    """GET /api/chat/files/[?browser_id=] -> {allowed, max_bytes, keep_days, drive}; POST (JSON) registers a file ->
    201 FileJSON. `drive` (v1.8, spec v18 §3.5) = the company's upload rules, read before the ask sheet."""

    def get(self, request: Request) -> Response:
        ent = plan.entitlements_for(request.user)
        return Response({"allowed": services.files_allowed(request.user), "max_bytes": ent.file_max_bytes,
                         "keep_days": files.FILE_KEEP_DAYS,
                         "drive": drive_status.drive_block(request.user.pk, _owner_can_hold(request))})

    def post(self, request: Request) -> Response:
        return _register(request, request.user, None, None)


class FileView(_OwnerFileView):
    """GET /api/chat/files/<uuid>/ -> FileJSON; PATCH {sha256?} | {gone: true} (the owner's own files)."""

    def get(self, request: Request, file_id: Any) -> Response:
        return Response(_json(request, self.file(request, file_id), None, None))

    def patch(self, request: Request, file_id: Any) -> Response:
        return _patch(request, self.file(request, file_id, sender_ok=True), request.user, None, None)


class FileStopView(_OwnerFileView):
    """POST /api/chat/files/<uuid>/stop/ -- the owner stops sharing their own file -> FileJSON."""

    def post(self, request: Request, file_id: Any) -> Response:
        row = self.file(request, file_id, sender_ok=True)
        if not files.is_sender(row, request.user, None):
            raise Http404
        return Response(_json(request, files.stop(row), None, None))


class FileTicketView(_OwnerFileView):
    """POST /api/chat/files/<uuid>/ticket/ -> {url, inline_url, status_url, expires_at}; not shared -> 410."""

    def post(self, request: Request, file_id: Any) -> Response:
        return _ticket(request, self.file(request, file_id))


class FileThumbView(_OwnerFileView):
    """GET /api/chat/files/<uuid>/thumb/ -> the preview picture (private cache, 1 day)."""

    def get(self, request: Request, file_id: Any) -> Any:
        return _thumb(self.file(request, file_id))


class FileDriveView(_OwnerFileView):
    """POST /api/chat/files/<uuid>/drive/{session,done,failed}/ (v1.8, spec v18 §3.6): the owner's own registration,
    or a file held by one of the owner's browsers (a move job). Anyone else: 404. `session` is throttled
    `drive_session` (120/hour)."""

    action = "session"
    throttle_scope = "drive_session"

    def get_throttles(self):  # type: ignore[no-untyped-def]
        if self.action != "session":
            return super().get_throttles()
        return [ScopedRateThrottle()]

    def post(self, request: Request, file_id: Any) -> Response:
        row = self.file(request, file_id)
        if not (files.is_registrant(row, request.user, None) or files.is_holder(row, request.user, None)):
            raise Http404
        return _drive_call(request, row, self.action)


class ServeTicketView(_OwnerView):
    """GET /api/chat/files/serve-ticket/?browser_id= -> {ticket, wait_url, push_base, expires_at} for this browser."""

    def get(self, request: Request) -> Response:
        try:
            holder = files.browser_holder(request.user.pk, request.query_params.get("browser_id"))
        except files.FileRefused as exc:
            return _file_refused(exc)
        return Response(files.serve_ticket_json(holder, request))


def _search(owner: Any, member: Any, request: Request, route: str) -> Response:
    from . import search

    try:
        return Response(search.search(owner, member, request.query_params, request, route))
    except search.SearchRefused as exc:
        return Response(exc.body(), status=status.HTTP_400_BAD_REQUEST)


class FilesSearchView(_OwnerView):
    """GET /api/chat/files/search/?q=&kind=&limit= (v1.8 CHAT-05, spec v18 §3.8): Drive files the owner may open,
    one row per Drive file, never a direct chat's or a private task's place. `files_search` 120/min. The owner's
    `Token` only (v18 §3.13 "T": never a cookie, never staff)."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsOwner, IsNotStaff]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "files_search"

    def get(self, request: Request) -> Response:
        return _search(request.user, None, request, "owner")


class DriveJobsView(_OwnerView):
    """GET /api/chat/files/drive-jobs/?browser_id= (v1.8, spec v18 §3.9.5) -> {"jobs": [uuid]}: files this browser
    holds that the owner asked to move to Google Drive. The owner's `Token` only (never a cookie, never staff)."""

    authentication_classes = [TokenAuthentication]
    permission_classes = [IsOwner, IsNotStaff]

    def get(self, request: Request) -> Response:
        from z_drive.storage import jobs_for

        try:
            holder = files.browser_holder(request.user.pk, request.query_params.get("browser_id"))
        except files.FileRefused as exc:
            return _file_refused(exc)
        return Response({"jobs": jobs_for(request.user.pk, holder)})


class SharedFilesView(_OwnerView):
    """GET /api/chat/files/shared/ -> the owner's files still shared ("Shared by me"), newest first."""

    def get(self, request: Request) -> Response:
        return Response(files.shared_by(request.user, None, request, device=False))


class PrefsView(APIView):
    """GET|PUT /api/chat/prefs/ -- the owner's Chat list settings {pins, muted, marked}, the same on every browser.
    Not behind the team-chat plan check: the owner's own chats with each person use it too."""

    permission_classes = [IsOwner]

    def get(self, request: Request) -> Response:
        return Response(services.owner_prefs(request.user))

    def put(self, request: Request) -> Response:
        data = request.data if isinstance(request.data, dict) else {}
        try:
            return Response(services.save_owner_prefs(request.user, data))
        except services.ChatRefused as exc:
            return _refused(exc)

    patch = put


# --- Device (the member's Zinwe window) ----------------------------------------------------


class _DeviceView(APIView):
    authentication_classes = [DeviceTokenAuthentication]
    permission_classes = [IsDevice]
    throttle_classes = [DeviceScopedThrottle]
    throttle_scope = "device_chat"

    def member(self, request: Request):  # type: ignore[no-untyped-def]
        member = request.auth.member
        if member is None:
            raise Http404
        return member

    def allowed(self, request: Request) -> bool:
        return plan.entitlements_for(request.auth.owner).has(plan.TEAM_CHAT)

    def conv(self, request: Request, conversation_id: int):  # type: ignore[no-untyped-def]
        if not self.allowed(request):
            raise plan.FeatureLocked(plan.TEAM_CHAT)
        member = self.member(request)
        found = services.conversation_for_member(member, conversation_id)
        if found is None:
            raise Http404
        return member, found[0], found[1]


class DeviceConversationsView(_DeviceView):
    """GET /api/devices/chat/ -> [Conversation]: the member's groups and direct chats."""

    def get(self, request: Request) -> Response:
        if not self.allowed(request) or request.auth.member_id is None:
            return Response([])
        member = request.auth.member
        return Response([services.conversation_json(c, r, member, request)
                         for c, r in services.conversations_for_member(member)])


class DeviceConversationView(_DeviceView):
    """PATCH /api/devices/chat/<id>/ -- {pinned?, muted?, unread?} -> Conversation."""

    def get(self, request: Request, conversation_id: int) -> Response:
        member, conv, row = self.conv(request, conversation_id)
        return Response(services.conversation_json(conv, row, member, request))

    def patch(self, request: Request, conversation_id: int) -> Response:
        member, conv, row = self.conv(request, conversation_id)
        try:
            services.set_member_flags(row, {k: request.data.get(k) for k in ("pinned", "muted", "unread") if k in request.data})
        except services.ChatRefused as exc:
            return _refused(exc)
        row.refresh_from_db()
        return Response(services.conversation_json(conv, row, member, request))


class DeviceMessagesView(_DeviceView):
    """GET /api/devices/chat/<id>/messages/?after=<id>&before=<id> -> [Line]; POST {body, reply_to?} -> Line (201)."""

    def get(self, request: Request, conversation_id: int) -> Response:
        member, conv, row = self.conv(request, conversation_id)
        q = PageQuerySerializer(data=request.query_params)
        q.is_valid(raise_exception=True)
        limit = q.validated_data["limit"] if "limit" in request.query_params else (
            services.MAX_PAGE if q.validated_data["after"] else services.PAGE)
        lines = services.page(conv, row, q.validated_data["before"], q.validated_data["after"], limit)
        return Response(services.lines_json(lines, conv, member, request))

    def post(self, request: Request, conversation_id: int) -> Response:
        member, conv, row = self.conv(request, conversation_id)
        data = LineInSerializer(data=request.data)  # the Windows routes take no `via` (specs/v20.md V8)
        data.is_valid(raise_exception=True)
        try:
            line = services.post(conv, data.validated_data["body"], member, row, data.validated_data["reply_to"],
                                 file_id=data.validated_data["file_id"], client_ref=data.validated_data["client_ref"],
                                 file_ref=data.validated_data["file_ref"])
        except services.ChatRefused as exc:
            return _refused(exc)
        except files.FileRefused as exc:  # v1.8 attach rules: wrong_target / upload_not_done (files.bind)
            return _file_refused(exc)
        return line_answer(services.line_json(line, conv, member, services.readers(conv), request), line,
                           data.validated_data["client_ref"])


class DeviceMessageView(_DeviceView):
    """PATCH /api/devices/chat/<id>/messages/<mid>/ {body} | DELETE -> Line (own, within 15 minutes)."""

    def _line(self, conv: Any, row: Any, line_id: int) -> ChatMessage:
        line = services.visible_lines(conv, row).filter(pk=line_id).select_related(
            "sender_member", "reply_to__sender_member", "chat_file__by_member", "chat_file__owner").first()
        if line is None:
            raise Http404
        return line

    def patch(self, request: Request, conversation_id: int, line_id: int) -> Response:
        member, conv, row = self.conv(request, conversation_id)
        data = LineEditSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            line = services.edit(self._line(conv, row, line_id), data.validated_data["body"], member)
        except services.ChatRefused as exc:
            return _refused(exc)
        return Response(services.line_json(line, conv, member, services.readers(conv), request))

    def delete(self, request: Request, conversation_id: int, line_id: int) -> Response:
        member, conv, row = self.conv(request, conversation_id)
        try:
            line = services.delete(self._line(conv, row, line_id), member)
        except services.ChatRefused as exc:
            return _refused(exc)
        return Response(services.line_json(line, conv, member, services.readers(conv), request))


class DeviceReadView(_DeviceView):
    """POST /api/devices/chat/<id>/read/."""

    def post(self, request: Request, conversation_id: int) -> Response:
        _, conv, row = self.conv(request, conversation_id)
        services.mark_read(conv, row)
        return Response({"ok": True})


class DeviceDirectView(_DeviceView):
    """POST /api/devices/chat/direct/ -- {member_id} -> Conversation (201 new, 200 existing)."""

    def post(self, request: Request) -> Response:
        if not self.allowed(request):
            raise plan.FeatureLocked(plan.TEAM_CHAT)
        member = self.member(request)
        other = request.data.get("member_id")
        if not isinstance(other, int) or isinstance(other, bool):
            return Response({"member_id": ["Pick a teammate."]}, status=status.HTTP_400_BAD_REQUEST)
        existed = services.Conversation.objects.filter(
            owner_id=member.owner_id, kind="direct",
            direct_key=f"{min(member.pk, other)}:{max(member.pk, other)}").exists()
        try:
            conv, row = services.start_direct(member, other)
        except services.ChatRefused as exc:
            return _refused(exc)
        return Response(services.conversation_json(conv, row, member, request),
                        status=status.HTTP_200_OK if existed else status.HTTP_201_CREATED)


class ReportInSerializer(serializers.Serializer):
    message_id = serializers.IntegerField(min_value=1, required=False, allow_null=True, default=None)
    note = serializers.CharField(max_length=1000, required=False, allow_blank=True, default="")


class DeviceReportView(_DeviceView):
    """POST /api/devices/chat/<id>/report/ -- {message_id?, note?} -> {id, ok} (201)."""

    def post(self, request: Request, conversation_id: int) -> Response:
        member, conv, row = self.conv(request, conversation_id)
        data = ReportInSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        try:
            report = services.report(conv, row, member, data.validated_data["message_id"], data.validated_data["note"])
        except services.ChatRefused as exc:
            return _refused(exc)
        return Response({"id": report.pk, "ok": True}, status=status.HTTP_201_CREATED)


class DeviceFilesView(_DeviceView):
    """GET /api/devices/chat/files/ -> {allowed, max_bytes, keep_days, drive}; POST (JSON) registers a file this PC
    holds. `drive` (v1.8, spec v18 §3.5): the company's upload rules; a PC can always hold its files."""

    def get(self, request: Request) -> Response:
        allowed = bool(request.auth.member_id) and services.files_allowed(request.auth.owner)
        max_bytes = plan.entitlements_for(request.auth.owner).file_max_bytes
        return Response({"allowed": allowed, "max_bytes": max_bytes, "keep_days": files.FILE_KEEP_DAYS,
                         "drive": drive_status.drive_block(request.auth.owner_id, True)})

    def post(self, request: Request) -> Response:
        if not self.allowed(request):
            raise plan.FeatureLocked(plan.TEAM_CHAT)
        member = self.member(request)
        return _register(request, request.auth.owner, member, request.auth)


# --- Member (phone, member web): member-api F1–F8, v1.8 (DECISIONS L76(1), spec v18 §3.5–§3.7) ----------------------


class _MemberFilesView(MemberView):
    """`M` (member-api §2.1): a member session only (consent gate, per-member throttle). Team chat on the plan."""

    throttle_scope = "device_chat"

    def allowed(self) -> bool:
        return plan.entitlements_for(self.session.owner).has(plan.TEAM_CHAT)

    def require(self) -> None:
        if not self.allowed():
            raise plan.FeatureLocked(plan.TEAM_CHAT)

    @property
    def member(self) -> Any:
        return self.session.member

    def file(self, file_id: Any, *, sender_ok: bool = False) -> Any:
        """F3–F6: chats the member can see, their admin chat, their tasks and their own files; anything else 404.
        `sender_ok` (F6 stop): the member's own file is reachable even when the read rules say no, e.g. a note
        re-shared away from them (v1.9 BD5a review finding 9, same as the PC and owner routes). Downloads stay
        audience-only."""
        self.require()
        row = files.find(file_id)
        if row is None:
            raise Http404
        if sender_ok and files.is_sender(row, None, self.member):
            return row
        if not files.member_may_get(self.member, row):
            raise Http404
        return row


class MemberFilesView(_MemberFilesView):
    """F1 `GET /api/member/chat/files/` -> {allowed, max_bytes, keep_days, send, drive}; F2 `POST` registers a file.
    `send` = "drive" when the company's Drive is connected, else "none" (member-api Q-M1 B); `drive` = the company's
    upload rules (`can_hold` false: a phone or member web never keeps a file). F2 without `target` = 403
    files_need_pc (v1.7); with one = the Drive register (spec v18 §3.6)."""

    def get(self, request: Request) -> Response:
        owner = self.session.owner
        return Response({"allowed": services.files_allowed(owner),
                         "max_bytes": plan.entitlements_for(owner).file_max_bytes,
                         "keep_days": files.FILE_KEEP_DAYS, "send": drive_status.files_send(owner.pk),
                         "drive": drive_status.drive_block(owner.pk, False)})

    def post(self, request: Request) -> Response:
        self.require()
        return _register(request, self.session.owner, self.member, None, session=True)


class MemberFileView(_MemberFilesView):
    """F3 `GET /api/member/chat/files/<uuid>/` -> FileJSON (member routes)."""

    def get(self, request: Request, file_id: Any) -> Response:
        return Response(_json(request, self.file(file_id), self.member, None, session=True))


class MemberFileTicketView(_MemberFilesView):
    """F4 `POST /api/member/chat/files/<uuid>/ticket/` -> {url, inline_url, status_url, expires_at}."""

    def post(self, request: Request, file_id: Any) -> Response:
        return _ticket(request, self.file(file_id))


class MemberFileThumbView(_MemberFilesView):
    """F5 `GET /api/member/chat/files/<uuid>/thumb/` -> the preview picture."""

    def get(self, request: Request, file_id: Any) -> Any:
        return _thumb(self.file(file_id))


class MemberFileStopView(_MemberFilesView):
    """F6 `POST /api/member/chat/files/<uuid>/stop/`: the member who shared it (from any of their devices)."""

    def post(self, request: Request, file_id: Any) -> Response:
        row = self.file(file_id, sender_ok=True)
        if not files.is_sender(row, None, self.member):
            raise Http404
        return Response(_json(request, files.stop(row), self.member, None, session=True))


class MemberSharedFilesView(_MemberFilesView):
    """F7 `GET /api/member/chat/files/shared/` -> [FileJSON + chat] WITHOUT holder, local_ref, sha256 (E8)."""

    def get(self, request: Request) -> Response:
        self.require()
        rows = files.shared_by(self.session.owner, self.member, request, device=False, route="member")
        for row in rows:
            for key in ("holder", "local_ref", "sha256"):
                row.pop(key, None)
        return Response(rows)


class MemberFilesSearchView(_MemberFilesView):
    """F9 `GET /api/member/chat/files/search/` (v1.8 CHAT-05, member-api A6): Drive files the member may open."""

    throttle_scope = "files_search"

    def get(self, request: Request) -> Response:
        self.require()
        return _search(self.session.owner, self.member, request, "member")


class MemberFileDriveView(_MemberFilesView):
    """F8 `POST /api/member/chat/files/<uuid>/drive/{session,done,failed}/` (v1.8): the member who registered it.
    `session`: `drive_session` (120/hour per member)."""

    action = "session"

    @property
    def throttle_scope(self) -> str:  # type: ignore[override]
        return "drive_session" if self.action == "session" else "device_chat"

    def post(self, request: Request, file_id: Any) -> Response:
        row = self.file(file_id)
        if not files.is_registrant(row, None, self.member):
            raise Http404
        return _drive_call(request, row, self.action, session=True, member=self.member)


class _DeviceFileView(_DeviceView):
    """A device route on one file: chats the member can see, their admin chat, their own files."""

    def file(self, request: Request, file_id: Any, *, sender_ok: bool = False):  # type: ignore[no-untyped-def]
        """`sender_ok` (stop, holder PATCH): the member's own file is reachable even when the read rules say no, e.g.
        a note re-shared away from them (v1.9 BD5a, review finding 9). Downloads stay audience-only."""
        if not self.allowed(request):
            raise plan.FeatureLocked(plan.TEAM_CHAT)
        member = self.member(request)
        row = files.find(file_id)
        if row is None:
            raise Http404
        if sender_ok and files.is_sender(row, request.auth.owner, member):
            return member, row
        if not files.member_may_get(member, row):
            raise Http404
        return member, row


class DeviceFileView(_DeviceFileView):
    """GET /api/devices/chat/files/<uuid>/ -> FileJSON; PATCH {sha256?} | {gone: true} (the PC that holds it)."""

    def get(self, request: Request, file_id: Any) -> Response:
        member, row = self.file(request, file_id)
        return Response(_json(request, row, member, request.auth))

    def patch(self, request: Request, file_id: Any) -> Response:
        member, row = self.file(request, file_id, sender_ok=True)
        return _patch(request, row, request.auth.owner, member, request.auth)


class DeviceFileStopView(_DeviceFileView):
    """POST /api/devices/chat/files/<uuid>/stop/ -- the member who shared it stops sharing -> FileJSON."""

    def post(self, request: Request, file_id: Any) -> Response:
        member, row = self.file(request, file_id, sender_ok=True)
        if not files.is_sender(row, request.auth.owner, member):
            raise Http404
        return Response(_json(request, files.stop(row), member, request.auth))


class DeviceFileTicketView(_DeviceFileView):
    """POST /api/devices/chat/files/<uuid>/ticket/ -> {url, inline_url, status_url, expires_at}."""

    def post(self, request: Request, file_id: Any) -> Response:
        return _ticket(request, self.file(request, file_id)[1])


class DeviceFileThumbView(_DeviceFileView):
    """GET /api/devices/chat/files/<uuid>/thumb/ -> the preview picture."""

    def get(self, request: Request, file_id: Any) -> Any:
        return _thumb(self.file(request, file_id)[1])


class DeviceFileDriveView(_DeviceFileView):
    """POST /api/devices/chat/files/<uuid>/drive/{session,done,failed}/ (v1.8): the member who registered it (from any
    of their PCs), or this PC as its holder (a move job). Anyone else: 404. `session`: `drive_session` per PC."""

    action = "session"

    @property
    def throttle_scope(self) -> str:  # type: ignore[override]
        return "drive_session" if self.action == "session" else "device_chat"

    def post(self, request: Request, file_id: Any) -> Response:
        member, row = self.file(request, file_id)
        if not (files.is_registrant(row, request.auth.owner, member) or files.is_holder(row, None, request.auth)):
            raise Http404
        return _drive_call(request, row, self.action, member=member, device=request.auth)


class DeviceServeTicketView(_DeviceView):
    """GET /api/devices/chat/files/serve-ticket/ -> {ticket, wait_url, push_base, expires_at} for this PC."""

    def get(self, request: Request) -> Response:
        if not self.allowed(request):
            raise plan.FeatureLocked(plan.TEAM_CHAT)
        return Response(files.serve_ticket_json(files.device_holder(request.auth), request))


class DeviceFilesSearchView(_DeviceView):
    """GET /api/devices/chat/files/search/ (v1.8 CHAT-05, spec v18 §3.8): Drive files this PC's member may open."""

    throttle_scope = "files_search"

    def get(self, request: Request) -> Response:
        if not self.allowed(request):
            raise plan.FeatureLocked(plan.TEAM_CHAT)
        return _search(request.auth.owner, self.member(request), request, "device")


class DeviceSharedFilesView(_DeviceView):
    """GET /api/devices/chat/files/shared/ -> this member's files still shared ("My shared files"), newest first."""

    def get(self, request: Request) -> Response:
        if not self.allowed(request):
            raise plan.FeatureLocked(plan.TEAM_CHAT)
        return Response(files.shared_by(request.auth.owner, self.member(request), request, device=True))


class DevicePeopleView(_DeviceView):
    """GET /api/devices/chat/people/ -> teammates this member can message."""

    def get(self, request: Request) -> Response:
        from z_devices.pictures import picture_payload

        if not self.allowed(request) or request.auth.member_id is None:
            return Response([])
        out = []
        for p in services.people_for(request.auth.member):
            m = p.pop("_m")
            out.append({**p, "picture": picture_payload(m, request)})
        return Response(out)


# --- Link preview (v1.7 D9, CHAT-03, core C43) ----------------------------------------------------------------------


class LinkPreviewView(APIView):
    """
    GET /api/chat/preview/?url=<http(s) url> -> 200 {title, site, icon} | 400/404/410/422 no card (clients may cache)
    | 429/502/503/504 ask later (Retry-After). Auth T·D·M (core C43): the owner's Token, a PC with a member (Device), or
    a member session (with the current notice, `ConsentGate`). No plan module: links show in every chat, the admin
    chat included. Throttle `chat_preview` per member / PC / owner. The SSRF guard and the cache live in
    `z_chat.preview`; nothing about the caller is sent to the site.
    """

    authentication_classes = [TokenAuthentication, DeviceTokenAuthentication, MemberTokenAuthentication]
    permission_classes = [IsOwner | IsMemberActor, ConsentGate]
    throttle_scope = "chat_preview"

    def get_throttles(self):  # type: ignore[no-untyped-def]
        kind = actor(self.request).kind
        if kind == "member":
            return [MemberScopedThrottle()]
        if kind == "device":
            return [DeviceScopedThrottle()]
        if kind == "owner":
            return [ScopedRateThrottle()]
        raise PermissionDenied("Unknown caller.")

    def get(self, request: Request) -> Response:
        url = request.query_params.get("url", "")
        answer = preview.preview(url)
        if answer.status == 200:
            response = Response(answer.body)
            response["Cache-Control"] = "private, max-age=3600"
            return response
        response = Response(answer.body or {"detail": "No preview for this link."}, status=answer.status)
        if answer.retry_after:
            response["Retry-After"] = str(answer.retry_after)
        if answer.status >= 500:
            # The other site failed, not us: no "Bad Gateway" error row in the ops log (django.request).
            response._has_been_logged = True  # type: ignore[attr-defined]
        return response
