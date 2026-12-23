"""`/api/member/` (contract `member-api.md` §3): member sign-in and sessions (S1–S9). Later lanes add their rows."""
from django.urls import include, path

from . import views, views_share, views_today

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
    # v1.8 BE-06 (member-api H1, specs/v18.md §3.11.1): the member's Home in one call.
    path("today/", views_today.MemberTodayView.as_view(), name="member-today"),
    # v1.8 (DECISIONS L76(1), member-api F1–F8): the member file routes, with Drive.
    path("chat/files/", include("z_chat.member_urls")),
    # v2.0 APP-09 / WA-01 (specs/v20.md V9): where a share from another app can go.
    path("share/targets/", views_share.MemberShareTargetsView.as_view(), name="member-share-targets"),
]
