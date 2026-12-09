"""`/api/admin/app-versions/` (contract core §6): staff's minimum / latest app version rules (admin console)."""
from django.urls import path

from . import views_versions

urlpatterns = [
    path("", views_versions.StaffAppVersionsView.as_view(), name="app-versions-staff"),
    path("<str:app>/<str:platform>/", views_versions.StaffAppVersionView.as_view(), name="app-version-staff"),
]
