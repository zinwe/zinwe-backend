"""Member chat file routes (member-api F1, F3–F6, v1.7), mounted at /api/member/chat/files/ (a member session only).

F2 (register) answers 403 files_need_pc on `POST files/` (Q-M1 B). PATCH and serve-ticket stay closed (holder-only,
member-api §3: no route until Q-M1 = A). v1.8 (`v2/be-drive`, DECISIONS L76(1)) replaces this file with its F1–F8.
"""
from django.urls import path

from . import member_views as views

urlpatterns = [
    path("", views.MemberFilesView.as_view(), name="member-chat-files"),
    path("<uuid:file_id>/", views.MemberFileView.as_view(), name="member-chat-file"),
    path("<uuid:file_id>/stop/", views.MemberFileStopView.as_view(), name="member-chat-file-stop"),
    path("<uuid:file_id>/ticket/", views.MemberFileTicketView.as_view(), name="member-chat-file-ticket"),
    path("<uuid:file_id>/thumb/", views.MemberFileThumbView.as_view(), name="member-chat-file-thumb"),
]
