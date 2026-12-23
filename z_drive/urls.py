"""`/api/drive/` (v18 §3.3, §3.5, §3.9.1): owner Token only, except the public OAuth callback."""
from django.urls import path

from . import views

app_name = "z_drive"

urlpatterns = [
    path("", views.DriveStatusView.as_view(), name="status"),
    path("connect/", views.ConnectView.as_view(), name="connect"),
    path("connect/peek/", views.PeekView.as_view(), name="peek"),  # core C48(a)
    path("connect/finish/", views.FinishView.as_view(), name="finish"),
    path("callback/", views.CallbackView.as_view(), name="callback"),
    path("disconnect/", views.DisconnectView.as_view(), name="disconnect"),
    path("rules/", views.RulesView.as_view(), name="rules"),
]
