"""
The minimum app version gate (BE-07, contract `core.md` §6): an `/api/` call whose `X-Zinwe-App` version is below the
staff rule for that app and platform gets **426** `{"code": "update_required", "detail", "min_version",
"latest_version", "store_url"}` before any view runs.

One middleware rather than a permission on each view, so every owner and member route the apps call is covered,
including views that set their own `permission_classes` (core §6 allows either). Never gated:
- no header, an unknown app, no rule, a `windows` header (core §6: old web tabs and today's Windows app send none);
- PC calls (`Authorization: Device …`): the Windows app keeps `AgentRelease.required` (lead: device routes ungated);
- `GET /api/app/version/`, `POST /api/member/auth/logout/`, `DELETE /api/push/device/` (core §6), so an old app can
  still learn what to do, sign out and stop its pushes;
- `GET /api/drive/callback/` (v1.8, spec v18 §3.13): Google's OAuth redirect, a browser page load, never an app call;
- staff routes `/api/admin/…` (the console that edits the rules must never lock itself out with a `web` rule);
- CORS preflight (`OPTIONS`).
"""
from __future__ import annotations

from typing import Any, Callable

from django.http import HttpRequest, HttpResponse, JsonResponse

from . import versions

HEADER = "HTTP_X_ZINWE_APP"
EXEMPT: set[tuple[str, str]] = {
    ("GET", "/api/app/version/"),
    ("POST", "/api/member/auth/logout/"),
    ("DELETE", "/api/push/device/"),
    # v1.8 (spec v18 §3.13): Google's OAuth redirect lands here in a browser, never from an app.
    ("GET", "/api/drive/callback/"),
}
EXEMPT_PREFIXES = ("/api/admin/", "/api/internal/")  # v1.8: the relay's loopback broker (spec v18 §3.7.3)


def is_gated(request: HttpRequest) -> bool:
    path = request.path_info or ""
    if not path.startswith("/api/") or request.method == "OPTIONS":
        return False
    if (request.method, path) in EXEMPT or path.startswith(EXEMPT_PREFIXES):
        return False
    auth = request.META.get("HTTP_AUTHORIZATION", "")
    return not auth[:7].lower() == "device "


class AppVersionGate:
    def __init__(self, get_response: Callable[[HttpRequest], Any]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        raw = request.META.get(HEADER)
        if raw and is_gated(request):
            body = versions.refusal(versions.parse_header(raw))
            if body is not None:
                return JsonResponse(body, status=426)
        return self.get_response(request)
