"""
BE-01 K3: `POST /api/live/ticket/`, `GET /api/live/config/` (contract `core.md` §3.1–§3.3, §4.5) and the staff switch
`GET|PATCH /api/admin/live/companies/<owner_id>/` (core §7.1).
"""
from __future__ import annotations

from datetime import timedelta
from unittest import mock

from django.core import signing
from django.utils import timezone
from rest_framework.test import APIClient

from z_apps._testing import make_session
from z_apps.models import MemberSession
from z_auth.models import User
from z_devices.models import Device

from . import switch, tickets
from ._testing import LiveCase
from .models import LiveEvent, LiveSwitch

TICKET = "/api/live/ticket/"
CONFIG = "/api/live/config/"


class TicketTests(LiveCase):
    def setUp(self) -> None:
        super().setUp()
        self.api = APIClient()

    def ask(self, header: str, path: str = TICKET, **extra: str):  # type: ignore[no-untyped-def]
        self.api.credentials(HTTP_AUTHORIZATION=header, **extra)
        return self.api.post(path, {}, format="json") if path == TICKET else self.api.get(path)

    def test_owner_token_gets_a_signed_60_s_ticket(self) -> None:
        LiveEvent.objects.create(owner=self.c.owner, recipient="o1", type="x")
        r = self.ask(f"Token {self.c.owner_token}", HTTP_X_ZINWE_APP="web/1.7.0 (Chrome)")
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        self.assertEqual({k: body[k] for k in ("enabled", "transport", "expires_in", "heartbeat_s", "subject")},
                         {"enabled": True, "transport": "ws", "expires_in": 60, "heartbeat_s": 25,
                          "subject": f"o{self.c.owner.pk}"})
        self.assertEqual(body["head"], str(LiveEvent.objects.get().pk))
        self.assertEqual((body["ws_url"], body["poll_url"]), ("ws://testserver/live/ws", "http://testserver/live/poll"))
        data = tickets.read(body["ticket"])
        self.assertEqual((data["s"], data["o"], data["m"], data["a"], data["app"], data["v"]),
                         (f"o{self.c.owner.pk}", self.c.owner.pk, None, "owner", "web", "1.7.0"))
        self.assertTrue(data["sid"].startswith("t") and len(data["sid"]) == 17)
        # 60 s on the socket, 120 s on the poll.
        future = timezone.now() + timedelta(seconds=90)
        with mock.patch("time.time", return_value=future.timestamp()):
            self.assertIsNone(tickets.read(body["ticket"]))
            self.assertIsNotNone(tickets.read(body["ticket"], tickets.POLL_MAX_AGE))

    def test_public_url_setting(self) -> None:
        with self.settings(ZINWE_LIVE_PUBLIC_URL="https://live.example.test/"):
            body = self.ask(f"Token {self.c.owner_token}").json()
        self.assertEqual((body["ws_url"], body["poll_url"]),
                         ("wss://live.example.test/live/ws", "https://live.example.test/live/poll"))

    def test_member_and_pc_tickets_share_the_member_subject(self) -> None:
        member = self.ask(f"Member {self.c.member_token}").json()
        pc = self.ask(f"Device {self.c.device_token}").json()
        m = f"m{self.c.member.pk}"
        self.assertEqual((member["subject"], pc["subject"]), (m, m))
        md, pd = tickets.read(member["ticket"]), tickets.read(pc["ticket"])
        self.assertEqual((md["a"], pd["a"]), ("member", "device"))
        self.assertTrue(md["sid"].startswith("s"))
        device = Device.objects.get(member=self.c.member)
        self.assertEqual(pd["sid"], f"d{device.pk}.{device.token_hash[:8]}")

    def test_a_pc_without_a_member_keeps_polling(self) -> None:
        for path in (TICKET, CONFIG):
            r = self.ask(f"Device {self.c.bare_device_token}", path)
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"enabled": False, "reason": "no_member", "recheck_s": 900})

    def test_session_cookie_and_no_credentials_are_refused(self) -> None:
        client = APIClient()
        client.force_login(self.c.owner)
        self.assertEqual(client.post(TICKET, {}, format="json").status_code, 401)
        self.assertEqual(APIClient().post(TICKET, {}, format="json").status_code, 401)

    def test_revoked_pc_and_dead_member_sessions_are_refused(self) -> None:
        Device.objects.filter(member=self.c.member).update(is_revoked=True)
        self.assertEqual(self.ask(f"Device {self.c.device_token}").status_code, 401)
        session, token = make_session(self.c.member)
        MemberSession.objects.filter(pk=session.pk).update(revoked_at=timezone.now(), revoke_reason="signed_out")
        r = self.ask(f"Member {token}")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(r.json()["code"], "session_revoked")

    def test_consent_missing_is_403(self) -> None:
        _, token = make_session(self.c.member, consent_version="")
        r = self.ask(f"Member {token}")
        self.assertEqual(r.status_code, 403)
        self.assertEqual(r.json()["code"], "consent_required")

    def test_switches_answer_enabled_false(self) -> None:
        owner = f"Token {self.c.owner_token}"
        with self.settings(ZINWE_LIVE_ENABLED=False):
            self.assertEqual(self.ask(owner).json(), {"enabled": False, "reason": "server_off", "recheck_s": 900})
        LiveSwitch.objects.create(owner=self.c.owner, mode="off")
        self.assertEqual(self.ask(owner, CONFIG).json()["reason"], "company_off")
        self.assertEqual(self.ask(f"Member {self.c.member_token}").json()["reason"], "company_off")
        switch.set_mode(self.c.owner, "on")
        self.assertEqual(self.ask(owner).json(), {"enabled": False, "reason": "company_off", "recheck_s": 60})
        LiveSwitch.objects.filter(owner=self.c.owner).update(changed_at=timezone.now() - timedelta(seconds=61))
        self.assertEqual(self.ask(owner, CONFIG).json(), {"enabled": True, "transport": "ws"})
        with mock.patch.object(switch, "plan_has_live", return_value=False):
            self.assertEqual(self.ask(owner).json()["reason"], "plan")

    def test_default_off_company_gets_no_ticket(self) -> None:
        with self.settings(ZINWE_LIVE_DEFAULT="off"):
            body = self.ask(f"Token {self.c.owner_token}").json()
        self.assertEqual(body, {"enabled": False, "reason": "company_off", "recheck_s": 900})
        self.assertNotIn("ticket", body)

    def test_throttle_is_per_subject(self) -> None:
        with mock.patch("z_live.views.LiveTicketThrottle.get_rate", return_value="2/min"):
            codes = [self.ask(f"Member {self.c.member_token}").status_code for _ in range(2)]
            codes.append(self.ask(f"Device {self.c.device_token}").status_code)  # the same m<id>
            codes.append(self.ask(f"Token {self.c.owner_token}").status_code)    # a different subject
        self.assertEqual(codes, [200, 200, 429, 200])

    def test_a_forged_or_wrong_ticket_reads_as_none(self) -> None:
        good = tickets.make(f"m{self.c.member.pk}", self.c.owner.pk, self.c.member.pk, "member", "s" + "a" * 32)
        self.assertIsNotNone(tickets.read(good))
        self.assertIsNone(tickets.read(good[:-2] + "xx"))
        self.assertIsNone(tickets.read(signing.TimestampSigner(salt="other").sign_object({"k": "live"})))
        self.assertIsNone(tickets.read(tickets.make(f"m{self.c.member.pk}", self.c.owner.pk, 999, "member",
                                                    "s" + "a" * 32)))
        self.assertIsNone(tickets.read(tickets.make(f"o{self.c.owner.pk}", self.c.owner.pk, None, "member",
                                                    "s" + "a" * 32)))
        self.assertIsNone(tickets.read(tickets.make("x1", 1, None, "owner", "t" + "0" * 16)))
        self.assertIsNone(tickets.read("x" * 3000))
        renewed = tickets.read(tickets.renew(tickets.read(good)))
        self.assertEqual(tickets.stream_of(renewed), tickets.read(good)["n"])
        self.assertNotEqual(renewed["n"], tickets.read(good)["n"])


class SessionCheckTests(LiveCase):
    """The live process's session check (`sessions.check`): the C41/L52 order comes from `check_session`."""

    def ticket(self, header_kind: str, token: str) -> dict:
        api = APIClient()
        api.credentials(HTTP_AUTHORIZATION=f"{header_kind} {token}")
        return tickets.read(api.post(TICKET, {}, format="json").json()["ticket"])

    def test_good_tickets_pass_then_fail_when_revoked(self) -> None:
        from .sessions import check

        owner = self.ticket("Token", self.c.owner_token)
        pc = self.ticket("Device", self.c.device_token)
        member = self.ticket("Member", self.c.member_token)
        self.assertEqual([check(t) for t in (owner, pc, member)], [None, None, None])
        from rest_framework.authtoken.models import Token

        Token.objects.filter(user=self.c.owner).delete()
        Device.objects.filter(member=self.c.member).update(member=None)
        MemberSession.objects.filter(member=self.c.member).update(revoked_at=timezone.now(),
                                                                  revoke_reason="signed_out")
        self.assertEqual([(r.code, r.reason) for r in (check(owner), check(pc), check(member))],
                         [(4401, "session_revoked"), (4401, "session_revoked"), (4401, "session_revoked")])

    def test_company_off_is_4403_and_a_blocked_company_follows_the_member_order(self) -> None:
        from .sessions import check

        member = self.ticket("Member", self.c.member_token)
        switch.set_mode(self.c.owner, "off")
        self.assertEqual((check(member).code, check(member).reason), (4403, "company_off"))
        User.objects.filter(pk=self.c.owner.pk).update(is_active=False)
        refused = check(member)
        self.assertEqual(refused.code, 4401)  # the session check runs first (C41)


class StaffSwitchTests(LiveCase):
    def setUp(self) -> None:
        super().setUp()
        self.staff = User.objects.create_user("ops@zinwe.io", "pw-12345678", is_staff=True)
        self.api = APIClient()
        self.url = f"/api/admin/live/companies/{self.c.owner.pk}/"

    def test_staff_reads_and_sets_the_switch(self) -> None:
        self.api.force_authenticate(self.staff)
        body = self.api.get(self.url).json()
        self.assertEqual((body["mode"], body["default"], body["enabled"]), ("default", "on", True))
        with mock.patch("z_analytics.services.track") as track:
            r = self.api.patch(self.url, {"mode": "off"}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["mode"], r.json()["enabled"], r.json()["reason"]), ("off", False, "company_off"))
        track.assert_called_once()
        self.assertEqual(LiveSwitch.objects.get(owner=self.c.owner).changed_by, self.staff)
        self.assertEqual(list(LiveEvent.objects.values_list("type", flat=True)), ["live.off"])
        self.assertEqual(self.api.patch(self.url, {"mode": "maybe"}, format="json").status_code, 400)
        self.assertEqual(self.api.get(f"/api/admin/live/companies/{self.staff.pk}/").status_code, 404)

    def test_owners_and_strangers_are_refused(self) -> None:
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        self.assertEqual(self.api.patch(self.url, {"mode": "off"}, format="json").status_code, 403)
        self.assertEqual(APIClient().get(self.url).status_code, 401)


class SwitchOnWaitTests(LiveCase):
    """K3 review finding 3 (X-07): the 60 s wait follows any switch-on of the company, not only mode "on"."""

    def test_off_to_default_while_the_default_is_on_waits_60_seconds(self) -> None:
        switch.set_mode(self.c.owner, "off")
        switch.set_mode(self.c.owner, "default")
        state = switch.state_for(self.c.owner)
        self.assertEqual((state.enabled, state.reason, state.recheck_s), (False, "company_off", 60))
        later = timezone.now() + timedelta(seconds=61)
        self.assertTrue(switch.state_for(self.c.owner, now=later).enabled)

    def test_a_new_row_that_keeps_the_company_on_never_waits(self) -> None:
        # The default is on: writing "on" or "default" for the first time is not a switch-on (open sockets stay).
        switch.set_mode(self.c.owner, "on")
        self.assertTrue(switch.state_for(self.c.owner).enabled)
        switch.set_mode(self.other.owner, "default")
        self.assertTrue(switch.state_for(self.other.owner).enabled)
        # Re-saving an "on" company never restarts the wait either.
        switch.set_mode(self.c.owner, "on")
        self.assertTrue(switch.state_for(self.c.owner).enabled)

    def test_default_off_then_on_waits(self) -> None:
        with self.settings(ZINWE_LIVE_DEFAULT="off"):
            switch.set_mode(self.c.owner, "default")  # a new row, still off
            self.assertEqual(switch.state_for(self.c.owner).reason, "company_off")
            switch.set_mode(self.c.owner, "on")
            self.assertEqual(switch.state_for(self.c.owner).recheck_s, 60)
