"""`/api/member/` (contract `member-api.md` §3): member sign-in and sessions (S1–S9). Later lanes add their rows."""
from django.urls import path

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
]
