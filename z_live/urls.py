"""`/api/live/` (contract core §3.1; member-api X3). The socket and the long-poll are served by `z_live.app`."""
from django.urls import path

from . import views

urlpatterns = [
    path("ticket/", views.TicketView.as_view(), name="live-ticket"),
    path("config/", views.ConfigView.as_view(), name="live-config"),
]
