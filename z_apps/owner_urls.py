"""`/api/owner/` (v1.8, member-api M1 A6): owner-only routes the Business app calls; the owner's `Token` only."""
from django.urls import path

from . import views_today

urlpatterns = [
    # BE-06 (specs/v18.md §3.11.2): the team's day for the owner's Home (BIZ-03).
    path("today/", views_today.OwnerTodayView.as_view(), name="owner-today"),
]
