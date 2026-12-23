"""Root URL configuration. Every API lives under the `api/` prefix."""
from django.contrib import admin
from django.urls import include, path

from z_apps.views_unread import UnreadView
from z_apps.views_versions import AppVersionView
from z_voice.views import OwnerUsageView

urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/", include("z_main.urls")),
    # v2.0 PLAN-02 / PLAN-04 (specs/v20.md V16): the plan usage readout, owner Token only (z_voice/usage.py).
    path("api/auth/usage/", OwnerUsageView.as_view(), name="auth-usage"),
    path("api/auth/", include("z_auth.urls")),
    path("api/payments/", include("z_payments.urls")),
    path("api/analytics/", include("z_analytics.urls")),
    path("api/devices/", include("z_devices.urls")),
    path("api/tasks/", include("z_devices.task_urls")),  # BE-02 v1.7: the one task API (T·D·M)
    path("api/chat/", include("z_chat.urls")),
    path("api/support/", include("z_support.urls")),
    path("api/admin/support/", include("z_support.staff_urls")),
    path("api/blog/", include("z_blog.urls")),
    path("api/admin/blog/", include("z_blog.staff_urls")),
    path("api/admin/forms/", include("z_forms.staff_urls")),
    path("api/admin/marketing/", include("z_marketing.staff_urls")),
    path("api/admin/versions/", include("z_versions.staff_urls")),
    path("api/marketing/", include("z_marketing.urls")),
    path("", include("z_blog.site_urls")),  # /blog pre-rendered for search engines
    path("", include("z_main.site_urls")),  # /robots.txt, /sitemap.xml, /sitemap-pages.xml
    path("api/admin/live/", include("z_live.staff_urls")),  # v1.7 BE-01: per-company live switch (core §7.1)
    # v1.7 BE-07: minimum app version rules (core §6), before the catch-all admin API.
    path("api/admin/app-versions/", include("z_apps.staff_urls")),
    path("api/admin/ai-voice/", include("z_voice.staff_urls")),  # v1.9 BD10: staff AI minutes (specs/v19.md §11)
    # v1.8 BE-05 (spec v18 §3.13, console CN1): a customer's Drive pill (state only: no names, no email, no ids).
    path("api/admin/customers/", include("z_drive.staff_urls")),
    path("api/admin/", include("z_adminapi.urls")),
    path("api/member/", include("z_apps.urls")),  # v1.7 BE-03: member apps (member-api.md §3)
    path("api/live/", include("z_live.urls")),  # v1.7 BE-01: live ticket + config (core §3.1, member-api X3)
    path("api/push/", include("z_apps.push_urls")),  # v1.7 BE-04: phone push (core §5.1, member-api X1-X2)
    path("api/app/version/", AppVersionView.as_view(), name="app-version"),  # v1.7 BE-07 (core §6, member-api X5)
    path("api/drive/", include("z_drive.urls")),  # v1.8 BE-05 Google Drive (owner Token only; spec v18 §3.3)
    path("api/storage/", include("z_drive.storage_urls")),  # v1.8 FILE-03 the owner's Storage page (spec v18 §3.9)
    path("api/internal/", include("z_drive.internal_urls")),  # v1.8 FILE-04 relay broker (internal key; nginx 404)
    path("api/owner/", include("z_apps.owner_urls")),  # v1.8 BE-06: owner-only Business app routes (v18 §3.11.2)
    path("api/notes/", include("z_notes.urls")),  # v1.9 BE-08: notes and Secret cards (T·D·M, specs/v19.md §3.4)
    path("api/voice/", include("z_voice.urls")),  # v1.9 BE-09: voice to text, commands, usage, settings (v19 §8)
    path("api/unread/", UnreadView.as_view(), name="unread"),  # v1.9 BD9: badge counts (T·M, specs/v19.md §3.4)
]

admin.site.site_header = "Zinwe admin"
admin.site.site_title = "Zinwe admin"
admin.site.index_title = "Back office"
