"""
BE-03 K2: the signed-in member (S4–S9), the owner's session routes and app access switch (contract `core.md` §4.3,
§4.4 paths 1–4 and 13; `member-api.md` T-SIGN, T-PRIV), and the hourly clean-up (core §8).
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from z_devices.models import Member

from . import services
from ._testing import make_company, make_session
from .models import IDLE_DAYS, MemberAppAccess, MemberPick, MemberSession

ME = "/api/member/me/"
SESSIONS = "/api/member/sessions/"
SIGN_OUT_ALL = "/api/member/sessions/sign-out-all/"
LOGOUT = "/api/member/auth/logout/"


def owner_url(member_id: int, rest: str = "") -> str:
    return f"/api/devices/members/{member_id}/sessions/{rest}"


class _Case(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.c = make_company("acme")
        self.phone = MemberSession.objects.get(member=self.c.member)
        self.web, self.web_token = make_session(self.c.member, platform="web", app="zinwe", device_name="Chrome")
        self.client = APIClient()

    def as_member(self, token: str) -> APIClient:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Member {token}")
        return client

    def as_owner(self) -> APIClient:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        return client

    def assert_signed_out(self, token: str, code: str = "session_revoked") -> None:
        response = self.as_member(token).get(ME)
        self.assertEqual(response.status_code, 401, response.content)
        self.assertEqual(response.json()["code"], code)


class MeTests(_Case):
    def test_me_shape_and_v17_values(self) -> None:
        response = self.as_member(self.c.member_token).get(ME)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(set(body), {"member", "company", "session", "features", "push", "consent", "files_send",
                                     "work_tab"})
        self.assertEqual(body["member"]["id"], self.c.member.pk)
        self.assertEqual(body["company"], {"name": services.company_name(self.c.owner), "owner_first_name": "Ananya"})
        self.assertEqual(body["session"]["id"], str(self.phone.pk))
        self.assertTrue(body["session"]["current"])
        self.assertIn("team_chat", body["features"])
        self.assertEqual(body["files_send"], "none")  # core §4.3: always "none" in v1.7 (R4)
        # v2.0 V5 / V6: the Work tab is on with the work hours module (the businesses plan has it).
        self.assertEqual(body["work_tab"], {"enabled": True, "alerts": True, "ask": True})
        self.assertEqual(body["push"], {"enabled": False})
        self.assertFalse(body["consent"]["needs_acceptance"])

    def test_owner_and_pc_tokens_are_refused(self) -> None:
        for header in (f"Token {self.c.owner_token}", f"Device {self.c.device_token}"):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=header)
            self.assertEqual(client.get(ME).status_code, 401)


class MemberSessionsTests(_Case):
    def test_list_marks_current_and_hides_dead_sessions(self) -> None:
        dead, _ = make_session(self.c.member, device_name="Old phone")
        MemberSession.objects.filter(pk=dead.pk).update(revoked_at=timezone.now())
        idle, _ = make_session(self.c.member, device_name="Idle phone")
        MemberSession.objects.filter(pk=idle.pk).update(last_used_at=timezone.now() - timedelta(days=IDLE_DAYS + 1))
        rows = self.as_member(self.c.member_token).get(SESSIONS).json()
        self.assertEqual({r["id"] for r in rows}, {str(self.phone.pk), str(self.web.pk)})
        self.assertEqual({r["id"]: r["current"] for r in rows},
                         {str(self.phone.pk): True, str(self.web.pk): False})
        self.assertNotIn("last_ip", rows[0])

    def test_logout_signs_out_this_device_only(self) -> None:
        response = self.as_member(self.c.member_token).post(LOGOUT)
        self.assertEqual(response.status_code, 204)
        self.phone.refresh_from_db()
        self.assertEqual(self.phone.revoke_reason, "signed_out")
        self.assert_signed_out(self.c.member_token)
        self.assertEqual(self.as_member(self.web_token).get(ME).status_code, 200)

    def test_delete_one_session(self) -> None:
        response = self.as_member(self.c.member_token).delete(f"{SESSIONS}{self.web.pk}/")
        self.assertEqual(response.status_code, 204)
        self.assert_signed_out(self.web_token)
        self.assertEqual(self.as_member(self.c.member_token).get(ME).status_code, 200)

    def test_another_members_session_is_404(self) -> None:
        other = make_company("other")
        other_session = MemberSession.objects.get(member=other.member)
        teammate = Member.objects.create(owner=self.c.owner, name="Priya", email="priya@acme.in")
        mate_session, mate_token = make_session(teammate)
        for target in (other_session, mate_session):
            response = self.as_member(self.c.member_token).delete(f"{SESSIONS}{target.pk}/")
            self.assertEqual(response.status_code, 404)
        self.assertEqual(self.as_member(other.member_token).get(ME).status_code, 200)
        self.assertEqual(self.as_member(mate_token).get(ME).status_code, 200)

    def test_sign_out_everywhere(self) -> None:
        third, third_token = make_session(self.c.member)
        response = self.as_member(self.c.member_token).post(SIGN_OUT_ALL, {"keep_current": True}, format="json")
        self.assertEqual(response.json(), {"signed_out": 2})
        self.assertEqual(self.as_member(self.c.member_token).get(ME).status_code, 200)
        self.assert_signed_out(self.web_token)
        self.assert_signed_out(third_token)
        response = self.as_member(self.c.member_token).post(SIGN_OUT_ALL, {}, format="json")
        self.assertEqual(response.json(), {"signed_out": 1})
        self.assert_signed_out(self.c.member_token)
        self.assertEqual(set(MemberSession.objects.filter(member=self.c.member).values_list("revoke_reason",
                                                                                            flat=True)),
                         {"signed_out_all"})

    def test_signing_out_works_while_consent_is_pending(self) -> None:
        session, token = make_session(self.c.member, consent_version="", consent_at=None)
        client = self.as_member(token)
        self.assertEqual(client.get(SESSIONS).status_code, 200)
        self.assertEqual(client.post(SIGN_OUT_ALL, {"keep_current": True}, format="json").status_code, 200)
        self.assertEqual(client.post(LOGOUT).status_code, 204)


class OwnerSessionTests(_Case):
    def test_owner_lists_without_current_or_ip(self) -> None:
        rows = self.as_owner().get(owner_url(self.c.member.pk)).json()
        self.assertEqual({r["id"] for r in rows}, {str(self.phone.pk), str(self.web.pk)})
        for row in rows:
            self.assertNotIn("current", row)
            self.assertNotIn("last_ip", row)

    def test_owner_signs_out_one_and_all(self) -> None:
        response = self.as_owner().delete(owner_url(self.c.member.pk, f"{self.web.pk}/"))
        self.assertEqual(response.status_code, 204)
        self.web.refresh_from_db()
        self.assertEqual(self.web.revoke_reason, "owner_signed_out")
        self.assert_signed_out(self.web_token)
        response = self.as_owner().post(owner_url(self.c.member.pk, "sign-out-all/"))
        self.assertEqual(response.json(), {"signed_out": 1})
        self.assert_signed_out(self.c.member_token)

    def test_another_owners_member_is_404(self) -> None:
        other = make_company("other")
        session = MemberSession.objects.get(member=other.member)
        client = self.as_owner()
        self.assertEqual(client.get(owner_url(other.member.pk)).status_code, 404)
        self.assertEqual(client.delete(owner_url(other.member.pk, f"{session.pk}/")).status_code, 404)
        self.assertEqual(client.post(owner_url(other.member.pk, "sign-out-all/")).status_code, 404)
        # A session uuid of another member under one's own member: 404 too.
        self.assertEqual(client.delete(owner_url(self.c.member.pk, f"{session.pk}/")).status_code, 404)
        self.assertEqual(self.as_member(other.member_token).get(ME).status_code, 200)

    def test_member_and_pc_tokens_cannot_use_owner_routes(self) -> None:
        for header in (f"Member {self.c.member_token}", f"Device {self.c.device_token}"):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=header)
            self.assertIn(client.get(owner_url(self.c.member.pk)).status_code, (401, 403))


class AppAccessTests(_Case):
    def patch(self, data: dict) -> Any:
        return self.as_owner().patch(f"/api/devices/members/{self.c.member.pk}/", data, format="json")

    def test_member_json_carries_app_access_and_sessions(self) -> None:
        listed = {m["id"]: m for m in self.as_owner().get("/api/devices/members/").json()}
        self.assertEqual((listed[self.c.member.pk]["app_access"], listed[self.c.member.pk]["app_sessions"]),
                         (True, 2))

    def test_member_json_splits_sessions_by_kind(self) -> None:
        # core C48(c) (DECISIONS L73(2)): phone = android/ios; member web and the Chrome extension are browsers; dead
        # sessions (revoked, idle) count in neither, and phone + browser always equals app_sessions.
        make_session(self.c.member, platform="chrome", app="extension", device_name="Chrome extension")
        make_session(self.c.member, platform="ios", device_name="iPhone")
        make_session(self.c.member, platform="android", revoked_at=timezone.now())
        make_session(self.c.member, platform="web", last_used_at=timezone.now() - timedelta(days=IDLE_DAYS + 1))
        listed = {m["id"]: m for m in self.as_owner().get("/api/devices/members/").json()}
        row = listed[self.c.member.pk]
        self.assertEqual(row["sessions_by_kind"], {"phone": 2, "browser": 2})
        self.assertEqual(row["app_sessions"], 4)
        response = self.patch({"role": ""})  # the one-member answer works its own summary out
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["sessions_by_kind"], {"phone": 2, "browser": 2})

    def test_a_member_without_sessions_has_zero_of_each_kind(self) -> None:
        MemberSession.objects.filter(member=self.c.member).delete()
        listed = {m["id"]: m for m in self.as_owner().get("/api/devices/members/").json()}
        self.assertEqual((listed[self.c.member.pk]["app_sessions"], listed[self.c.member.pk]["sessions_by_kind"]),
                         (0, {"phone": 0, "browser": 0}))

    def test_off_signs_out_every_phone_and_refuses_sign_in_pc_keeps_working(self) -> None:
        response = self.patch({"app_access": False})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["app_access"], response.json()["app_sessions"]), (False, 0))
        self.assertEqual(response.json()["sessions_by_kind"], {"phone": 0, "browser": 0})
        for token in (self.c.member_token, self.web_token):
            self.assert_signed_out(token, "app_access_off")
        self.assertEqual(set(MemberSession.objects.filter(member=self.c.member).values_list("revoke_reason",
                                                                                            flat=True)),
                         {"app_access_off"})
        row = MemberAppAccess.objects.get(member=self.c.member)
        self.assertEqual((row.enabled, row.changed_by_id), (False, self.c.owner.pk))
        with self.assertRaises(services.SignInError) as ctx:
            services._pick_or_sign_in(self.c.member.email, services.ClientInfo(), "code", None)
        self.assertEqual(ctx.exception.code, "app_access_off")
        # The member's PC is untouched (app access is about phones and the member web).
        pc = APIClient()
        pc.credentials(HTTP_AUTHORIZATION=f"Device {self.c.device_token}")
        self.assertEqual(pc.get("/api/devices/messages/").status_code, 200)

    def test_on_again_only_allows_signing_in(self) -> None:
        self.patch({"app_access": False})
        response = self.patch({"app_access": True})
        self.assertTrue(response.json()["app_access"])
        self.assert_signed_out(self.c.member_token)  # revoked sessions stay revoked
        result = services._pick_or_sign_in(self.c.member.email, services.ClientInfo(), "code", None)
        self.assertIsNotNone(result.session)

    def test_role_still_works_alone_and_an_empty_patch_is_400(self) -> None:
        response = self.patch({"role": "designer"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["role"], "designer")
        self.assertTrue(response.json()["app_access"])
        self.assertEqual(self.patch({}).status_code, 400)
        self.assertEqual(self.patch({"role": "astronaut"}).status_code, 400)


class CleanupTests(_Case):
    def test_old_sessions_and_picks_are_deleted(self) -> None:
        now = timezone.now()
        old_revoked, _ = make_session(self.c.member)
        MemberSession.objects.filter(pk=old_revoked.pk).update(revoked_at=now - timedelta(days=31))
        recent_revoked, _ = make_session(self.c.member)
        MemberSession.objects.filter(pk=recent_revoked.pk).update(revoked_at=now - timedelta(days=5))
        long_idle, _ = make_session(self.c.member)
        MemberSession.objects.filter(pk=long_idle.pk).update(last_used_at=now - timedelta(days=IDLE_DAYS + 31))
        MemberPick.objects.create(email="a@b.in", member_ids=[1], expires_at=now, created_at=now - timedelta(days=2))
        fresh = MemberPick.objects.create(email="a@b.in", member_ids=[1], expires_at=now)
        result = services.prune()
        self.assertEqual((result.sessions, result.picks), (2, 1))
        self.assertIn("2 old member sessions", result.summary())
        left = set(MemberSession.objects.values_list("pk", flat=True))
        self.assertNotIn(old_revoked.pk, left)
        self.assertNotIn(long_idle.pk, left)
        self.assertIn(recent_revoked.pk, left)
        self.assertEqual(list(MemberPick.objects.values_list("pk", flat=True)), [fresh.pk])

    def test_run_jobs_lists_the_clean_up(self) -> None:
        from z_main.management.commands.run_jobs import JOBS

        self.assertIn("member sessions clean-up", [label for label, _ in JOBS])
        self.assertIs(dict(JOBS)["member sessions clean-up"], services.prune)


# --- wave 2 K2 review fixes -------------------------------------------------------------------------------------------


class SignOutCountsWhatTheListShowsTests(_Case):
    """Finding 4: sign-out-all counts (and revokes) only the sessions the member's list shows."""

    def test_an_idle_expired_session_is_neither_listed_nor_counted(self) -> None:
        old = timezone.now() - timedelta(days=IDLE_DAYS, minutes=1)
        MemberSession.objects.filter(pk=self.web.pk).update(last_used_at=old)
        listed = self.as_member(self.c.member_token).get(SESSIONS).json()
        self.assertEqual([s["id"] for s in listed], [str(self.phone.pk)])
        response = self.as_member(self.c.member_token).post(SIGN_OUT_ALL, {"keep_current": True}, format="json")
        self.assertEqual(response.json(), {"signed_out": 0})
        owner = self.as_owner().post(owner_url(self.c.member.pk, "sign-out-all/"))
        self.assertEqual(owner.json(), {"signed_out": 1})  # the phone; the idle browser was already dead
        self.assert_signed_out(self.web_token, "session_expired")


class SignOutThrottleTests(_Case):
    """Finding 3: signing out never shares a bucket with the member's other calls (X-14)."""

    def rates(self, **rates: str) -> Any:
        from unittest import mock

        from rest_framework.throttling import SimpleRateThrottle

        return mock.patch.dict(SimpleRateThrottle.THROTTLE_RATES, rates)

    def test_scopes(self) -> None:
        from . import views

        self.assertEqual(views.MeView.throttle_scope, "member_session")
        self.assertEqual(views.SessionsView.throttle_scope, "member_session")
        self.assertEqual(views.ConsentView.throttle_scope, "member_session")
        for view in (views.LogoutView, views.SessionView, views.SignOutAllView):
            self.assertEqual(view.throttle_scope, "member_sign_out", view)

    def test_sign_out_still_works_when_the_other_buckets_are_used_up(self) -> None:
        client = self.as_member(self.c.member_token)
        with self.rates(member_session="2/min", device_tasks="1/min"):
            client.get(ME)
            client.get(ME)
            self.assertEqual(client.get(ME).status_code, 429)
            response = client.delete(f"{SESSIONS}{self.web.pk}/")
            self.assertEqual(response.status_code, 204)
            self.assertEqual(client.post(SIGN_OUT_ALL, {"keep_current": True}, format="json").status_code, 200)
            self.assertEqual(client.post(LOGOUT).status_code, 204)
