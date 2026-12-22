"""`/api/voice/` (v1.9 BE-09, specs/v19.md §8.2, §8.5). `POST command/` (VOICE-03, BD8) joins here in its own round."""
from django.urls import path

from . import views

app_name = "z_voice"

urlpatterns = [
    path("transcribe/", views.TranscribeView.as_view(), name="transcribe"),
    path("usage/", views.UsageView.as_view(), name="usage"),
    path("settings/", views.SettingsView.as_view(), name="settings"),
]
