"""`/api/admin/customers/` (staff, v18 §3.13): the console's read-only Google Drive pill (CN1)."""
from django.urls import path

from . import views

urlpatterns = [
    path("<int:pk>/drive/", views.StaffCustomerDriveView.as_view(), name="admin-customer-drive"),
]
