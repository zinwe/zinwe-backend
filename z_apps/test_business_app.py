"""
v2.0 server bits for the Business app and the legal version bumps (specs/v20.md V14 LEGAL-06, V15 BIZ-02 / BE-07).

V15 is the K8 gate and the K7 push routes as they stand: these tests pin the v2.0 rules so a later change can't drift.
- The version gate covers the owner routes the Business app calls, v2.0's new ones included, and only when
  `X-Zinwe-App` names the Business app (a web tab or a header-less call is never gated by its rule).
- Sign out in the app = `DELETE /api/push/device/` (exempt from the gate): that phone's push row goes, the shared owner
  token stays (every browser stays signed in). Sign out everywhere = `POST /api/auth/logout/`: the token and every
  owner push row go. A password change does the same (core §4.4 rows 9-10).
V14: the two legal versions are dates (`z_main.checks`); a bump asks owners (dashboard and Business app) and members
(phones, member web) once.
"""
from __future__ import annotations

from django.core.cache import cache
from django.core.checks import Error, Warning
from django.test import TestCase, override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_main.checks import legal_versions

from . import versions
from ._testing import make_company
from .models import AppVersionRule, PushDevice

BIZ_OLD = "zinwe_business/1.9.0 (android; 1)"
BIZ_NEW = "zinwe_business/2.0.0 (android; 200)"
PUSH = "/api/push/device/"


class _Case(TestCase):
    def setUp(self) -> None:
        cache.clear()
        versions.clear_cache()
        self.addCleanup(versions.clear_cache)
        self.c = make_company("acme")
        self.owner = self.c.owner

    def owner_api(self, app: str | None = BIZ_NEW, token: str | None = None) -> APIClient:
        api = APIClient()
        extra = {"HTTP_AUTHORIZATION": f"Token {token or self.c.owner_token}"}
        if app:
            extra["HTTP_X_ZINWE_APP"] = app
        api.credentials(**extra)
        return api

    def business_phone(self, install: str) -> None:
        r = self.owner_api().put(PUSH, {"app": "zinwe_business", "install_id": install, "fcm_token": f"t-{install}"},
                                 format="json")
        self.assertEqual(r.status_code, 200, r.content)


@override_settings(ZINWE_FCM_SENDER="stub")
class OwnerGateTests(_Case):
    ROUTES = (("get", "/api/auth/me/"), ("get", "/api/auth/usage/"), ("get", "/api/devices/share/targets/"),
              ("post", "/api/devices/members/app-invite/"), ("get", "/api/owner/today/"),
              ("post", "/api/auth/terms/accept/"), ("get", "/api/devices/members/"))

    def setUp(self) -> None:
        super().setUp()
        AppVersionRule.objects.create(app="zinwe_business", platform="android", min_version="2.0.0")
        versions.clear_cache()

    def test_an_old_business_app_gets_426_on_the_owner_routes(self) -> None:
        for method, path in self.ROUTES:
            r = getattr(self.owner_api(BIZ_OLD), method)(path, {}, format="json")
            self.assertEqual((r.status_code, r.json().get("code")), (426, "update_required"), path)

    def test_a_current_business_app_a_web_tab_and_no_header_go_through(self) -> None:
        for app in (BIZ_NEW, "web/1.0.0", None):
            for method, path in self.ROUTES:
                r = getattr(self.owner_api(app), method)(path, {}, format="json")
                self.assertNotEqual(r.status_code, 426, (app, path))

    def test_the_member_app_rule_never_gates_the_business_app(self) -> None:
        AppVersionRule.objects.filter(app="zinwe_business").delete()
        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="9.0")
        versions.clear_cache()
        self.assertEqual(self.owner_api(BIZ_OLD).get("/api/auth/usage/").status_code, 200)

    def test_sign_out_in_the_app_works_below_the_minimum_version(self) -> None:
        AppVersionRule.objects.filter(app="zinwe_business").update(min_version="")
        versions.clear_cache()
        self.business_phone("biz-1")
        AppVersionRule.objects.filter(app="zinwe_business").update(min_version="2.0.0")
        versions.clear_cache()
        r = self.owner_api(BIZ_OLD).delete(PUSH, {"app": "zinwe_business", "install_id": "biz-1"}, format="json")
        self.assertEqual(r.status_code, 204)
        self.assertFalse(PushDevice.objects.exists())


@override_settings(ZINWE_FCM_SENDER="stub")
class OwnerSignOutTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.business_phone("biz-1")
        self.business_phone("biz-2")

    def rows(self) -> set[str]:
        return set(PushDevice.objects.values_list("install_id", flat=True))

    def test_sign_out_in_the_app_keeps_the_shared_token(self) -> None:
        r = self.owner_api().delete(PUSH, {"app": "zinwe_business", "install_id": "biz-1"}, format="json")
        self.assertEqual(r.status_code, 204)
        self.assertEqual(self.rows(), {"biz-2"})
        self.assertTrue(Token.objects.filter(key=self.c.owner_token).exists())
        self.assertEqual(self.owner_api(None).get("/api/auth/me/").status_code, 200)  # the browser stays in

    def test_sign_out_everywhere_deletes_the_token_and_every_owner_phone(self) -> None:
        self.assertEqual(self.owner_api().post("/api/auth/logout/").status_code, 204)
        self.assertEqual(self.rows(), set())
        self.assertFalse(Token.objects.filter(user=self.owner).exists())
        self.assertEqual(self.owner_api(None).get("/api/auth/me/").status_code, 401)

    def test_a_password_change_signs_out_every_phone(self) -> None:
        r = self.owner_api().post("/api/auth/password/change/", {
            "current_password": "pw-12345678", "new_password": "a-new-Pass-9876"}, format="json")
        self.assertIn(r.status_code, (200, 204), r.content)
        self.assertEqual(self.rows(), set())
        self.assertFalse(Token.objects.filter(key=self.c.owner_token).exists())


class LegalVersionCheckTests(TestCase):
    def ids(self) -> list[str]:
        return [m.id for m in legal_versions()]

    def test_the_shipped_values_pass(self) -> None:
        self.assertEqual(legal_versions(), [])

    @override_settings(ZINWE_LEGAL_VERSION="2026-13-01")
    def test_a_bad_legal_version_is_an_error(self) -> None:
        self.assertEqual(self.ids(), ["z_main.E001"])
        self.assertIsInstance(legal_versions()[0], Error)

    def test_bad_member_consent_versions(self) -> None:
        for value in ("2026-1-5", "26-12-20", "v2", "2026-02-30", "2026-12-20T00:00"):
            with override_settings(ZINWE_MEMBER_CONSENT_VERSION=value):
                self.assertEqual(self.ids(), ["z_main.E002"], value)
        with override_settings(ZINWE_MEMBER_CONSENT_VERSION=" 2026-12-20 "):  # consent.current_version() strips
            self.assertEqual(self.ids(), [])

    @override_settings(ZINWE_MEMBER_CONSENT_VERSION="")
    def test_an_empty_member_version_is_a_warning(self) -> None:
        self.assertEqual(self.ids(), ["z_main.W002"])
        self.assertIsInstance(legal_versions()[0], Warning)


class LegalBumpTests(_Case):
    def test_a_terms_bump_asks_the_business_app_owner_once(self) -> None:
        from django.conf import settings

        type(self.owner).objects.filter(pk=self.owner.pk).update(terms_version=settings.ZINWE_LEGAL_VERSION)
        api = self.owner_api()
        self.assertFalse(api.get("/api/auth/me/").json()["terms"]["needs_acceptance"])
        with override_settings(ZINWE_LEGAL_VERSION="2026-12-20"):
            terms = api.get("/api/auth/me/").json()["terms"]
            self.assertEqual((terms["needs_acceptance"], terms["current_version"]), (True, "2026-12-20"))
            r = api.post("/api/auth/terms/accept/", {"accept_terms": True}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertFalse(api.get("/api/auth/me/").json()["terms"]["needs_acceptance"])
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.terms_version, "2026-12-20")

    def test_a_member_notice_bump_asks_every_phone_once(self) -> None:
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
        url = "/api/member/share/targets/"
        self.assertEqual(api.get(url).status_code, 200)
        with override_settings(ZINWE_MEMBER_CONSENT_VERSION="2026-12-20"):
            r = api.get(url)
            self.assertEqual((r.status_code, r.json()["code"]), (403, "consent_required"))
            self.assertEqual(api.get("/api/member/me/").status_code, 200)  # me/ still answers, to show the notice
            r = api.post("/api/member/consent/", {"version": "2026-12-20"}, format="json")
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual(api.get(url).status_code, 200)
