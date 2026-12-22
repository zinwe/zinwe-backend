"""Member file routes (member-api F1–F8), mounted at /api/member/chat/files/ (a member session only).

v1.8 (DECISIONS L76(1), spec v18 §3.5–§3.7): F1 carries `send` and the `drive` block, F2 registers a Drive upload
(a phone or member web never keeps a file), F8 the Drive upload calls. PATCH and serve-ticket stay closed (holder-only,
member-api §3: no route until Q-M1 = A).
"""
from django.urls import path

from . import views

urlpatterns = [
    path("", views.MemberFilesView.as_view(), name="member-chat-files"),
    path("shared/", views.MemberSharedFilesView.as_view(), name="member-chat-files-shared"),
    path("search/", views.MemberFilesSearchView.as_view(), name="member-chat-files-search"),  # v1.8 F9
    path("<uuid:file_id>/", views.MemberFileView.as_view(), name="member-chat-file"),
    path("<uuid:file_id>/stop/", views.MemberFileStopView.as_view(), name="member-chat-file-stop"),
    path("<uuid:file_id>/ticket/", views.MemberFileTicketView.as_view(), name="member-chat-file-ticket"),
    path("<uuid:file_id>/thumb/", views.MemberFileThumbView.as_view(), name="member-chat-file-thumb"),
    path("<uuid:file_id>/drive/session/", views.MemberFileDriveView.as_view(action="session"),
         name="member-chat-file-drive-session"),
    path("<uuid:file_id>/drive/done/", views.MemberFileDriveView.as_view(action="done"),
         name="member-chat-file-drive-done"),
    path("<uuid:file_id>/drive/failed/", views.MemberFileDriveView.as_view(action="failed"),
         name="member-chat-file-drive-failed"),
]
