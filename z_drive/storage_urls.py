"""`/api/storage/` (v1.8 FILE-03, spec v18 §3.9): the owner's Storage page, owner Token only."""
from django.urls import path

from . import storage_views as views

app_name = "z_storage"

urlpatterns = [
    path("summary/", views.SummaryView.as_view(), name="summary"),
    path("files/", views.FilesView.as_view(), name="files"),
    path("files/<uuid:file_id>/move-to-drive/", views.MoveView.as_view(), name="move"),
    path("files/<uuid:file_id>/stop/", views.StopView.as_view(), name="stop"),
    path("files/<uuid:file_id>/trash-in-drive/", views.TrashView.as_view(), name="trash"),
    path("move-to-drive/", views.MoveManyView.as_view(), name="move-many"),
    path("import-drive/", views.ImportView.as_view(), name="import"),
]
