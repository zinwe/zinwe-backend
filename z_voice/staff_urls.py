"""`/api/admin/ai-voice/` (v1.9 BD10, specs/v19.md §11): staff's AI minutes page. Numbers only, never text."""
from django.urls import path

from . import staff_views

urlpatterns = [
    path("", staff_views.StaffAiVoiceView.as_view(), name="ai-voice-staff"),
    path("health/", staff_views.StaffAiVoiceHealthView.as_view(), name="ai-voice-health"),
    path("<int:owner_id>/extra/", staff_views.StaffAiVoiceExtraView.as_view(), name="ai-voice-extra"),
]
