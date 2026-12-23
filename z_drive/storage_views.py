"""
The owner's Storage routes `/api/storage/*` (v1.8 FILE-03, spec v18 §3.9; items Z7a, Z7b, Z9).

Auth as `/api/drive/*`: the owner's `Token` only (never a cookie), `IsOwner`, `IsNotStaff`; the version gate covers
them (core §6 as amended by A10). Logic: `z_drive.storage`.
"""
from __future__ import annotations

from typing import Any

from django.http import Http404
from rest_framework import status as http
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle

from . import storage
from .views import _OwnerDriveView


class _StorageView(_OwnerDriveView):
    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, storage.StorageRefused):
            return Response(exc.body(), status=http.HTTP_400_BAD_REQUEST)
        if isinstance(exc, storage.TargetError):
            return Response(exc.payload, status=exc.status)
        return super().handle_exception(exc)

    def listed(self, request: Request, file_id: Any) -> Any:
        f = storage.find_listed(request.user, file_id)
        if f is None:
            raise Http404
        return f


class SummaryView(_StorageView):
    """GET /api/storage/summary/ -> totals, on_drive, on_pcs (+ moving), by_kind, google_quota (cached 10 min)."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "storage_list"

    def get(self, request: Request) -> Response:
        return Response(storage.summary(request.user))


class FilesView(_StorageView):
    """GET /api/storage/files/?q=&person=&chat=&task=&kind=&store=&state=&from=&to=&cursor=&limit= (keyset)."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "storage_list"

    def get(self, request: Request) -> Response:
        return Response(storage.list_files(request.user, request.query_params, request))


class MoveView(_StorageView):
    """POST /api/storage/files/<uuid>/move-to-drive/ -> 202 row; 409 drive_not_connected / already_on_drive /
    not_movable; 404 when it isn't listed."""

    def post(self, request: Request, file_id: Any) -> Response:
        f = storage.move_one(request.user, file_id)
        if f is None:
            raise Http404
        return Response(storage.one_row(request.user, f, request), status=http.HTTP_202_ACCEPTED)


class MoveManyView(_StorageView):
    """POST /api/storage/move-to-drive/ {"ids": [≤ 200]} -> {requested, skipped: [{id, code}]}."""

    def post(self, request: Request) -> Response:
        data = request.data if isinstance(request.data, dict) else {}
        return Response(storage.move_many(request.user, data.get("ids")))


class StopView(_StorageView):
    """POST /api/storage/files/<uuid>/stop/ -> 200 row: the original and every copy, `stopped_by = owner`."""

    def post(self, request: Request, file_id: Any) -> Response:
        f = storage.stop(request.user, self.listed(request, file_id))
        return Response(storage.one_row(request.user, f, request))


class TrashView(_StorageView):
    """POST /api/storage/files/<uuid>/trash-in-drive/ -> 200 row; 409 drive_not_connected / drive_not_ready /
    drive_disconnected / not_ours (Zinwe didn't upload it: an imported file) / drive_file_shared (another file in
    Zinwe uses that Drive file); 503 drive_unreachable (nothing changed)."""

    def post(self, request: Request, file_id: Any) -> Response:
        f = storage.trash_in_drive(request.user, self.listed(request, file_id))
        return Response(storage.one_row(request.user, f, request))


class ImportView(_StorageView):
    """POST /api/storage/import-drive/ {"drive_file_ids", "target"} -> 201 [FileJSON]; 400 not_picked (Should, Z9)."""

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "storage_list"

    def post(self, request: Request) -> Response:
        rows = storage.import_drive(request.user, request.data, request)
        return Response(rows, status=http.HTTP_201_CREATED)
