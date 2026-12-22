"""`/api/voice/` (v1.9 BE-09, specs/v19.md §8.2, §8.3 (VOICE-03, BD8), §8.5)."""
from django.urls import path

from . import views

app_name = "z_voice"

urlpatterns = [
    path("transcribe/", views.TranscribeView.as_view(), name="transcribe"),
    path("command/", views.CommandView.as_view(), name="command"),
    path("usage/", views.UsageView.as_view(), name="usage"),
    path("settings/", views.SettingsView.as_view(), name="settings"),
]
