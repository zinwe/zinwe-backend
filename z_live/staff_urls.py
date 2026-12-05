"""`/api/admin/live/` (contract core §7.1): staff's per-company live switch (admin console)."""
from django.urls import path

from . import views

urlpatterns = [
    path("companies/<int:owner_id>/", views.StaffLiveSwitchView.as_view(), name="live-staff-switch"),
]
