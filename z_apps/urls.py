"""`/api/member/` (contract `member-api.md` §3): every route of a member session (phone app, member web).

S1–S9 sign-in and sessions (K2); P1–P3 picture, P6 Help, C1–C10 team chat, A1–A3 admin chat and F1, F3–F6 chat files
(v1.7, be-mchat, DECISIONS L86). Later lanes add their rows; each row is in `z_apps/test_auth_sweep.py` ROUTE_KINDS.
"""
from django.urls import include, path

from z_devices import member_views as device_member

from . import views

urlpatterns = [
    path("auth/code/", views.CodeRequestView.as_view(), name="member-auth-code"),
    path("auth/verify/", views.VerifyView.as_view(), name="member-auth-verify"),
    path("auth/select/", views.SelectView.as_view(), name="member-auth-select"),
    path("auth/logout/", views.LogoutView.as_view(), name="member-auth-logout"),
    path("me/", views.MeView.as_view(), name="member-me"),
    path("sessions/", views.SessionsView.as_view(), name="member-sessions"),
    path("sessions/sign-out-all/", views.SignOutAllView.as_view(), name="member-sessions-sign-out-all"),
    path("sessions/<uuid:session_id>/", views.SessionView.as_view(), name="member-session"),
    path("consent/", views.ConsentView.as_view(), name="member-consent"),
    # v1.7 be-mchat (member-api P1–P3, P6, A1–A3): picture, Help, the admin chat.
    path("me/picture/", device_member.MemberMePictureView.as_view(), name="member-me-picture"),
    path("issues/", device_member.MemberIssueView.as_view(), name="member-issues"),
    path("admin-chat/", device_member.MemberAdminChatView.as_view(), name="member-admin-chat"),
    path("admin-chat/read/", device_member.MemberAdminChatReadView.as_view(), name="member-admin-chat-read"),
    # v1.7 be-mchat (member-api F1, F3–F6, C1–C10): chat files, then team chat (`files/` before `<int:id>/`).
    path("chat/files/", include("z_chat.member_urls")),
    path("chat/", include("z_chat.member_chat_urls")),
]
