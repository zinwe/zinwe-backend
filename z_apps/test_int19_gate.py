"""
INT-19 (v1.8 + v1.9 backend join): the minimum app version gate (core §6, member-api X5) covers EVERY route either
lane added (v1.8 Drive, Storage, internal broker, member file routes F1-F9, search, drive jobs; v1.9 notes, ink,
note files, voice, unread, staff AI minutes) and every older one, by walking the real URL table: an old app gets 426
`update_required` on each method of each gated route before any view runs, and the exempt ones (core §6 list, the
OAuth callback, `/api/internal/`, staff `/api/admin/`, PC calls) never do. A new route can't skip the gate unnoticed.
"""
from __future__ import annotations

from django.test import TestCase
from django.urls import get_resolver
from rest_framework.test import APIClient

from . import versions
from .middleware import EXEMPT, EXEMPT_PREFIXES
from .models import AppVersionRule
from .test_auth_sweep import walk

OLD_PHONE = "zinwe/1.0.0 (android; 1)"
# Routes each lane added (v1.8 be-drive, v1.9 be-notes / be-core18): every one must be in the walked table.
ADDED = (
    "api/drive/", "api/drive/rules/", "api/drive/connect/peek/", "api/storage/files/", "api/storage/import-drive/",
    "api/internal/drive/open/", "api/member/chat/files/", "api/member/chat/files/search/",
    "api/chat/files/search/", "api/chat/files/drive-jobs/", "api/devices/chat/files/search/",
    "api/notes/", "api/notes/<int:note_id>/ink/", "api/notes/<int:note_id>/files/", "api/voice/transcribe/",
    "api/voice/command/", "api/voice/usage/", "api/voice/settings/", "api/unread/", "api/admin/ai-voice/",
    # v2.0 be-v20b (specs/v20.md §2.17): usage readout (V16), share-in targets (V9), app link email (V13).
    "api/auth/usage/", "api/member/share/targets/", "api/devices/share/targets/", "api/devices/members/app-invite/",
)


def _url(route_path: str) -> str:
    out, i = "/", 0
    while i < len(route_path):
        if route_path[i] == "<":
            j = route_path.index(">", i)
            conv = route_path[i + 1:j].split(":")[0] if ":" in route_path[i + 1:j] else "str"
            out += {"int": "1", "uuid": "7f0c1d2e-0000-4000-8000-000000000000"}.get(conv, "x")
            i = j + 1
        else:
            out += route_path[i]
            i += 1
    return out


class EveryRouteGateTests(TestCase):
    def setUp(self) -> None:
        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="9.0")
        versions.clear_cache()
        self.addCleanup(versions.clear_cache)
        self.routes = [r for r in walk(get_resolver().url_patterns) if r.path.startswith("api/") and r.cls]

    def test_the_added_routes_are_all_in_the_table(self) -> None:
        # Exact route strings (wave 14 finding 4): a prefix match let a renamed route (say `api/drive/rules/`) pass
        # as long as anything else lived under `api/drive/`.
        paths = {r.path for r in self.routes}
        for path in ADDED:
            self.assertIn(path, paths)

    def test_an_old_app_gets_426_on_every_gated_route_and_never_on_an_exempt_one(self) -> None:
        client = APIClient()
        checked = 0
        for route in self.routes:
            path = _url(route.path)
            for method in route.methods:
                exempt = (method.upper(), path) in EXEMPT or path.startswith(EXEMPT_PREFIXES)
                r = getattr(client, method)(path, {}, format="json", HTTP_X_ZINWE_APP=OLD_PHONE)
                code = r.json().get("code") if r.get("Content-Type", "").startswith("application/json") else None
                if exempt:
                    self.assertNotEqual(code, "update_required", (method, path))
                else:
                    self.assertEqual((r.status_code, code), (426, "update_required"), (method, path))
                    checked += 1
        self.assertGreater(checked, 300)

    def test_a_pc_is_never_gated(self) -> None:
        """Every route a PC may call (its `authentication_classes` take a Device token), every method: a PC call is
        never answered 426, whatever its X-Zinwe-App says (the Windows app keeps `AgentRelease.required`)."""
        from z_devices.authentication import DeviceTokenAuthentication

        client = APIClient()
        pc_routes = [r for r in self.routes
                     if DeviceTokenAuthentication in (getattr(r.cls, "authentication_classes", None) or ())]
        checked = 0
        for route in pc_routes:
            path = _url(route.path)
            for method in route.methods:
                r = getattr(client, method)(path, {}, format="json", HTTP_X_ZINWE_APP=OLD_PHONE,
                                            HTTP_AUTHORIZATION="Device nope")
                self.assertNotEqual(r.status_code, 426, (method, path))
                checked += 1
        self.assertIn("api/notes/", {r.path for r in pc_routes})
        self.assertGreater(checked, 80)  # 84 at the v1.8 + v1.9 join
