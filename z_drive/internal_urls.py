"""`/api/internal/` (v1.8 FILE-04, spec v18 §3.7.3): the relay's loopback calls. Internal key only; nginx answers 404
for this prefix on every public server block."""
from django.urls import path

from . import internal

app_name = "z_internal"

urlpatterns = [
    path("drive/open/", internal.DriveOpenView.as_view(), name="drive-open"),
]
