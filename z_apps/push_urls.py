"""`/api/push/` (contract core §5.1, member-api X1–X2): phone push registration and settings."""
from django.urls import path

from . import push_views

urlpatterns = [
    path("device/", push_views.PushDeviceView.as_view(), name="push-device"),
    path("settings/", push_views.PushSettingsView.as_view(), name="push-settings"),
]
