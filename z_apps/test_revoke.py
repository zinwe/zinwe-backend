"""
BE-03 K2: every revoke path goes through `z_apps.revoke` (contract `core.md` §4.4, F-04; core §10.1 "Revoke paths").

Each case asserts what the old credential gets over REST (401 with the right `code`) and which live control the path
writes (`session.revoked` with the right `sid`s, `member.closed`, `company.closed`). The live channel itself (K3) is
not built yet, so the controls are captured at the `revoke._control` seam; K3's z_live tests check the sockets close.
"""
from __future__ import annotations

import hashlib
import sys
import types
from typing import Any
from unittest import mock

from django.contrib.admin.sites import AdminSite
from django.core.cache import cache
from django.test import RequestFactory, TestCase
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_auth.models import User
from z_devices.admin import DeviceAdmin
from z_devices.models import Device, Member

from . import revoke
from ._testing import make_company, make_session
from .models import MemberSession

ME = "/api/member/me/"


class _Case(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.c = make_company("acme")
        self.session = MemberSession.objects.get(member=self.c.member)
        self.pc = Device.objects.get(owner=self.c.owner, member=self.c.member)
        patcher = mock.patch.object(revoke, "_control")
        self.control = patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, header: str, url: str = ME) -> Any:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=header)
        return client.get(url)

    def assert_member_refused(self, token: str, code: str) -> None:
        response = self.call(f"Member {token}")
        self.assertEqual(response.status_code, 401, response.content)
        self.assertEqual(response.json()["code"], code)

    def controls(self, helper: str) -> list[tuple]:
        return [c.args for c in self.control.call_args_list if c.args[0] == helper]


class SessionIdTests(TestCase):
    def test_sid_forms_match_the_ticket(self) -> None:
        self.assertEqual(revoke.owner_sid("abc"), "t" + hashlib.sha256(b"abc").hexdigest()[:16])
        self.assertEqual(revoke.device_sid(7, "0123456789abcdef"), "d7.01234567")
        self.assertEqual(revoke.member_sid("3f2c"), "s3f2c")


class SeamTests(TestCase):
    """The control and push seams switch on by themselves once z_live (K3) and PushDevice (K7) exist."""

    def test_control_calls_z_live_events_when_it_exists(self) -> None:
        events = types.SimpleNamespace(session_revoked=mock.Mock())
        package = types.ModuleType("z_live")
        package.events = events  # type: ignore[attr-defined]
        with mock.patch.dict(sys.modules, {"z_live": package, "z_live.events": events}):
            revoke._control("session_revoked", 1, "m2", ["s1"], "signed_out")
        events.session_revoked.assert_called_once_with(1, "m2", ["s1"], "signed_out")

    def test_control_is_a_no_op_without_z_live(self) -> None:
        with mock.patch.dict(sys.modules, {"z_live": None}):
            revoke._control("session_revoked", 1, "m2", ["s1"], "signed_out")  # no raise

    def test_push_clean_up_is_a_no_op_without_push_rows(self) -> None:
        self.assertEqual(revoke._delete_push(member_id=1), 0)


class MemberPathTests(_Case):
    def test_path_1_logout(self) -> None:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
        self.assertEqual(client.post("/api/member/auth/logout/").status_code, 204)
        self.assert_member_refused(self.c.member_token, "session_revoked")
        self.assertEqual(self.controls("session_revoked"),
                         [("session_revoked", self.c.owner.pk, f"m{self.c.member.pk}", [f"s{self.session.pk.hex}"],
                           "signed_out")])

    def test_path_2_sign_out_everywhere_one_control_with_every_sid(self) -> None:
        other, _ = make_session(self.c.member)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
        client.post("/api/member/sessions/sign-out-all/", {}, format="json")
        (call,) = self.controls("session_revoked")
        self.assertEqual(call[:3], ("session_revoked", self.c.owner.pk, f"m{self.c.member.pk}"))
        self.assertEqual(set(call[3]), {f"s{self.session.pk.hex}", f"s{other.pk.hex}"})
        self.assertEqual(call[4], "signed_out_all")

    def test_already_revoked_sessions_write_nothing(self) -> None:
        revoke.member_sessions(MemberSession.objects.filter(pk=self.session.pk), "signed_out")
        self.control.reset_mock()
        self.assertEqual(revoke.member_sessions(MemberSession.objects.filter(pk=self.session.pk), "too_many"), 0)
        self.control.assert_not_called()
        self.session.refresh_from_db()
        self.assertEqual(self.session.revoke_reason, "signed_out")  # the first reason stays

    def test_path_4_app_access_off_closes_member_token_sockets_only(self) -> None:
        owner = APIClient()
        owner.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        owner.patch(f"/api/devices/members/{self.c.member.pk}/", {"app_access": False}, format="json")
        self.assert_member_refused(self.c.member_token, "app_access_off")
        self.assertEqual(self.controls("session_revoked"),
                         [("session_revoked", self.c.owner.pk, f"m{self.c.member.pk}", [f"s{self.session.pk.hex}"],
                           "app_access_off")])
        self.assertEqual(self.controls("member_closed"), [])  # the PC keeps its socket
        self.assertEqual(self.call(f"Device {self.c.device_token}", "/api/devices/messages/").status_code, 200)

    def test_path_5_deactivate_revokes_pcs_sessions_and_closes_the_member(self) -> None:
        owner = APIClient()
        owner.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        response = owner.post(f"/api/devices/members/{self.c.member.pk}/deactivate/")
        self.assertEqual(response.status_code, 200, response.content)
        self.assert_member_refused(self.c.member_token, "member_inactive")
        self.pc.refresh_from_db()
        self.assertTrue(self.pc.is_revoked)
        self.assertEqual(self.call(f"Device {self.c.device_token}", "/api/devices/messages/").status_code, 401)
        sids = {s for c in self.controls("session_revoked") for s in c[3]}
        self.assertEqual(sids, {f"s{self.session.pk.hex}", revoke.device_sid(self.pc.pk, self.pc.token_hash)})
        (closed,) = self.controls("member_closed")
        self.assertEqual((closed[1].pk, closed[2]), (self.c.member.pk, "member_inactive"))
        self.session.refresh_from_db()
        self.assertEqual(self.session.revoke_reason, "member_inactive")


class PcPathTests(_Case):
    def admin(self) -> DeviceAdmin:
        return DeviceAdmin(Device, AdminSite())

    def request(self) -> Any:
        staff = User.objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True, is_superuser=True)
        request = RequestFactory().post("/admin/")
        request.user = staff
        request._messages = mock.Mock()  # message_user
        return request

    def test_path_6_staff_revoke_action(self) -> None:
        bare = Device.objects.get(owner=self.c.owner, member__isnull=True)
        self.admin().revoke(self.request(), Device.objects.filter(owner=self.c.owner))
        self.assertEqual(Device.objects.filter(owner=self.c.owner, is_revoked=False).count(), 0)
        self.assertEqual(self.call(f"Device {self.c.device_token}", "/api/devices/messages/").status_code, 401)
        # One control, for the PC with a member (a PC without one never holds a socket).
        self.assertEqual(self.controls("session_revoked"),
                         [("session_revoked", self.c.owner.pk, f"m{self.c.member.pk}",
                           [revoke.device_sid(self.pc.pk, self.pc.token_hash)], "staff_revoked")])
        self.assertTrue(Device.objects.get(pk=bare.pk).is_revoked)

    def test_path_7_reenrol_as_another_member_closes_the_old_socket(self) -> None:
        from z_devices.services import enroll_device

        priya = Member.objects.create(owner=self.c.owner, name="Priya", email="priya@acme.in")
        old_hash = self.pc.token_hash
        _, new_token, created = enroll_device({
            "email": priya.email, "member_id": priya.member_code, "machine_id": self.pc.machine_id,
            "hostname": "ACME-PC-01", "platform": "windows", "agent_version": "1.7.0",
        }, ip=None)
        self.assertFalse(created)
        self.assertEqual(self.controls("session_revoked"),
                         [("session_revoked", self.c.owner.pk, f"m{self.c.member.pk}",
                           [revoke.device_sid(self.pc.pk, old_hash)], "reenrolled")])
        self.assertEqual(self.call(f"Device {self.c.device_token}", "/api/devices/messages/").status_code, 401)
        self.assertEqual(self.call(f"Device {new_token}", "/api/devices/messages/").status_code, 200)

    def test_a_first_enrol_writes_no_control(self) -> None:
        from z_devices.services import enroll_device

        enroll_device({"email": self.c.member.email, "member_id": self.c.member.member_code, "machine_id": "NEW-MID",
                       "hostname": "ACME-PC-09", "platform": "windows", "agent_version": "1.7.0"}, ip=None)
        self.control.assert_not_called()

    def test_path_7b_staff_changes_the_pc_member(self) -> None:
        priya = Member.objects.create(owner=self.c.owner, name="Priya", email="priya@acme.in")
        device = Device.objects.get(pk=self.pc.pk)
        device.member = priya
        form = types.SimpleNamespace(changed_data=["member"])
        self.admin().save_model(self.request(), device, form, change=True)
        self.assertEqual(Device.objects.get(pk=self.pc.pk).member_id, priya.pk)
        self.assertEqual(self.controls("session_revoked"),
                         [("session_revoked", self.c.owner.pk, f"m{self.c.member.pk}",
                           [revoke.device_sid(self.pc.pk, self.pc.token_hash)], "member_changed")])

    def test_staff_ticking_is_revoked_in_the_form_revokes_like_the_action(self) -> None:
        device = Device.objects.get(pk=self.pc.pk)
        device.is_revoked = True
        self.admin().save_model(self.request(), device, types.SimpleNamespace(changed_data=["is_revoked"]), True)
        self.assertTrue(Device.objects.get(pk=self.pc.pk).is_revoked)
        self.assertEqual([c[4] for c in self.controls("session_revoked")], ["staff_revoked"])

    def test_a_plain_admin_edit_writes_no_control(self) -> None:
        device = Device.objects.get(pk=self.pc.pk)
        device.hostname = "RENAMED"
        self.admin().save_model(self.request(), device, types.SimpleNamespace(changed_data=["hostname"]), True)
        self.control.assert_not_called()
        self.assertEqual(Device.objects.get(pk=self.pc.pk).hostname, "RENAMED")


class OwnerPathTests(_Case):
    def owner_sid(self) -> str:
        return revoke.owner_sid(self.c.owner_token)

    def test_path_8_owner_logout(self) -> None:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        self.assertIn(client.post("/api/auth/logout/").status_code, (200, 204))
        self.assertFalse(Token.objects.filter(key=self.c.owner_token).exists())
        self.assertEqual(self.controls("session_revoked"),
                         [("session_revoked", self.c.owner.pk, f"o{self.c.owner.pk}", [self.owner_sid()],
                           "signed_out")])
        # Members are not touched by the owner signing out.
        self.assertEqual(self.call(f"Member {self.c.member_token}").status_code, 200)

    def test_path_9_password_change(self) -> None:
        from z_auth.services import change_password

        change_password(self.c.owner, "pw-12345678", "a-much-Better-passphrase-9")
        self.assertFalse(Token.objects.filter(user=self.c.owner).exists())
        self.assertEqual([c[2:] for c in self.controls("session_revoked")],
                         [(f"o{self.c.owner.pk}", [self.owner_sid()], "password_changed")])

    def test_path_10_staff_sets_the_password(self) -> None:
        from z_adminapi.services import set_password

        set_password(self.c.owner, "a-much-Better-passphrase-9", email_customer=False)
        self.assertFalse(Token.objects.filter(user=self.c.owner).exists())
        self.assertEqual([c[2:] for c in self.controls("session_revoked")],
                         [(f"o{self.c.owner.pk}", [self.owner_sid()], "password_set")])
        self.assertEqual(self.controls("company_closed"), [])  # owner sockets only
        self.assertEqual(self.call(f"Member {self.c.member_token}").status_code, 200)

    def test_path_11_staff_block_then_unblock(self) -> None:
        from z_adminapi.services import set_blocked

        set_blocked(self.c.owner, True, reason="Unpaid")
        self.assertFalse(Token.objects.filter(user=self.c.owner).exists())
        self.assertEqual([c[2:] for c in self.controls("session_revoked")],
                         [(f"o{self.c.owner.pk}", [self.owner_sid()], "blocked")])
        self.assertEqual(self.controls("company_closed"), [("company_closed", self.c.owner.pk, "blocked")])
        self.assert_member_refused(self.c.member_token, "member_inactive")
        self.session.refresh_from_db()
        self.assertIsNone(self.session.revoked_at)  # not revoked: an unblock brings it back
        set_blocked(User.objects.get(pk=self.c.owner.pk), False)
        self.assertEqual(self.call(f"Member {self.c.member_token}").status_code, 200)

    def test_path_12_account_delete_closes_the_company_before_the_delete(self) -> None:
        from z_adminapi.services import delete_customer

        seen: list[bool] = []
        self.control.side_effect = lambda *a: seen.append(User.objects.filter(pk=self.c.owner.pk).exists())
        owner_pk = self.c.owner.pk
        delete_customer(self.c.owner)
        self.assertEqual(self.controls("company_closed"), [("company_closed", owner_pk, "deleted")])
        self.assertEqual(seen, [True])  # written while the account still existed
        self.assertFalse(MemberSession.objects.filter(owner_id=owner_pk).exists())  # cascaded


# --- wave 2 K2 review fixes -------------------------------------------------------------------------------------------


class ResetPasswordPathTests(_Case):
    """Finding 6: path 9 through the reset code, too."""

    def test_path_9_password_reset(self) -> None:
        from z_auth import otp
        from z_auth.models import OneTimeCode
        from z_auth.services import reset_password

        code = otp.issue_code(self.c.owner.email, OneTimeCode.Purpose.PASSWORD_RESET)
        reset_password(self.c.owner.email, code, "a-much-Better-passphrase-9")
        self.assertFalse(Token.objects.filter(user=self.c.owner).exists())
        self.assertEqual(self.controls("session_revoked"),
                         [("session_revoked", self.c.owner.pk, f"o{self.c.owner.pk}",
                           [revoke.owner_sid(self.c.owner_token)], "password_changed")])
        self.assertEqual(self.call(f"Token {self.c.owner_token}", "/api/devices/members/").status_code, 401)
        self.assertEqual(self.call(f"Member {self.c.member_token}").status_code, 200)  # members untouched


class MemberAdminPathTests(_Case):
    """Finding 10: staff edits of a member in Django admin go through z_apps.revoke."""

    def admin(self) -> Any:
        from z_devices.admin import MemberAdmin

        return MemberAdmin(Member, AdminSite())

    def save(self, member: Member, *changed: str) -> None:
        staff = User.objects.create_user(f"staff{Member.objects.count()}@zinwe.io", "pw-12345678", is_staff=True)
        request = RequestFactory().post("/admin/")
        request.user = staff
        self.admin().save_model(request, member, types.SimpleNamespace(changed_data=list(changed)), True)

    def test_moving_a_member_to_another_company_signs_out_their_phones(self) -> None:
        other = make_company("other")
        member = Member.objects.get(pk=self.c.member.pk)
        member.owner = other.owner
        self.save(member, "owner")
        self.assert_member_refused(self.c.member_token, "session_revoked")
        self.session.refresh_from_db()
        self.assertEqual(self.session.revoke_reason, "member_changed")
        self.assertEqual([c[2:] for c in self.controls("session_revoked")],
                         [(f"m{self.c.member.pk}", [f"s{self.session.pk.hex}"], "member_changed"),
                          (f"m{self.c.member.pk}", [revoke.device_sid(self.pc.pk, self.pc.token_hash)],
                           "member_changed")])

    def test_moving_a_member_to_another_company_unlinks_their_pcs_l53(self) -> None:
        # DECISIONS L53 / core C41: the PC enrolled in the old company stops acting for the member who moved. It keeps
        # its enrolment (a PC without a member), its socket on the member's subject closes, and it can no longer
        # call member-only PC routes for them.
        other = make_company("other")
        member = Member.objects.get(pk=self.c.member.pk)
        member.owner = other.owner
        self.save(member, "owner")
        self.pc.refresh_from_db()
        self.assertIsNone(self.pc.member_id)
        self.assertFalse(self.pc.is_revoked)
        self.assertIn((self.c.owner.pk, f"m{self.c.member.pk}", [revoke.device_sid(self.pc.pk, self.pc.token_hash)],
                       "member_changed"), [c[1:] for c in self.controls("session_revoked")])
        # The new company's own PC for this member (if staff moved one too) is left alone.
        self.assertEqual(Device.objects.filter(owner=other.owner, member__isnull=False).count(), 1)

    def test_a_pc_already_in_the_new_company_keeps_its_member_l53(self) -> None:
        other = make_company("other2")
        moved_pc = Device.objects.get(pk=self.pc.pk)
        Device.objects.filter(pk=moved_pc.pk).update(owner=other.owner)
        member = Member.objects.get(pk=self.c.member.pk)
        member.owner = other.owner
        self.save(member, "owner")
        self.pc.refresh_from_db()
        self.assertEqual(self.pc.member_id, self.c.member.pk)
        self.assertEqual(len(self.controls("session_revoked")), 1)  # the phone only

    def test_a_new_email_signs_out_their_phones(self) -> None:
        member = Member.objects.get(pk=self.c.member.pk)
        member.email = "karan.new@acme.in"
        self.save(member, "email")
        self.assert_member_refused(self.c.member_token, "session_revoked")
        self.pc.refresh_from_db()
        self.assertFalse(self.pc.is_revoked)  # the PC is not a sign-in by email
        self.assertEqual(self.pc.member_id, self.c.member.pk)  # ... and stays linked (L53 is about a company move)

    def test_switching_the_member_off_is_path_5(self) -> None:
        member = Member.objects.get(pk=self.c.member.pk)
        member.is_active = False
        self.save(member, "is_active")
        self.assert_member_refused(self.c.member_token, "member_inactive")
        self.pc.refresh_from_db()
        self.assertTrue(self.pc.is_revoked)
        (closed,) = self.controls("member_closed")
        self.assertEqual((closed[1].pk, closed[2]), (self.c.member.pk, "member_inactive"))

    def test_a_plain_edit_and_a_new_member_write_nothing(self) -> None:
        member = Member.objects.get(pk=self.c.member.pk)
        member.name = "Karan M."
        self.save(member, "name")
        staff = User.objects.create_user("staff-new@zinwe.io", "pw-12345678", is_staff=True)
        request = RequestFactory().post("/admin/")
        request.user = staff
        fresh = Member(owner=self.c.owner, name="Priya", email="priya@acme.in")
        self.admin().save_model(request, fresh, types.SimpleNamespace(changed_data=["name"]), False)
        self.control.assert_not_called()
        self.assertEqual(self.call(f"Member {self.c.member_token}").status_code, 200)
