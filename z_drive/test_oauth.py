"""
Z2a (FILE-01, spec v18 §3.2, §3.3, §3.9.1, §10.1 "OAuth"): connect, callback, finish, disconnect, folders,
`GET /api/drive/`, `drive.changed`, the `drive_connected` analytics event, and who may call what.
"""
from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from z_analytics.models import Event
from z_apps.models import AppVersionRule
from z_chat.models import ChatFile
from z_devices.models import Member
from z_live.models import LiveEvent

from . import crypto, oauth
from ._testing import CLIENT_ID, PORTAL, REDIRECT, DriveCase
from .google import DRIVE_FILE_SCOPE, GoogleError
from .models import DriveConnection, DriveGrant, DriveRules

STORAGE = f"{PORTAL}/app/storage"


def no_secret(test: DriveCase, body: object) -> None:
    text = json.dumps(body)
    for secret in ("ya29.", "1//", "refresh_token", "access_token", "test-secret"):
        test.assertNotIn(secret, text)


class StartTests(DriveCase):
    def test_start_makes_a_hashed_single_state_and_the_exact_consent_url(self) -> None:
        r = self.owner_api().post("/api/drive/connect/")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(set(body), {"auth_url", "expires_in"})
        self.assertEqual(body["expires_in"], 600)
        url = urlsplit(body["auth_url"])
        self.assertEqual(f"{url.scheme}://{url.netloc}{url.path}", "https://accounts.google.com/o/oauth2/v2/auth")
        self.assertIn("scope=openid%20email%20https%3A%2F%2Fwww.googleapis.com%2Fauth%2Fdrive.file", url.query)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.assertEqual({k: q[k] for k in ("client_id", "redirect_uri", "response_type", "scope", "access_type",
                                            "prompt", "include_granted_scopes", "code_challenge_method",
                                            "login_hint")}, {
            "client_id": CLIENT_ID, "redirect_uri": REDIRECT, "response_type": "code",
            "scope": f"openid email {DRIVE_FILE_SCOPE}", "access_type": "offline", "prompt": "consent",
            "include_granted_scopes": "false", "code_challenge_method": "S256", "login_hint": self.owner.email,
        })
        self.assertGreaterEqual(len(q["state"]), 43)
        grant = DriveGrant.objects.get(owner=self.owner)
        self.assertEqual(grant.state_hash, hashlib.sha256(q["state"].encode()).hexdigest())
        self.assertFalse(DriveGrant.objects.filter(state_hash=q["state"]).exists())
        verifier = crypto.decrypt(grant.verifier_enc, crypto.grant_aad(grant.pk, "verifier"))
        expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        self.assertEqual(q["code_challenge"], expected)
        self.assertNotIn(verifier, body["auth_url"])
        # No broader scope anywhere in the code path.
        for scope in ("auth/drive ", "drive.readonly", "drive.metadata"):
            self.assertNotIn(scope, q["scope"] + " ")

    def test_start_is_throttled_per_owner(self) -> None:
        from django.core.cache import cache

        cache.clear()
        api = self.owner_api()
        codes = [api.post("/api/drive/connect/").status_code for _ in range(11)]
        self.assertEqual(codes[:10], [200] * 10)
        self.assertEqual(codes[10], 429)
        # Another owner has their own bucket.
        self.assertEqual(self.api(self.other.owner_token).post("/api/drive/connect/").status_code, 200)


class CallbackTests(DriveCase):
    def test_a_good_callback_parks_the_grant_encrypted_and_sends_the_owner_to_finish(self) -> None:
        state = self.start()["state"][0]
        r = APIClient().get("/api/drive/callback/", {"state": state, "code": "4/0Abc-code", "next": "https://evil.x"})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(r["Cache-Control"], "no-store")
        location = r["Location"]
        self.assertTrue(location.startswith(f"{STORAGE}?drive=finish&pending="), location)
        self.assertNotIn("evil", location)
        pending = parse_qs(urlsplit(location).query)["pending"][0]
        grant = DriveGrant.objects.get(owner=self.owner)
        self.assertEqual(grant.pending_hash, hashlib.sha256(pending.encode()).hexdigest())
        self.assertIsNotNone(grant.state_used_at)
        self.assertEqual(bytes(grant.verifier_enc), b"")  # used once, then gone
        self.assertEqual((grant.pending_sub, grant.pending_email), ("g-sub-1", "ananya@kitecrest.in"))
        self.assertEqual(crypto.decrypt(grant.pending_refresh_enc, crypto.grant_aad(grant.pk, "pending_refresh")),
                         "1//refresh-abc")
        self.assertNotIn(b"refresh-abc", bytes(grant.pending_refresh_enc))
        # The code swap used the PKCE verifier; the code never comes back to the browser.
        self.assertEqual(self.g.calls[0][0], "exchange_code")
        self.assertNotIn("4/0Abc-code", location)
        self.assertFalse(DriveConnection.objects.exists())  # nothing is connected before the owner taps Connect

    def test_unknown_reused_and_old_states_are_expired(self) -> None:
        self.assertEqual(self.callback("not-a-state")["drive_error"], ["expired"])
        self.assertEqual(self.callback("")["drive_error"], ["expired"])
        state = self.start()["state"][0]
        self.assertIn("pending", self.callback(state))
        self.assertEqual(self.callback(state)["drive_error"], ["expired"])  # single use
        state = self.start()["state"][0]
        DriveGrant.objects.filter(state_used_at__isnull=True).update(created_at=timezone.now() - timedelta(minutes=11))
        self.assertEqual(self.callback(state)["drive_error"], ["expired"])
        self.assertEqual(self.g.names().count("exchange_code"), 1)

    def test_the_state_is_single_use_even_under_a_race(self) -> None:
        state = self.start()["state"][0]
        grant = DriveGrant.objects.get(owner=self.owner)
        real_update = DriveGrant.objects.filter

        # The other request flipped state_used_at between our read and our UPDATE.
        def racing_filter(*args: object, **kwargs: object):  # type: ignore[no-untyped-def]
            qs = real_update(*args, **kwargs)
            if kwargs.get("state_used_at__isnull") is True:
                DriveGrant.objects.filter(pk=grant.pk).update(state_used_at=timezone.now())
            return qs

        with mock.patch.object(DriveGrant.objects, "filter", side_effect=racing_filter):
            self.assertEqual(self.callback(state)["drive_error"], ["expired"])
        self.assertNotIn("exchange_code", self.g.names())

    def test_cancelled_and_google_errors(self) -> None:
        state = self.start()["state"][0]
        self.assertEqual(self.callback(state, error="access_denied")["drive_error"], ["denied"])
        self.assertEqual(self.callback(state, error="access_denied")["drive_error"], ["expired"])  # consumed
        state = self.start()["state"][0]
        self.assertEqual(self.callback(state, error="server_error")["drive_error"], ["google_error"])
        self.g.code_error = GoogleError("invalid_grant", 400)
        self.assertEqual(self.callback(self.start()["state"][0])["drive_error"], ["google_error"])
        self.assertFalse(DriveGrant.objects.filter(pending_hash__isnull=False).exists())

    def test_a_grant_without_drive_file_is_refused_and_revoked(self) -> None:
        self.g.scope = "openid https://www.googleapis.com/auth/userinfo.email"  # the owner unticked Drive
        self.assertEqual(self.callback(self.start()["state"][0])["drive_error"], ["scope_missing"])
        self.assertEqual(self.g.revoked, ["1//refresh-abc"])
        self.assertFalse(DriveGrant.objects.filter(pending_hash__isnull=False).exists())

    def test_no_refresh_token_is_refused_and_revoked(self) -> None:
        self.g.refresh_token = None
        self.assertEqual(self.callback(self.start()["state"][0])["drive_error"], ["no_refresh"])
        self.assertEqual(self.g.revoked, ["ya29.access-1"])

    def test_a_bad_id_token_is_refused_and_revoked(self) -> None:
        for claims in ({"aud": "someone-else"}, {"iss": "https://evil.example"}, {"exp": 1},
                       {"email_verified": False}, {"sub": ""}):
            self.g.claims = claims
            self.g.revoked.clear()
            self.assertEqual(self.callback(self.start()["state"][0])["drive_error"], ["google_error"], claims)
            self.assertEqual(self.g.revoked, ["1//refresh-abc"], claims)

    def test_the_callback_reads_no_cookie_and_has_no_auth(self) -> None:
        from .views import CallbackView

        self.assertEqual(CallbackView().get_authenticators(), [])
        client = APIClient()
        client.force_login(self.other.owner)  # a session cookie of ANOTHER owner changes nothing
        state = self.start()["state"][0]
        r = client.get("/api/drive/callback/", {"state": state, "code": "c"})
        self.assertTrue(r["Location"].startswith(f"{STORAGE}?drive=finish"))
        self.assertEqual(DriveGrant.objects.get(owner=self.owner).pending_sub, "g-sub-1")

    def test_drive_off_redirects_with_off(self) -> None:
        state = self.start()["state"][0]
        with override_settings(ZINWE_DRIVE_REDIRECT_URI=""):
            self.assertEqual(self.callback(state)["drive_error"], ["off"])
        self.assertEqual(oauth.error_url("off"), f"{STORAGE}?drive_error=off")


class FinishTests(DriveCase):
    def test_finish_connects_makes_folders_rules_event_and_analytics(self) -> None:
        Member.objects.create(owner=self.owner, name="Gone", email="gone@acme.in", is_active=False)
        priya = Member.objects.create(owner=self.owner, name="Priya", email="priya@acme.in")
        pending = self.pending()
        with self.captureOnCommitCallbacks(execute=True):
            r = self.finish(pending)
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        no_secret(self, body)
        conn = DriveConnection.objects.get(owner=self.owner)
        self.assertEqual((conn.state, conn.google_sub, conn.google_email, conn.key_id),
                         ("connected", "g-sub-1", "ananya@kitecrest.in", "k1"))
        self.assertEqual(crypto.decrypt(conn.refresh_token_enc, crypto.conn_aad(self.owner.pk, "refresh_token")),
                         "1//refresh-abc")
        self.assertEqual(body["state"], "connected")
        self.assertEqual(body["google_email"], "ananya@kitecrest.in")
        self.assertEqual(body["folder"], {"name": "Zinwe",
                                          "url": f"https://drive.google.com/drive/folders/{conn.root_folder_id}"})
        self.assertEqual(body["connected_by"], {"name": self.owner.full_name})
        self.assertEqual(body["rules"], {"mode": "drive", "version": 1,
                                         "rules": [{"kinds": ["video"], "over_mb": 100, "then": "pc"}]})
        self.assertEqual(body["unreachable"], {"files": 0, "google_email": None})
        self.assertTrue(DriveRules.objects.filter(owner=self.owner).exists())
        # Folders: Zinwe in My Drive, Chat files and Task files inside it, with our appProperties.
        made = [args for name, args in self.g.calls if name == "create_folder"]
        self.assertEqual([(a[1], a[2]) for a in made], [("Zinwe", ""), ("Chat files", conn.root_folder_id),
                                                        ("Task files", conn.root_folder_id)])
        self.assertEqual(made[0][3], {"zinwe_root": str(self.owner.pk)})
        owner = str(self.owner.pk)
        self.assertEqual(self.g.files[conn.chat_folder_id]["appProperties"],
                         {"zinwe_folder": "chat", "zinwe_owner": owner})
        self.assertEqual(self.g.files[conn.task_folder_id]["appProperties"],
                         {"zinwe_folder": "task", "zinwe_owner": owner})
        self.assertEqual(self.g.files[conn.chat_folder_id]["parents"], [conn.root_folder_id])
        # The pending grant is used up: blobs wiped, finished.
        grant = DriveGrant.objects.get(owner=self.owner)
        self.assertIsNotNone(grant.finished_at)
        self.assertIsNone(grant.pending_refresh_enc)
        # drive.changed to the owner and every ACTIVE member, data per viewer.
        rows = {e.recipient: e.data for e in LiveEvent.objects.filter(type="drive.changed")}
        self.assertEqual(set(rows), {f"o{self.owner.pk}", f"m{self.c.member.pk}", f"m{priya.pk}"})
        self.assertEqual(rows[f"o{self.owner.pk}"], {"connected": True, "state": "connected", "files_send": "drive",
                                                    "rules_version": 1})
        self.assertEqual(rows[f"m{priya.pk}"], {"connected": True, "files_send": "drive", "rules_version": 1})
        # Analytics: no email, no names.
        event = Event.objects.get(name="drive_connected")
        self.assertEqual((event.actor_email, event.properties), ("", {"same_account": False}))

    def test_finish_twice_is_expired(self) -> None:
        pending = self.pending()
        self.assertEqual(self.finish(pending).status_code, 200)
        r = self.finish(pending)
        self.assertEqual((r.status_code, r.json()["code"]), (400, "pending_expired"))

    def test_unknown_and_old_pending_ids_are_expired_and_an_old_grant_is_revoked(self) -> None:
        for bad in ("nope", "", None, 5, "x" * 300):
            r = self.finish(bad)  # type: ignore[arg-type]
            self.assertEqual((r.status_code, r.json()["code"]), (400, "pending_expired"), bad)
        pending = self.pending()
        DriveGrant.objects.update(pending_expires_at=timezone.now() - timedelta(seconds=1))
        r = self.finish(pending)
        self.assertEqual((r.status_code, r.json()["code"]), (400, "pending_expired"))
        self.assertEqual(self.g.revoked, ["1//refresh-abc"])
        self.assertIsNone(DriveGrant.objects.get().pending_refresh_enc)
        self.assertFalse(DriveConnection.objects.exists())

    def test_an_attacker_started_flow_finished_by_the_victim_fails_and_is_revoked(self) -> None:
        # The attacker starts a connect in THEIR account and sends Google's link to the victim; the victim's browser
        # comes back with the pending id; the victim's dashboard calls finish with the VICTIM's token.
        attacker = self.api(self.other.owner_token)
        pending = self.pending(attacker)
        r = self.finish(pending, self.owner_api())
        self.assertEqual((r.status_code, r.json()["code"]), (403, "not_your_pending"))
        self.assertEqual(self.g.revoked, ["1//refresh-abc"])  # revoked at once
        self.assertFalse(DriveConnection.objects.exists())     # bound to nobody
        # The parked grant is gone for the attacker too.
        r = self.finish(pending, attacker)
        self.assertEqual((r.status_code, r.json()["code"]), (400, "pending_expired"))
        self.assertFalse(DriveConnection.objects.filter(owner=self.other.owner).exists())

    def test_finish_with_a_session_cookie_only_is_401(self) -> None:
        pending = self.pending()
        client = APIClient()
        client.force_login(self.owner)
        self.assertEqual(client.post("/api/drive/connect/finish/", {"pending": pending}, format="json").status_code,
                         401)
        self.assertEqual(client.get("/api/drive/").status_code, 401)
        self.assertFalse(DriveConnection.objects.exists())

    def test_reconnect_with_the_same_account_reuses_the_folders(self) -> None:
        self.connect()
        ids = DriveConnection.objects.values_list("root_folder_id", "chat_folder_id", "task_folder_id").get()
        self.owner_api().post("/api/drive/disconnect/")
        self.g.calls.clear()
        with self.captureOnCommitCallbacks(execute=True):
            body = self.connect()
        self.assertNotIn("create_folder", self.g.names())
        self.assertEqual(self.g.names().count("get_file"), 3)
        self.assertEqual(DriveConnection.objects.values_list("root_folder_id", "chat_folder_id",
                                                             "task_folder_id").get(), ids)
        self.assertEqual(body["state"], "connected")
        self.assertEqual(Event.objects.filter(name="drive_connected").first().properties, {"same_account": True})

    def test_a_trashed_or_deleted_folder_is_made_again(self) -> None:
        self.connect()
        conn = DriveConnection.objects.get()
        self.g.files[conn.chat_folder_id]["trashed"] = True
        del self.g.files[conn.task_folder_id]
        self.g.calls.clear()
        self.connect()
        made = [args[1] for name, args in self.g.calls if name == "create_folder"]
        self.assertEqual(made, ["Chat files", "Task files"])
        self.assertEqual(DriveConnection.objects.get().root_folder_id, conn.root_folder_id)

    def test_another_google_account_connects_with_new_folders_and_counts_unreachable_files(self) -> None:
        self.connect()
        old_root = DriveConnection.objects.get().root_folder_id
        ChatFile.objects.create(owner=self.owner, name="a.pdf", size=1, store="drive", drive_state="ready",
                                drive_sub="g-sub-1", drive_file_id="1AbCdEfGhIjK")
        self.g.sub, self.g.email, self.g.refresh_token = "g-sub-2", "ops@kitecrest.in", "1//refresh-two"
        with self.captureOnCommitCallbacks(execute=True):
            body = self.connect()
        conn = DriveConnection.objects.get()
        self.assertEqual((conn.google_sub, conn.previous_sub, conn.previous_email),
                         ("g-sub-2", "g-sub-1", "ananya@kitecrest.in"))
        self.assertNotEqual(conn.root_folder_id, old_root)
        self.assertEqual(body["unreachable"], {"files": 1, "google_email": "ananya@kitecrest.in"})
        self.assertEqual(body["google_email"], "ops@kitecrest.in")
        # The replaced account's refresh token is revoked after commit.
        self.assertIn("1//refresh-abc", self.g.revoked)
        # Back to the first account: its files open again, nothing unreachable.
        self.g.sub, self.g.email, self.g.refresh_token = "g-sub-1", "ananya@kitecrest.in", "1//refresh-three"
        self.assertEqual(self.connect()["unreachable"], {"files": 0, "google_email": None})

    def test_folders_failing_at_finish_still_connects(self) -> None:
        def broken_folder(*args: object) -> str:
            raise GoogleError("unreachable", 503)

        self.g.create_folder = broken_folder  # type: ignore[method-assign]
        with self.assertLogs("zinwe.drive", "WARNING"):
            body = self.connect()
        self.assertEqual(body["state"], "connected")
        self.assertIsNone(body["folder"])
        self.assertEqual(body["last_error"]["code"], "folders_failed")


class DisconnectTests(DriveCase):
    def test_disconnect_revokes_wipes_and_keeps_account_folders_and_rules(self) -> None:
        self.connect()
        self.owner_api().put("/api/drive/rules/", {"mode": "ask", "rules": []}, format="json")
        LiveEvent.objects.all().delete()
        r = self.owner_api().post("/api/drive/disconnect/")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        no_secret(self, body)
        self.assertEqual(body["state"], "disconnected")
        self.assertIsNone(body["folder"])
        self.assertEqual(self.g.revoked, ["1//refresh-abc"])
        conn = DriveConnection.objects.get()
        self.assertEqual((bytes(conn.refresh_token_enc), conn.access_token_enc), (b"", None))
        self.assertEqual(conn.google_sub, "g-sub-1")
        self.assertTrue(conn.root_folder_id and conn.chat_folder_id and conn.task_folder_id)
        self.assertIsNotNone(conn.disconnected_at)
        self.assertEqual(DriveRules.objects.get().mode, "ask")
        owner_row = LiveEvent.objects.get(type="drive.changed", recipient=f"o{self.owner.pk}")
        self.assertEqual(owner_row.data, {"connected": False, "state": "disconnected", "files_send": "none",
                                          "rules_version": 2})
        # Again: nothing to do, same answer.
        self.assertEqual(self.owner_api().post("/api/drive/disconnect/").json()["state"], "disconnected")
        self.assertEqual(self.g.revoked, ["1//refresh-abc"])

    def test_a_revoke_failure_is_logged_and_we_disconnect_anyway(self) -> None:
        self.connect()
        self.g.revoke_error = GoogleError("unreachable", 503)
        with self.assertLogs("zinwe.drive", "WARNING") as logs:
            r = self.owner_api().post("/api/drive/disconnect/")
        self.assertEqual(r.json()["state"], "disconnected")
        self.assertFalse(any("1//" in line for line in logs.output))
        self.assertEqual(bytes(DriveConnection.objects.get().refresh_token_enc), b"")

    def test_never_connected(self) -> None:
        r = self.owner_api().post("/api/drive/disconnect/")
        self.assertEqual((r.status_code, r.json()["state"]), (200, "never"))
        self.assertEqual(self.g.calls, [])


class StatusTests(DriveCase):
    def test_never_connected_status(self) -> None:
        body = self.owner_api().get("/api/drive/").json()
        self.assertEqual(body, {
            "enabled": True, "state": "never", "google_email": None, "connected_at": None, "connected_by": None,
            "folder": None, "last_error": None,
            "rules": {"mode": "drive", "version": 1, "rules": [{"kinds": ["video"], "over_mb": 100, "then": "pc"}]},
            "unreachable": {"files": 0, "google_email": None},
            "picker": {"enabled": False, "client_id": "", "api_key": "", "app_id": ""},
        })
        self.assertFalse(DriveRules.objects.exists())  # a read writes nothing

    def test_picker_is_on_only_with_all_its_settings(self) -> None:
        with override_settings(ZINWE_GOOGLE_PICKER_API_KEY="AIza-public", ZINWE_GOOGLE_APP_ID="123456789012"):
            self.assertEqual(self.owner_api().get("/api/drive/").json()["picker"],
                             {"enabled": True, "client_id": CLIENT_ID, "api_key": "AIza-public",
                              "app_id": "123456789012"})
        with override_settings(ZINWE_GOOGLE_PICKER_API_KEY="AIza-public"):
            self.assertFalse(self.owner_api().get("/api/drive/").json()["picker"]["enabled"])

    def test_drive_off_everywhere(self) -> None:
        with override_settings(ZINWE_DRIVE_TOKEN_KEYS=""):
            crypto._cache.update(raw=None, keys=None)
            api = self.owner_api()
            body = api.get("/api/drive/").json()
            self.assertEqual((body["enabled"], body["state"]), (False, "never"))
            for method, path, data in (("post", "/api/drive/connect/", None),
                                       ("post", "/api/drive/connect/finish/", {"pending": "x"}),
                                       ("post", "/api/drive/disconnect/", None),
                                       ("put", "/api/drive/rules/", {"mode": "pc", "rules": []})):
                r = getattr(api, method)(path, data, format="json")
                self.assertEqual((r.status_code, r.json()), (503, {"code": "drive_off",
                                                                   "detail": "Google Drive isn't available right now."}),
                                 path)
        self.assertEqual(self.g.calls, [])


class WhoMayCallTests(DriveCase):
    ROUTES = (("get", "/api/drive/"), ("post", "/api/drive/connect/"), ("post", "/api/drive/connect/finish/"),
              ("post", "/api/drive/disconnect/"), ("put", "/api/drive/rules/"))

    def test_pcs_members_staff_and_strangers_never_reach_owner_drive_routes(self) -> None:
        from rest_framework.authtoken.models import Token

        from z_auth.models import User

        staff = User.objects.create_superuser("ops@zinwe.local", "ops-12345678")
        callers = {"none": APIClient(), "device": self.api(self.c.device_token, "Device"),
                   "member": self.api(self.c.member_token, "Member"),
                   "staff": self.api(Token.objects.get_or_create(user=staff)[0].key)}
        for label, client in callers.items():
            for method, path in self.ROUTES:
                code = getattr(client, method)(path, {}, format="json").status_code
                self.assertIn(code, (401, 403), f"{label} {method} {path}")
        self.assertFalse(DriveGrant.objects.exists())

    def test_the_version_gate_covers_the_owner_routes_but_not_the_callback(self) -> None:
        from z_apps import versions

        AppVersionRule.objects.create(app="zinwe_business", platform="android", min_version="9.0")
        versions.clear_cache()
        old = {"HTTP_X_ZINWE_APP": "zinwe_business/1.8.0 (android; 1)"}
        api = self.owner_api()
        for method, path in self.ROUTES:
            r = getattr(api, method)(path, {}, format="json", **old)
            self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"), path)
        state = self.start()["state"][0]
        r = APIClient().get("/api/drive/callback/", {"state": state, "code": "c"}, **old)
        self.assertEqual(r.status_code, 302)
