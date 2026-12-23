"""
`/api/notes/` (specs/v19.md §3.4, §4.5; NOTE-01…03, BE-08).

Auth T·D·M (member-api §2.1): owner `Token`, `Device` (a PC with a member), `Member` session; never session cookies.
Permissions `IsOwner | IsMemberActor` + `ConsentGate` (core §4.5); every view turns the caller into a
`z_notes.viewer.Viewer` through `z_apps.actor.actor` (one arm per token kind, member-api §2.2). Throttle
`device_tasks` (per PC / per member, none for the owner); a reveal also has `secret_reveal` 60/hour and
`secret_reveal_burst` 10/min per person. The app version gate (core §6) is the `AppVersionGate` middleware. No plan
module: notes are in every plan.

A note outside the caller's audience answers 404 `{"detail": "Note not found."}` (never 403), on every method.
Secret card routes add 410 `secret_expired`, 403 `unlock_required` / `extension_secret`, 503 `secrets_off`; the
reveal answer carries `Cache-Control: no-store`. Bodies with values are never echoed: 400s name the field only, and
the POST parameters are marked sensitive for Django's error reports.
"""
from __future__ import annotations

from typing import Any

from django.utils.decorators import method_decorator
from django.utils.dateparse import parse_datetime
from django.views.decorators.debug import sensitive_post_parameters
from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from z_apps.actor import actor
from z_chat.files import FileRefused
from z_apps.authentication import IsMemberActor, MemberScopedThrottle, MemberTokenAuthentication
from z_apps.consent import ConsentGate
from z_devices.authentication import DeviceScopedThrottle, DeviceTokenAuthentication, IsOwner

from . import crypto, media, secrets, services
from .viewer import Viewer, from_request

NOT_FOUND = {"detail": "Note not found."}
SECRETS_OFF = {"code": "secrets_off", "detail": "Secret cards are not available right now."}
SECRET_EXPIRED = {"code": "secret_expired", "detail": "This Secret card was deleted."}


def _error(exc: Exception, viewer: Viewer | None = None) -> Response:
    if isinstance(exc, services.NoteRefused):
        body: dict[str, Any] = {exc.field: [exc.message]}
        if exc.code:
            body["code"] = exc.code
        return Response(body, status=status.HTTP_400_BAD_REQUEST)
    if isinstance(exc, services.NoteForbidden):
        return Response({"code": exc.code, "detail": exc.detail}, status=status.HTTP_403_FORBIDDEN)
    if isinstance(exc, services.NoteConflict):
        body = services.render(viewer, exc.note) if viewer is not None else None
        return Response({"code": "conflict", "detail": "Someone changed this note. Here is the newest copy.",
                         "note": body}, status=status.HTTP_409_CONFLICT)
    if isinstance(exc, services.NoteGone):
        return Response(SECRET_EXPIRED, status=status.HTTP_410_GONE)
    if isinstance(exc, (secrets.SecretsOffError, crypto.SecretsOff, crypto.SecretCryptoError)):
        return Response(SECRETS_OFF, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    if isinstance(exc, FileRefused):  # v1.8 attach rules / file_ref (BD5b): `{code, detail}` with the file's status
        return Response(exc.body(), status=exc.http_status())
    raise exc


HANDLED = (services.NoteRefused, services.NoteForbidden, services.NoteConflict, services.NoteGone,
           secrets.SecretsOffError, crypto.SecretsOff, crypto.SecretCryptoError, FileRefused)


class _NotesView(APIView):
    authentication_classes = [TokenAuthentication, DeviceTokenAuthentication, MemberTokenAuthentication]
    permission_classes = [IsOwner | IsMemberActor, ConsentGate]
    throttle_scope = "device_tasks"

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
        super().initial(request, *args, **kwargs)
        self.viewer = from_request(request)

    def note_body(self, note: Any) -> dict[str, Any]:
        return services.render(self.viewer, note)


def _flag(raw: Any) -> bool:
    return str(raw or "").strip().lower() in ("1", "true", "yes")


class NotesView(_NotesView):
    """GET /api/notes/?q&kind&scope&pinned&changed_since&cursor&limit · POST /api/notes/ (201; 200 on a retry)."""

    def get(self, request: Request) -> Response:
        params = request.query_params
        changed_since = None
        if params.get("changed_since"):
            changed_since = parse_datetime(params["changed_since"])
            if changed_since is None or changed_since.tzinfo is None:
                return Response({"changed_since": ["Send a date and time with its zone (ISO 8601)."]}, status=400)
        try:
            limit = int(params.get("limit") or services.LIST_DEFAULT)
        except ValueError:
            return Response({"limit": ["Send a number from 1 to 200."]}, status=400)
        try:
            page = services.list_notes(self.viewer, q=params.get("q", ""), kind=params.get("kind", ""),
                                       scope=params.get("scope", "all") or "all", pinned=_flag(params.get("pinned")),
                                       changed_since=changed_since, cursor=params.get("cursor") or None, limit=limit)
        except HANDLED as exc:
            return _error(exc, self.viewer)
        return Response(page)

    @method_decorator(sensitive_post_parameters())
    def dispatch(self, request: Any, *args: Any, **kwargs: Any) -> Any:
        return super().dispatch(request, *args, **kwargs)

    def post(self, request: Request) -> Response:
        try:
            note, created = services.create(self.viewer, request.data)
        except HANDLED as exc:
            return _error(exc, self.viewer)
        return Response(self.note_body(note), status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)


class NoteView(_NotesView):
    """GET / PATCH / DELETE /api/notes/<id>/."""

    def get(self, request: Request, note_id: int) -> Response:
        note = services.get_note(self.viewer, note_id)
        if note is None:
            return Response(NOT_FOUND, status=404)
        try:
            services.check_alive(note)
        except HANDLED as exc:
            return _error(exc, self.viewer)
        return Response(self.note_body(note))

    def patch(self, request: Request, note_id: int) -> Response:
        try:
            note = services.update(self.viewer, note_id, request.data)
        except HANDLED as exc:
            return _error(exc, self.viewer)
        if note is None:
            return Response(NOT_FOUND, status=404)
        return Response(self.note_body(note))

    def delete(self, request: Request, note_id: int) -> Response:
        try:
            found = services.delete(self.viewer, note_id)
        except HANDLED as exc:
            return _error(exc, self.viewer)
        if not found:
            return Response(NOT_FOUND, status=404)
        return Response(status=status.HTTP_204_NO_CONTENT)


class NoteItemView(_NotesView):
    """POST /api/notes/<id>/items/<item_id>/ {"done"}."""

    def post(self, request: Request, note_id: int, item_id: int) -> Response:
        try:
            note = services.tick(self.viewer, note_id, item_id, request.data)
        except HANDLED as exc:
            return _error(exc, self.viewer)
        if note is None:
            return Response(NOT_FOUND, status=404)
        return Response(self.note_body(note))


class NoteStateView(_NotesView):
    """PUT /api/notes/<id>/state/ {"pinned"} -> {"note_id", "pinned", "updated_at"}."""

    def put(self, request: Request, note_id: int) -> Response:
        try:
            state = services.set_pin(self.viewer, note_id, request.data)
        except HANDLED as exc:
            return _error(exc, self.viewer)
        if state is None:
            return Response(NOT_FOUND, status=404)
        return Response(state)


@method_decorator(sensitive_post_parameters(), name="dispatch")
class SecretView(_NotesView):
    """PUT /api/notes/<id>/secret/ {"fields", "expires", "after_view"} (creator) -> NoteJSON (never a value)."""

    def put(self, request: Request, note_id: int) -> Response:
        try:
            note = secrets.update_card(self.viewer, note_id, request.data)
        except HANDLED as exc:
            return _error(exc, self.viewer)
        if note is None:
            return Response(NOT_FOUND, status=404)
        return Response(self.note_body(note))


class _RevealThrottle(MemberScopedThrottle):
    """Per person (§4.5): a member's PC and phones share one bucket (`member-<id>`); the owner has `owner-<id>`."""

    def get_cache_key(self, request: Request, view: Any) -> str | None:
        try:
            who = actor(request)
        except PermissionDenied:
            return None
        if who.kind == "owner":
            ident = f"owner-{who.owner.pk}"
        elif who.member is not None:
            ident = f"member-{who.member.pk}"
        else:
            ident = self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


class SecretRevealHourly(_RevealThrottle):
    scope_attr = "throttle_scope_reveal"


class SecretRevealBurst(_RevealThrottle):
    scope_attr = "throttle_scope_reveal_burst"


@method_decorator(sensitive_post_parameters(), name="dispatch")
class SecretRevealView(_NotesView):
    """POST /api/notes/<id>/secret/reveal/ {"purpose", "field"?, "unlock"} -> {"fields", "hide_after_s",
    "clear_clipboard_after_s", "reveal_id"}, `Cache-Control: no-store`."""

    throttle_scope_reveal = "secret_reveal"
    throttle_scope_reveal_burst = "secret_reveal_burst"

    def get_throttles(self):  # type: ignore[no-untyped-def]
        return [*super().get_throttles(), SecretRevealHourly(), SecretRevealBurst()]

    def post(self, request: Request, note_id: int) -> Response:
        try:
            found = secrets.reveal(self.viewer, note_id, request.data)
        except HANDLED as exc:
            response = _error(exc, self.viewer)
            response["Cache-Control"] = "no-store"
            return response
        if found is None:
            return Response(NOT_FOUND, status=404)
        response = Response({"fields": found.fields, "hide_after_s": secrets.HIDE_AFTER_S,
                             "clear_clipboard_after_s": secrets.CLEAR_CLIPBOARD_AFTER_S,
                             "reveal_id": found.reveal_id})
        response["Cache-Control"] = "no-store"
        response["Pragma"] = "no-cache"
        return response


class SecretLogView(_NotesView):
    """GET /api/notes/<id>/secret/log/ -> who looked, newest first (200 max)."""

    def get(self, request: Request, note_id: int) -> Response:
        rows = secrets.reveal_log(self.viewer, note_id)
        if rows is None:
            return Response(NOT_FOUND, status=404)
        response = Response(rows)
        response["Cache-Control"] = "no-store"
        return response


# --- BD4 ink (§5) and BD5a files (§6) --------------------------------------------------------------------------------

NO_DRAWING = {"detail": "This note has no drawing."}
FILE_NOT_FOUND = {"detail": "That file isn't in this note."}


class NoteInkView(_NotesView):
    """PUT /api/notes/<id>/ink/ {"w", "h", "strokes", "thumb_b64", "png_file_id"?} -> NoteJSON · GET -> stroke JSON v1."""

    def get(self, request: Request, note_id: int) -> Response:
        strokes = media.get_ink(self.viewer, note_id)
        if strokes is None:
            note = services.get_note(self.viewer, note_id)
            return Response(NOT_FOUND if note is None else NO_DRAWING, status=404)
        response = Response(strokes)
        response["Cache-Control"] = "private, no-cache"
        return response

    def put(self, request: Request, note_id: int) -> Response:
        try:
            note = media.put_ink(self.viewer, note_id, request.data)
        except HANDLED as exc:
            return _error(exc, self.viewer)
        if note is None:
            return Response(NOT_FOUND, status=404)
        return Response(self.note_body(note))


class NoteInkThumbView(_NotesView):
    """GET /api/notes/<id>/ink/thumb/ -> the drawing's preview (image/jpeg or image/webp, <= 40 KB)."""

    def get(self, request: Request, note_id: int) -> Any:
        from django.http import HttpResponse

        found = media.get_thumb(self.viewer, note_id)
        if found is None:
            return Response(NOT_FOUND, status=404)
        data, mime = found
        response = HttpResponse(data, content_type=mime)
        response["Cache-Control"] = "private, no-cache"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class NoteFilesView(_NotesView):
    """POST /api/notes/<id>/files/ {"file_id"} | {"file_ref"} -> NoteJSON: the caller's own registration (under 1 hour
    old; a Drive upload 24 hours, ready first), or a copy of a ready Drive file the caller may open (BD5b)."""

    def post(self, request: Request, note_id: int) -> Response:
        try:
            note = media.add_file(self.viewer, note_id, request.data)
        except HANDLED as exc:
            return _error(exc, self.viewer)
        if note is None:
            return Response(NOT_FOUND, status=404)
        return Response(self.note_body(note))


class NoteFileView(_NotesView):
    """DELETE /api/notes/<id>/files/<file_id>/ -> NoteJSON (the file leaves the note and stops being shared)."""

    def delete(self, request: Request, note_id: int, file_id: Any) -> Response:
        try:
            note = media.remove_file(self.viewer, note_id, file_id)
        except HANDLED as exc:
            return _error(exc, self.viewer)
        if note is None:
            visible = services.get_note(self.viewer, note_id)
            return Response(NOT_FOUND if visible is None else FILE_NOT_FOUND, status=404)
        return Response(self.note_body(note))
