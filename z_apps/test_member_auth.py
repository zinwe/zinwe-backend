"""
BE-03 K1: the member token, its principal, the permissions, the actor rule and the hardened owner checks
(contract `core.md` §4.2, `member-api.md` §2, tests T-GUARD and the session check part of T-SIGN).
"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient, APIRequestFactory

from z_auth.models import User
from z_devices import views as device_views
from z_devices import views_rules
from z_devices.authentication import DeviceScopedThrottle, IsOwner
from z_devices.models import Device, Member

from ._testing import make_company, make_session
from .actor import Actor, actor, viewer_member_id
from .authentication import (
    IsMemberActor, IsMemberApp, MemberPrincipal, MemberScopedThrottle, MemberTokenAuthentication, check_session,
)
from .models import IDLE_DAYS, TOUCH_EVERY, MemberAppAccess, MemberSession, app_access_on
from .tokens import TOKEN_PREFIX, hash_member_token, new_member_token

PROBE = "/api/member/probe/"
MIXED = "/api/tasks/probe/"
OWNER_PROBE = "/api/devices/owner-probe/"


def fake(auth: Any = None, user: Any = None) -> Any:
    """A request-like object for permission and actor unit tests."""
    return SimpleNamespace(auth=auth, user=user, META={"REMOTE_ADDR": "10.0.0.9"}, build_absolute_uri=lambda p: p)


class TokenTests(TestCase):
    def test_token_shape_and_hash(self) -> None:
        token = new_member_token()
        self.assertTrue(token.startswith(TOKEN_PREFIX))
        self.assertGreaterEqual(len(token), 3 + 43)
        self.assertNotEqual(token, new_member_token())
        digest = hash_member_token(token)
        self.assertEqual(len(digest), 64)
        self.assertNotIn(token, digest)

    def test_only_the_hash_is_stored(self) -> None:
        c = make_company("acme")
        session = MemberSession.objects.get(member=c.member)
        self.assertEqual(session.token_hash, hash_member_token(c.member_token))
        for value in MemberSession.objects.filter(pk=session.pk).values().first().values():
            self.assertNotEqual(value, c.member_token)


@override_settings(ROOT_URLCONF="z_apps._probe")
class MemberTokenAuthenticationTests(TestCase):
    def setUp(self) -> None:
        cache.clear()
        self.c = make_company("acme")
        self.session = MemberSession.objects.get(member=self.c.member)
        self.client = APIClient()

    def call(self, token: str | None, url: str = PROBE, keyword: str = "Member") -> Any:
        self.client.credentials(**({"HTTP_AUTHORIZATION": f"{keyword} {token}"} if token else {}))
        return self.client.get(url)

    def assert_refused(self, response: Any, code: str) -> None:
        self.assertEqual(response.status_code, 401, response.content)
        self.assertEqual(response.json()["code"], code)
        self.assertTrue(response.json()["detail"])
        self.assertEqual(response["WWW-Authenticate"], "Member")

    def test_valid_token_is_the_member_never_the_owner(self) -> None:
        response = self.call(self.c.member_token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"kind": "member", "member_id": self.c.member.pk,
                                           "owner_id": self.c.owner.pk})

    def test_principal_is_not_a_user(self) -> None:
        request = APIRequestFactory().get(PROBE, HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
        from rest_framework.request import Request

        user, auth = MemberTokenAuthentication().authenticate(Request(request))
        self.assertIsInstance(user, MemberPrincipal)
        self.assertNotIsInstance(user, User)
        self.assertIsNone(user.pk)
        self.assertTrue(user.is_authenticated)
        self.assertFalse(user.is_staff or user.is_superuser or user.is_anonymous)
        self.assertFalse(user.has_perm("z_devices.view_member"))
        self.assertFalse(hasattr(user, "members"))  # no owner managers to fall into
        self.assertEqual((user.owner_id, user.member_id), (self.c.owner.pk, self.c.member.pk))
        self.assertEqual(auth, self.session)
        self.assertEqual((auth.owner_id, auth.member_id), (self.c.owner.pk, self.c.member.pk))

    def test_no_header_or_other_keyword_is_not_this_class(self) -> None:
        self.assertEqual(self.call(None).status_code, 401)
        # A PC token or an owner token never reaches a member route.
        self.assertEqual(self.call(self.c.device_token, keyword="Device").status_code, 401)
        self.assertEqual(self.call(self.c.owner_token, keyword="Token").status_code, 401)

    def test_keyword_is_case_insensitive(self) -> None:
        # As DRF's TokenAuthentication: `member zm_...` is still this class, so it gets the coded answers too.
        self.assertEqual(self.call(self.c.member_token, keyword="member").status_code, 200)
        MemberSession.objects.filter(pk=self.session.pk).update(revoked_at=timezone.now(), revoke_reason="signed_out")
        self.assert_refused(self.call(self.c.member_token, keyword="MEMBER"), "session_revoked")

    def test_unknown_malformed_and_unprefixed_tokens(self) -> None:
        self.assert_refused(self.call(new_member_token()), "session_revoked")
        self.assert_refused(self.call(self.c.member_token[len(TOKEN_PREFIX):]), "session_revoked")
        self.client.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token} extra")
        self.assert_refused(self.client.get(PROBE), "session_revoked")

    def test_revoked(self) -> None:
        MemberSession.objects.filter(pk=self.session.pk).update(revoked_at=timezone.now(), revoke_reason="signed_out")
        self.assert_refused(self.call(self.c.member_token), "session_revoked")

    def test_idle_for_60_days(self) -> None:
        almost = timezone.now() - timedelta(days=IDLE_DAYS) + timedelta(minutes=5)
        MemberSession.objects.filter(pk=self.session.pk).update(last_used_at=almost)
        self.assertEqual(self.call(self.c.member_token).status_code, 200)
        gone = timezone.now() - timedelta(days=IDLE_DAYS, minutes=1)
        MemberSession.objects.filter(pk=self.session.pk).update(last_used_at=gone)
        self.assert_refused(self.call(self.c.member_token), "session_expired")

    def test_company_blocked_then_unblocked(self) -> None:
        User.objects.filter(pk=self.c.owner.pk).update(is_active=False)
        response = self.call(self.c.member_token)
        self.assert_refused(response, "member_inactive")
        self.assertIn("company's Zinwe account is not active", response.json()["detail"])
        self.assertIn("Ananya", response.json()["detail"])
        # Unblock: the same token works again (core §4.4 row 11: not revoked, only refused while blocked).
        User.objects.filter(pk=self.c.owner.pk).update(is_active=True)
        self.assertEqual(self.call(self.c.member_token).status_code, 200)

    def test_member_removed(self) -> None:
        Member.objects.filter(pk=self.c.member.pk).update(is_active=False)
        self.assert_refused(self.call(self.c.member_token), "member_inactive")

    def test_app_access_off_and_back_on(self) -> None:
        self.assertTrue(app_access_on(self.c.member.pk))  # no row = on
        row = MemberAppAccess.objects.create(member=self.c.member, enabled=False, changed_by=self.c.owner)
        self.assertFalse(app_access_on(self.c.member.pk))
        self.assert_refused(self.call(self.c.member_token), "app_access_off")
        row.enabled = True
        row.save()
        self.assertEqual(self.call(self.c.member_token).status_code, 200)

    def test_session_whose_owner_does_not_match_the_member(self) -> None:
        other = make_company("other")
        MemberSession.objects.filter(pk=self.session.pk).update(owner=other.owner)
        self.assert_refused(self.call(self.c.member_token), "session_revoked")  # a flat answer, no names

    # Wave 2 K2 finding 13: an ended session answers flat; only the owner's own off switches say why, while they last.

    def revoke_as(self, reason: str) -> None:
        MemberSession.objects.filter(pk=self.session.pk).update(revoked_at=timezone.now(), revoke_reason=reason)

    def test_a_signed_out_token_learns_nothing_about_the_member_or_company(self) -> None:
        self.revoke_as("signed_out")
        Member.objects.filter(pk=self.c.member.pk).update(is_active=False)
        User.objects.filter(pk=self.c.owner.pk).update(is_active=False)
        MemberAppAccess.objects.create(member=self.c.member, enabled=False)
        response = self.call(self.c.member_token)
        self.assert_refused(response, "session_revoked")
        self.assertNotIn("Ananya", response.json()["detail"])

    def test_an_idle_token_answers_expired_before_any_state(self) -> None:
        gone = timezone.now() - timedelta(days=IDLE_DAYS, minutes=1)
        MemberSession.objects.filter(pk=self.session.pk).update(last_used_at=gone)
        Member.objects.filter(pk=self.c.member.pk).update(is_active=False)
        self.assert_refused(self.call(self.c.member_token), "session_expired")

    def test_app_access_off_says_so_while_off_then_flat_once_back_on(self) -> None:
        row = MemberAppAccess.objects.create(member=self.c.member, enabled=False)
        self.revoke_as("app_access_off")
        self.assert_refused(self.call(self.c.member_token), "app_access_off")
        row.enabled = True
        row.save()
        self.assert_refused(self.call(self.c.member_token), "session_revoked")  # on again only allows signing in

    def test_removed_member_says_so_while_removed(self) -> None:
        Member.objects.filter(pk=self.c.member.pk).update(is_active=False)
        self.revoke_as("member_inactive")
        self.assert_refused(self.call(self.c.member_token), "member_inactive")
        Member.objects.filter(pk=self.c.member.pk).update(is_active=True)
        self.assert_refused(self.call(self.c.member_token), "session_revoked")

    def test_last_used_is_written_at_most_every_five_minutes(self) -> None:
        stale = timezone.now() - TOUCH_EVERY - timedelta(seconds=5)
        MemberSession.objects.filter(pk=self.session.pk).update(last_used_at=stale, last_ip=None)
        self.assertEqual(self.call(self.c.member_token).status_code, 200)
        self.session.refresh_from_db()
        touched = self.session.last_used_at
        self.assertGreater(touched, stale)
        self.assertEqual(self.session.last_ip, "127.0.0.1")
        self.assertEqual(self.call(self.c.member_token).status_code, 200)
        self.session.refresh_from_db()
        self.assertEqual(self.session.last_used_at, touched)  # within 5 min: no write

    def test_check_session_is_reusable(self) -> None:
        check_session(self.session)  # no raise
        self.session.revoked_at = timezone.now()
        with self.assertRaises(Exception) as ctx:
            check_session(self.session)
        self.assertEqual(ctx.exception.detail["code"], "session_revoked")


@override_settings(ROOT_URLCONF="z_apps._probe")
class MixedRouteTests(TestCase):
    """A `T·D·M` route (member-api §2.1): one arm per kind, a PC without a member is refused."""

    def setUp(self) -> None:
        cache.clear()
        self.c = make_company("acme")
        self.client = APIClient()

    def get(self, header: str) -> Any:
        self.client.credentials(HTTP_AUTHORIZATION=header)
        return self.client.get(MIXED)

    def test_each_kind_gets_its_own_arm(self) -> None:
        self.assertEqual(self.get(f"Token {self.c.owner_token}").json(), {"kind": "owner", "owner_id": self.c.owner.pk})
        self.assertEqual(self.get(f"Device {self.c.device_token}").json(),
                         {"kind": "device", "member_id": self.c.member.pk})
        self.assertEqual(self.get(f"Member {self.c.member_token}").json(),
                         {"kind": "member", "member_id": self.c.member.pk})

    def test_pc_without_member_is_refused(self) -> None:
        self.assertEqual(self.get(f"Device {self.c.bare_device_token}").status_code, 403)

    def test_bad_member_token_answers_401_with_code(self) -> None:
        response = self.get(f"Member {new_member_token()}")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "session_revoked")

    def test_owner_only_route_refuses_a_member(self) -> None:
        self.client.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
        self.assertIn(self.client.get(OWNER_PROBE).status_code, (401, 403))
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        self.assertEqual(self.client.get(OWNER_PROBE).json(), {"owner_id": self.c.owner.pk})


class PermissionTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.c = make_company("acme")
        cls.session = MemberSession.objects.get(member=cls.c.member)
        cls.device = Device.objects.get(owner=cls.c.owner, member=cls.c.member)
        cls.bare = Device.objects.get(owner=cls.c.owner, member__isnull=True)
        cls.token = Token.objects.get(user=cls.c.owner)

    def principal(self) -> MemberPrincipal:
        return MemberPrincipal(self.session)

    def test_hardened_is_owner(self) -> None:
        owner = self.c.owner
        self.assertTrue(IsOwner().has_permission(fake(self.token, owner), None))
        self.assertTrue(IsOwner().has_permission(fake(None, owner), None))  # session cookie
        self.assertFalse(IsOwner().has_permission(fake(self.device, owner), None))
        self.assertFalse(IsOwner().has_permission(fake(self.session, self.principal()), None))
        # Belt and braces: each half alone is refused too.
        self.assertFalse(IsOwner().has_permission(fake(None, self.principal()), None))
        self.assertFalse(IsOwner().has_permission(fake(self.session, owner), None))

    def test_is_member_app(self) -> None:
        self.assertTrue(IsMemberApp().has_permission(fake(self.session, self.principal()), None))
        self.assertFalse(IsMemberApp().has_permission(fake(self.device, self.c.owner), None))
        self.assertFalse(IsMemberApp().has_permission(fake(self.token, self.c.owner), None))
        self.assertFalse(IsMemberApp().has_permission(fake(self.session, self.c.owner), None))

    def test_is_member_actor(self) -> None:
        self.assertTrue(IsMemberActor().has_permission(fake(self.session, self.principal()), None))
        self.assertTrue(IsMemberActor().has_permission(fake(self.device, self.c.owner), None))
        self.assertFalse(IsMemberActor().has_permission(fake(self.bare, self.c.owner), None))
        self.assertFalse(IsMemberActor().has_permission(fake(self.token, self.c.owner), None))
        self.assertFalse(IsMemberActor().has_permission(fake(None, self.c.owner), None))

    def test_member_throttle_is_per_member(self) -> None:
        throttle = MemberScopedThrottle()
        throttle.scope = "device_tasks"
        key = throttle.get_cache_key(fake(self.session, self.principal()), None)
        self.assertIn(f"member-{self.c.member.pk}", key)
        # A second phone of the same member shares the bucket; another member doesn't.
        second, _ = make_session(self.c.member)
        self.assertEqual(throttle.get_cache_key(fake(second, MemberPrincipal(second)), None), key)
        other_member = Member.objects.create(owner=self.c.owner, name="Neha", email="neha@acme.in")
        other, _ = make_session(other_member)
        self.assertNotEqual(throttle.get_cache_key(fake(other, MemberPrincipal(other)), None), key)
        # The member's PC is a separate bucket (DeviceScopedThrottle).
        pc = DeviceScopedThrottle()
        pc.scope = "device_tasks"
        self.assertNotEqual(pc.get_cache_key(fake(self.device, self.c.owner), None), key)


class ActorTests(TestCase):
    """member-api §2.2 and T-GUARD."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.c = make_company("acme")
        cls.session = MemberSession.objects.get(member=cls.c.member)
        cls.device = Device.objects.get(owner=cls.c.owner, member=cls.c.member)
        cls.token = Token.objects.get(user=cls.c.owner)

    def test_kinds(self) -> None:
        who = actor(fake(self.session, MemberPrincipal(self.session)))
        self.assertEqual((who.kind, who.member, who.session, who.device), ("member", self.c.member, self.session, None))
        self.assertEqual(who.owner, self.c.owner)
        who = actor(fake(self.device, self.c.owner))
        self.assertEqual((who.kind, who.member_id, who.device), ("device", self.c.member.pk, self.device))
        who = actor(fake(self.token, self.c.owner))
        self.assertEqual((who.kind, who.owner, who.member), ("owner", self.c.owner, None))
        self.assertEqual(actor(fake(None, self.c.owner)).kind, "owner")  # session cookie
        self.assertIsInstance(who, Actor)

    def test_anything_else_raises(self) -> None:
        from django.contrib.auth.models import AnonymousUser

        for request in (
            fake(None, AnonymousUser()),
            fake(object(), self.c.owner),                         # an unknown auth object
            fake(self.session, self.c.owner),                     # a session with a User principal
            fake(None, MemberPrincipal(self.session)),            # a principal with no session
            fake(None, None),
        ):
            with self.assertRaises(PermissionDenied):
                actor(request)

    def test_viewer_member_id(self) -> None:
        self.assertIsNone(viewer_member_id(None))
        self.assertIsNone(viewer_member_id(fake(self.token, self.c.owner)))
        self.assertEqual(viewer_member_id(fake(self.device, self.c.owner)), self.c.member.pk)
        self.assertEqual(viewer_member_id(fake(self.session, MemberPrincipal(self.session))), self.c.member.pk)

    def test_legacy_is_device_never_falls_through_to_the_owner(self) -> None:
        self.assertTrue(device_views._is_device(fake(self.device, self.c.owner)))
        self.assertFalse(device_views._is_device(fake(self.token, self.c.owner)))
        with self.assertRaises(PermissionDenied):
            device_views._is_device(fake(self.session, MemberPrincipal(self.session)))


def _with_member_auth(view: type) -> type:
    """A copy of a legacy view with MemberTokenAuthentication added (what a careless change would do, T-GUARD)."""
    return type(f"Member{view.__name__}", (view,), {
        "authentication_classes": [MemberTokenAuthentication, *view.authentication_classes],
    })


class LegacyViewGuardTests(TestCase):
    """T-GUARD: with a member token forced into `_TaskView` and `LeaveView`, every arm answers 403, never the owner's."""

    @classmethod
    def setUpTestData(cls) -> None:
        cls.c = make_company("acme")

    def setUp(self) -> None:
        cache.clear()

    def test_every_method_refuses_a_member(self) -> None:
        factory = APIRequestFactory()
        cases = [
            (device_views.TaskListView, {}),
            (device_views.TaskDetailView, {"task_id": 1}),
            (device_views.TaskActionView, {"task_id": 1}),
            (device_views.TaskChatView, {"task_id": 1}),
            (device_views.TaskChatReadView, {"task_id": 1}),
            (device_views.TodoListView, {}),
            (views_rules.LeaveView, {}),
        ]
        for view, kwargs in cases:
            callback = _with_member_auth(view).as_view()
            for method in ("get", "post", "put", "patch", "delete"):
                if not hasattr(view, method):
                    continue
                with self.subTest(view=view.__name__, method=method):
                    request = getattr(factory, method)("/x/", {}, format="json",
                                                       HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
                    response = callback(request, **kwargs)
                    self.assertEqual(response.status_code, 403, getattr(response, "data", None))

    def test_the_real_legacy_views_ignore_member_tokens(self) -> None:
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
        for url in ("/api/devices/tasks/", "/api/devices/todos/", "/api/devices/leave/", "/api/devices/messages/"):
            with self.subTest(url=url):
                self.assertIn(client.get(url).status_code, (401, 403))


class FileRouteTests(TestCase):
    """member-api §2.4 / E3: FileJSON routes by viewer; the old `device` flag keeps its meaning."""

    @classmethod
    def setUpTestData(cls) -> None:
        from z_chat.models import ChatFile

        cls.c = make_company("acme")
        cls.mine = ChatFile.objects.create(owner=cls.c.owner, by_member=cls.c.member, name="plan.pdf", size=10,
                                           thumb=b"\xff\xd8")

    def test_routes(self) -> None:
        from z_chat.files import file_json

        fid = self.mine.pk
        owner = file_json(self.mine)
        device = file_json(self.mine, device=True, viewer_member_id=self.c.member.pk)
        member = file_json(self.mine, route="member", viewer_member_id=self.c.member.pk)
        self.assertEqual(owner["thumb_url"], f"/api/chat/files/{fid}/thumb/")
        self.assertEqual(device["thumb_url"], f"/api/devices/chat/files/{fid}/thumb/")
        self.assertEqual(member["thumb_url"], f"/api/member/chat/files/{fid}/thumb/")
        self.assertEqual((owner["mine"], device["mine"], member["mine"]), (False, True, True))
        self.assertEqual(file_json(self.mine, route="device", viewer_member_id=self.c.member.pk), device)
        with self.assertRaises(ValueError):
            file_json(self.mine, route="phone")

    def test_admin_chat_file_json_follows_the_actor(self) -> None:
        from z_devices.serializers import MessageSerializer

        device = Device.objects.get(owner=self.c.owner, member=self.c.member)
        session = MemberSession.objects.get(member=self.c.member)
        msg = SimpleNamespace()
        with mock.patch("z_chat.files.file_of", return_value=self.mine):
            as_pc = MessageSerializer(context={"request": fake(device, self.c.owner)}).get_file(msg)
            as_phone = MessageSerializer(context={"request": fake(session, MemberPrincipal(session))}).get_file(msg)
            as_owner = MessageSerializer(context={"request": fake(Token.objects.get(user=self.c.owner),
                                                                  self.c.owner)}).get_file(msg)
        self.assertTrue(as_pc["thumb_url"].startswith("/api/devices/chat/files/"))
        self.assertTrue(as_phone["thumb_url"].startswith("/api/member/chat/files/"))
        self.assertTrue(as_owner["thumb_url"].startswith("/api/chat/files/"))
        self.assertEqual((as_pc["mine"], as_phone["mine"], as_owner["mine"]), (True, True, False))


class ActorRuleGrepTests(TestCase):
    """member-api §2.2 rule 4 and §8: no new "not a device, so the owner" branch outside the actor rule."""

    ALLOWED = {"z_apps/actor.py", "z_devices/authentication.py"}

    def test_no_auth_type_branch_outside_the_actor_rule(self) -> None:
        import re
        from pathlib import Path

        from django.conf import settings

        pattern = re.compile(r"isinstance\(\s*[\w.]*auth\w*\s*,\s*\(?[^)]*\bDevice\b")
        root = Path(settings.BASE_DIR)
        found = []
        for path in root.glob("z_*/**/*.py"):
            rel = path.relative_to(root).as_posix()
            if rel in self.ALLOWED or "/test" in rel or rel.split("/")[-1].startswith("test") or "/migrations/" in rel:
                continue
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    found.append(f"{rel}:{n}: {line.strip()}")
        self.assertEqual(found, [], "\n".join(found))
