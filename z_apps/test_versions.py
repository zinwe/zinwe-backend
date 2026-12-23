"""
BE-07 K8: minimum app version (contract `core.md` §6, §10.1 "Versions"; member-api X5).

Version compare, the `X-Zinwe-App` header, the 426 gate on owner and member routes (PC routes, the exempt routes and
staff routes never gated), `GET /api/app/version/`, staff CRUD (staff only, logged), and the live channel's 4426 at
the next ticket.
"""
from __future__ import annotations


from django.test import TestCase, override_settings
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_analytics.models import Event
from z_auth.models import User
from z_live import store, tickets
from z_live.test_live_app import Poll, _Case, outside_loop

from . import versions
from ._testing import make_company, make_session
from .models import AppVersionRule

ME = "/api/member/me/"
VERSION = "/api/app/version/"
STAFF = "/api/admin/app-versions/"
PHONE = "zinwe/1.7.0 (android; 42)"
STORE = "https://play.google.com/store/apps/details?id=io.zinwe.app"


def rule(app: str = "zinwe", platform: str = "android", min_version: str = "1.7.2", latest_version: str = "1.8.0",
         **extra: str) -> AppVersionRule:
    versions.clear_cache()
    row, _ = AppVersionRule.objects.update_or_create(app=app, platform=platform, defaults={
        "min_version": min_version, "latest_version": latest_version, "store_url": STORE, **extra})
    versions.clear_cache()
    return row


class CompareTests(TestCase):
    def test_versions_compare_as_up_to_four_numbers(self) -> None:
        p = versions.parse_version
        self.assertGreater(p("1.7.10"), p("1.7.9"))
        self.assertEqual(p("1.7"), p("1.7.0"))
        self.assertEqual(p("1.7.0.0"), (1, 7, 0, 0))
        self.assertLess(p("1.7.2"), p("1.7.2.1"))
        for bad in ("", "1.7.0-beta", "1.2.3.4.5", "v1.7", "1..7", None, 17, " "):
            self.assertIsNone(p(bad), bad)

    def test_header_forms(self) -> None:
        h = versions.parse_header
        self.assertEqual(h(PHONE), versions.AppHeader("zinwe", "1.7.0", "android", "42"))
        self.assertEqual(h("zinwe_business/1.7.0 (android; 17)"),
                         versions.AppHeader("zinwe_business", "1.7.0", "android", "17"))
        self.assertEqual(h("web/1.7.0"), versions.AppHeader("web", "1.7.0", "web", ""))
        self.assertEqual(h("extension/1.9.0"), versions.AppHeader("extension", "1.9.0", "chrome", ""))
        self.assertEqual(h("web/1.7.0 (Chrome)").platform, "chrome")
        self.assertEqual(h("zinwe/1.7.0").platform, "")
        for bad in (None, "", "zinwe", "/1.7.0", "Zinwe 1.7", "zinwe/1.7.0 (android; 42) trailing", "x" * 200):
            self.assertIsNone(h(bad), bad)

    def test_update_state(self) -> None:
        r = versions.Rule("zinwe", "android", "1.7.2", "1.8.0", STORE, "")
        self.assertEqual(versions.update_state(r, "1.7.1"), "required")
        self.assertEqual(versions.update_state(r, "1.7.2"), "suggested")
        self.assertEqual(versions.update_state(r, "1.8.0"), "none")
        self.assertEqual(versions.update_state(r, "2.0"), "none")
        self.assertEqual(versions.update_state(r, "1.7.0-beta"), "suggested")  # never locked out on a typo
        self.assertEqual(versions.update_state(None, "0.0.1"), "none")
        self.assertEqual(versions.update_state(versions.Rule("zinwe", "android", "", "", "", ""), "0.1"), "none")
        self.assertEqual(versions.update_state(versions.Rule("zinwe", "android", "", "1.8", "", ""), "1.7"),
                         "suggested")


class GateTests(TestCase):
    def setUp(self) -> None:
        self.c = make_company("acme")
        self.api = APIClient()
        rule()

    def call(self, method: str, path: str, auth: str | None = None, app: str | None = PHONE, **data: object):
        headers = {}
        if auth:
            headers["HTTP_AUTHORIZATION"] = auth
        if app is not None:
            headers["HTTP_X_ZINWE_APP"] = app
        return getattr(self.api, method)(path, data or None, format="json", **headers)

    def test_an_old_phone_gets_426_with_the_contract_body(self) -> None:
        r = self.call("get", ME, f"Member {self.c.member_token}", "zinwe/1.7.1 (android; 41)")
        self.assertEqual(r.status_code, 426)
        self.assertEqual(r.json(), {"code": "update_required", "detail": "Update Zinwe to keep going.",
                                    "min_version": "1.7.2", "latest_version": "1.8.0", "store_url": STORE})

    def test_a_current_phone_no_header_or_an_unreadable_version_goes_through(self) -> None:
        for app in ("zinwe/1.7.2 (android; 50)", "zinwe/1.9 (android; 60)", None, "zinwe/1.7.0-beta (android; 1)",
                    "garbage", "zinwe/1.0.0 (ios; 1)", "zinwe/1.0.0"):
            r = self.call("get", ME, f"Member {self.c.member_token}", app)
            self.assertEqual(r.status_code, 200, app)

    def test_staff_message_is_the_detail(self) -> None:
        rule(message="Zinwe 1.7.2 fixes sign-in. Update to keep going.")
        r = self.call("get", ME, f"Member {self.c.member_token}", "zinwe/1.0 (android; 1)")
        self.assertEqual(r.json()["detail"], "Zinwe 1.7.2 fixes sign-in. Update to keep going.")

    def test_owner_routes_are_gated_for_the_business_app(self) -> None:
        rule("zinwe_business", "android", "1.7.0", "")
        r = self.call("get", "/api/devices/members/", f"Token {self.c.owner_token}", "zinwe_business/1.6.9 (android; 9)")
        self.assertEqual((r.status_code, r.json()["latest_version"]), (426, "1.7.0"))
        ok = self.call("get", "/api/devices/members/", f"Token {self.c.owner_token}", "zinwe_business/1.7.0 (android; 9)")
        self.assertEqual(ok.status_code, 200)
        # The member app's rule never applies to the Business app.
        self.assertEqual(self.call("get", "/api/devices/members/", f"Token {self.c.owner_token}",
                                   "zinwe/1.0 (android; 1)").status_code, 426)
        AppVersionRule.objects.filter(app="zinwe").delete()
        versions.clear_cache()
        self.assertEqual(self.call("get", "/api/devices/members/", f"Token {self.c.owner_token}",
                                   "zinwe/1.0 (android; 1)").status_code, 200)

    def test_a_web_rule_reaches_an_old_dashboard_tab(self) -> None:
        rule("web", "web", "1.7.0", "1.7.0")
        r = self.call("get", "/api/devices/members/", f"Token {self.c.owner_token}", "web/1.6.0")
        self.assertEqual(r.status_code, 426)

    def test_pc_calls_are_never_gated(self) -> None:
        r = self.call("post", "/api/devices/heartbeat/", f"Device {self.c.device_token}", "zinwe/0.1 (android; 1)",
                      agent_version="1.7.0")
        self.assertNotEqual(r.status_code, 426)

    def test_windows_is_never_gated_here(self) -> None:
        AppVersionRule.objects.create(app="windows", platform="windows", min_version="9.0")
        versions.clear_cache()
        r = self.call("get", "/api/devices/members/", f"Token {self.c.owner_token}", "windows/1.7.0 (windows; 1)")
        self.assertEqual(r.status_code, 200)

    def test_the_exempt_routes_answer_an_old_app(self) -> None:
        old = "zinwe/1.0.0 (android; 1)"
        self.assertEqual(self.call("get", VERSION + "?app=zinwe&platform=android&version=1.0.0", None, old).status_code,
                         200)
        self.assertEqual(self.call("post", "/api/member/auth/logout/", f"Member {self.c.member_token}", old).status_code,
                         204)
        # GET on the logout path is not the exempt call (it is 405 after the gate, never a way round it).
        self.assertEqual(self.call("get", "/api/member/auth/logout/", None, old).status_code, 426)

    def test_staff_routes_and_preflight_are_never_gated(self) -> None:
        staff = User.objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True)
        token = Token.objects.create(user=staff).key
        rule("web", "web", "9.0", "")
        self.assertEqual(self.call("get", STAFF, f"Token {token}", "web/1.0").status_code, 200)
        self.assertNotEqual(self.call("options", ME, None, "zinwe/1.0 (android; 1)").status_code, 426)

    def test_the_live_ticket_answers_426(self) -> None:
        r = self.call("post", "/api/live/ticket/", f"Member {self.c.member_token}", "zinwe/1.7.1 (android; 41)")
        self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"))

    def test_a_saved_rule_counts_at_once_in_this_process(self) -> None:
        AppVersionRule.objects.all().delete()
        with override_settings(ZINWE_APP_VERSION_CACHE_S=600):
            versions.clear_cache()
            self.assertEqual(self.call("get", ME, f"Member {self.c.member_token}", "zinwe/1.0 (android; 1)").status_code,
                             200)
            staff = User.objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True)
            self.api.force_authenticate(staff)
            self.assertEqual(self.api.put(STAFF + "zinwe/android/", {"min_version": "1.5"}, format="json").status_code,
                             201)
            self.api.force_authenticate(None)
            self.assertEqual(self.call("get", ME, f"Member {self.c.member_token}", "zinwe/1.0 (android; 1)").status_code,
                             426)
        versions.clear_cache()


class PublicVersionTests(TestCase):
    def setUp(self) -> None:
        self.api = APIClient()

    def ask(self, query: str, **headers: str):
        return self.api.get(VERSION + query, **headers)

    def test_no_rule_means_no_update(self) -> None:
        r = self.ask("?app=zinwe&platform=android&version=1.0.0")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json(), {"app": "zinwe", "platform": "android", "min_version": "", "latest_version": "",
                                    "update": "none", "store_url": "", "message": "",
                                    "chat_client_ref_dedupe": True})  # core C49 / L78(1)
        self.assertEqual(r["Cache-Control"], "public, max-age=60")

    def test_required_suggested_none_and_unreadable(self) -> None:
        rule(message="New look")
        cases = {"1.7.1": "required", "1.7.2": "suggested", "1.8.0": "none", "1.7.0-beta": "suggested",
                 "": "suggested"}
        for version, want in cases.items():
            body = self.ask(f"?app=zinwe&platform=android&version={version}").json()
            self.assertEqual(body["update"], want, version)
        self.assertEqual({k: body[k] for k in ("min_version", "latest_version", "store_url", "message")},
                         {"min_version": "1.7.2", "latest_version": "1.8.0", "store_url": STORE, "message": "New look"})

    def test_needs_app_and_platform_and_takes_no_credential(self) -> None:
        self.assertEqual(self.ask("?platform=android").status_code, 400)
        self.assertEqual(self.ask("?app=zinwe").status_code, 400)
        r = self.ask("?app=zinwe&platform=android&version=1.0", HTTP_AUTHORIZATION="Token not-a-real-token")
        self.assertEqual(r.status_code, 200)  # no credential is read at all (X5 Pub)

    def test_windows_never_answers_required(self) -> None:
        AppVersionRule.objects.create(app="windows", platform="windows", min_version="9.0")
        versions.clear_cache()
        self.assertEqual(self.ask("?app=windows&platform=windows&version=1.0").json()["update"], "none")


class StaffTests(TestCase):
    def setUp(self) -> None:
        self.staff = User.objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True)
        self.api = APIClient()
        self.api.force_authenticate(self.staff)

    def test_staff_only(self) -> None:
        c = make_company("acme")
        for auth in (f"Token {c.owner_token}", f"Member {c.member_token}", f"Device {c.device_token}"):
            api = APIClient()
            api.credentials(HTTP_AUTHORIZATION=auth)
            self.assertIn(api.get(STAFF).status_code, (401, 403), auth)
            self.assertIn(api.put(STAFF + "zinwe/android/", {"min_version": "1.7.0"}, format="json").status_code,
                          (401, 403), auth)
        self.assertFalse(AppVersionRule.objects.exists())

    def test_create_update_list_and_log(self) -> None:
        r = self.api.put(STAFF + "zinwe/android/", {"min_version": "1.7.2", "latest_version": "1.8.0",
                                                    "store_url": STORE, "message": " Please update "}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual({k: r.json()[k] for k in ("app", "platform", "min_version", "latest_version", "message",
                                                   "updated_by")},
                         {"app": "zinwe", "platform": "android", "min_version": "1.7.2", "latest_version": "1.8.0",
                          "message": "Please update", "updated_by": "staff@zinwe.io"})
        r = self.api.put(STAFF + "zinwe/android/", {"min_version": "1.7.3", "latest_version": "1.8.0"}, format="json")
        self.assertEqual((r.status_code, r.json()["store_url"]), (200, ""))
        self.assertEqual(AppVersionRule.objects.count(), 1)
        listed = self.api.get(STAFF).json()
        self.assertEqual([(x["app"], x["min_version"]) for x in listed["results"]], [("zinwe", "1.7.3")])
        self.assertIn("zinwe_business", listed["apps"])
        self.assertNotIn("windows", listed["apps"])
        logs = Event.objects.filter(name="admin.app_version").order_by("id")
        self.assertEqual([(e.actor_email, e.properties["min_version"], e.properties["created"]) for e in logs],
                         [("staff@zinwe.io", "1.7.2", True), ("staff@zinwe.io", "1.7.3", False)])

    def test_refused_rules(self) -> None:
        bad = [
            ("windows/windows/", {"min_version": "1.0"}, "app"),
            ("chat/android/", {"min_version": "1.0"}, "app"),
            ("zinwe/symbian/", {"min_version": "1.0"}, "platform"),
            ("zinwe/android/", {"min_version": "1.7.0-beta"}, "min_version"),
            ("zinwe/android/", {"latest_version": "latest"}, "latest_version"),
            ("zinwe/android/", {"min_version": "1.8", "latest_version": "1.7"}, "latest_version"),
            ("zinwe/android/", {"store_url": "http://example.com/app"}, "store_url"),
            ("zinwe/android/", {"message": "x" * 201}, "message"),
        ]
        for path, body, field in bad:
            r = self.api.put(STAFF + path, body, format="json")
            self.assertEqual(r.status_code, 400, (path, body))
            self.assertIn(field, r.json(), (path, body, r.json()))
        self.assertFalse(AppVersionRule.objects.exists())


class LiveVersionTests(_Case):
    """core §6 "Live": the ticket answers 426 (Django); z_live refuses with 4426 only at the next ticket."""

    def phone_ticket(self, app: str = "zinwe/1.7.0 (android; 42)") -> str:
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token}", HTTP_X_ZINWE_APP=app)
        return api.post("/api/live/ticket/", {}, format="json").json()["ticket"]

    def test_the_ticket_carries_the_platform_and_a_renewal_keeps_it(self) -> None:
        data = tickets.read(self.phone_ticket())
        self.assertEqual((data["app"], data["v"], data["p"]), ("zinwe", "1.7.0", "android"))
        renewed = tickets.read(tickets.renew(data), tickets.POLL_MAX_AGE)
        self.assertEqual((renewed["app"], renewed["v"], renewed["p"]), ("zinwe", "1.7.0", "android"))
        self.assertNotIn("p", tickets.read(self.owner_ticket()))  # no header, no platform

    def test_the_handshake_and_poll_check_refuse_an_old_app_but_the_recheck_does_not(self) -> None:
        data = tickets.read(self.phone_ticket())
        self.assertIsNone(store.check(data))
        rule(min_version="1.7.1")
        refusal = store.check(data)
        self.assertEqual((refusal.code, refusal.reason), (4426, "update_required"))
        self.assertEqual(store.check_many([data]), [None])  # an open socket is not cut by a new minimum

    def test_a_socket_with_an_old_ticket_closes_4426(self) -> None:
        ticket = self.phone_ticket()
        rule(min_version="1.7.1")

        async def go() -> None:
            app = await self.started()
            ws = await self.connect(app, ticket)
            self.assertEqual(ws.close_code, 4426)

        self.go(go)

    def test_a_poll_with_an_old_ticket_answers_426(self) -> None:
        ticket = self.phone_ticket()

        async def go() -> None:
            app = await self.started()
            first = await Poll(app, ticket, after=app.watermark).result()  # the head, as a client starts
            self.assertEqual(first.status, 200)
            nxt = first.json()["next_ticket"]
            outside_loop(lambda: rule(min_version="1.7.1"))
            app.poll_sessions.clear()  # past the 60 s poll-session cache
            self.clock.t += 2
            late = await Poll(app, nxt, after=first.json()["cursor"]).result()
            self.assertEqual((late.status, late.json()["code"]), (426, "update_required"))

        self.go(go)

    def test_web_and_windows_tickets_are_not_refused(self) -> None:
        self.assertIsNone(store.check(tickets.read(self.owner_ticket())))
        rule("web", "web", "1.0", "")
        data = tickets.read(self.ticket(f"Token {self.c.owner_token}"))
        self.assertIsNone(store.check(data))  # no X-Zinwe-App on this ticket: never refused
        self.assertFalse(versions.ticket_refused("windows", "0.1", "windows"))


class SessionHelperTests(TestCase):
    def test_make_session_still_works_with_the_gate_on(self) -> None:  # fixtures need no header
        c = make_company("acme")
        rule()
        _, token = make_session(c.member)
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"Member {token}")
        self.assertEqual(api.get(ME).status_code, 200)
