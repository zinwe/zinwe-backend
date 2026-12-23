"""
v2.0 APP-09 / WA-01 (specs/v20.md V9): the share-in target picker.

`GET /api/member/share/targets/` (M) and `GET /api/devices/share/targets/` (O): the privacy matrix (another member's
direct chat is never listed, the owner never gets direct chats or personal tasks, chats a member left are not
listed), `q`, `kinds`, `limit`, `can.files` following Drive, a plan without `team_chat`, Secret notes by title only,
and who may call each route.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from z_auth.models import Plan, User
from z_chat import services as chat
from z_chat.models import Conversation, ConversationMember
from z_devices import services as devices
from z_devices.models import Device, Member, Task, TaskPerson
from z_live import switch
from z_notes.models import Note, NoteShare

from . import share, versions
from ._testing import make_company, make_session
from .models import AppVersionRule

MEMBER_URL = "/api/member/share/targets/"
OWNER_URL = "/api/devices/share/targets/"


def _task(owner: User, member: Member, title: str, *, kind: str = "assigned", status: str = "sent",
          visibility: str = "team") -> Task:
    task = Task.objects.create(owner=owner, member=member, title=title, kind=kind, status=status,
                               visibility=visibility)
    if kind == Task.Kind.ASSIGNED:
        TaskPerson.objects.create(task=task, member=member, position=0)
    return task


def _note(owner: User, title: str, *, by: Member | None = None, share: str = "private", can_edit: bool = False,
          kind: str = "text", people: list[Member] | None = None, share_owner: bool = False) -> Note:
    note = Note.objects.create(
        owner=owner, kind=kind, title=title, body="the body is never read here", share_mode=share,
        share_owner=share_owner, can_edit=can_edit, created_by_kind="member" if by else "owner", created_by_member=by,
        created_via="dashboard")
    for m in people or []:
        NoteShare.objects.create(note=note, member=m)
    return note


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class _Case(TestCase):
    def setUp(self) -> None:
        cache.clear()
        switch.clear_cache()
        versions.clear_cache()
        self.c = make_company("acme")
        self.other = make_company("other")
        self.owner = self.c.owner
        self.karan = self.c.member
        self.priya = Member.objects.create(owner=self.owner, name="Priya Nair", email="priya@acme.in")
        self.raj = Member.objects.create(owner=self.owner, name="Raj Mehta", email="raj@acme.in")
        self.api = APIClient()

    def member_get(self, token: str | None = None, **params: Any) -> Any:
        return self.api.get(MEMBER_URL, params, HTTP_AUTHORIZATION=f"Member {token or self.c.member_token}")

    def owner_get(self, token: str | None = None, **params: Any) -> Any:
        return self.api.get(OWNER_URL, params, HTTP_AUTHORIZATION=f"Token {token or self.c.owner_token}")

    def ok(self, response: Any) -> dict[str, Any]:
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def keys(self, response: Any) -> list[str]:
        return [r["key"] for r in self.ok(response)["results"]]


class PrivacyMatrixTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        o = self.owner
        self.design = chat.create_group(o, "Design team", "", [self.karan.pk, self.priya.pk])
        self.ops = chat.create_group(o, "Ops", "", [self.priya.pk, self.raj.pk])  # Karan is not in it
        self.news = chat.create_group(o, "News", "", [self.karan.pk])
        Conversation.objects.filter(pk=self.news.pk).update(announce=True)  # Karan may read, never post
        self.old = chat.create_group(o, "Old project", "", [self.karan.pk, self.priya.pk])
        ConversationMember.objects.filter(conversation=self.old, member=self.karan).update(left_at=timezone.now())
        self.dm, _ = chat.start_direct(self.karan, self.priya.pk)
        self.theirs, _ = chat.start_direct(self.priya, self.raj.pk)  # Priya and Raj only
        # Tasks.
        self.banner = _task(o, self.karan, "Send the BluePeak banner set", status="progress")
        self.closed = _task(o, self.karan, "Closed one", status="done")
        self.waiting = _task(o, self.karan, "Waiting for the OK", status="review")
        self.priyas = _task(o, self.priya, "Priya's task")
        self.milk = _task(o, self.karan, "Buy milk", kind="personal", visibility="private", status="todo")
        self.readable = _task(o, self.karan, "Readable personal", kind="personal", visibility="owner_can_read",
                              status="todo")
        # Notes.
        self.owners = _note(o, "Owner plan")
        self.team_ro = _note(o, "Team read only", share="team")
        self.team_rw = _note(o, "Client briefs", share="team", can_edit=True)
        self.mine = _note(o, "Karan private", by=self.karan)
        self.priya_private = _note(o, "Priya private", by=self.priya)
        self.wifi = _note(o, "Office wifi", by=self.karan, kind="secret", share="people", people=[self.priya],
                          share_owner=True)
        # Another company's rows never show.
        oc = self.other
        chat.create_group(oc.owner, "Design team", "", [oc.member.pk])
        _task(oc.owner, oc.member, "Send the BluePeak banner set")
        _note(oc.owner, "Client briefs", share="team", can_edit=True)

    def test_the_member_gets_their_own_targets_only(self) -> None:
        body = self.ok(self.member_get(limit=50))
        keys = [r["key"] for r in body["results"]]
        self.assertCountEqual(keys, [
            f"g{self.design.pk}", f"d{self.dm.pk}", "admin",
            f"t{self.banner.pk}", f"t{self.milk.pk}", f"t{self.readable.pk}",
            f"n{self.team_rw.pk}", f"n{self.mine.pk}", f"n{self.wifi.pk}",
        ])
        # Never: a group they're not in, an announce group, a group they left, someone else's direct chat, a closed
        # or waiting task, someone else's task, a note they can't edit or can't see.
        for absent in (f"g{self.ops.pk}", f"g{self.news.pk}", f"g{self.old.pk}", f"d{self.theirs.pk}",
                       f"t{self.closed.pk}", f"t{self.waiting.pk}", f"t{self.priyas.pk}",
                       f"n{self.owners.pk}", f"n{self.team_ro.pk}", f"n{self.priya_private.pk}"):
            self.assertNotIn(absent, keys)
        self.assertEqual(body["can"], {"new_task": True, "new_note": True, "files": "none"})

    def test_row_shapes(self) -> None:
        rows = {r["key"]: r for r in self.ok(self.member_get(limit=50))["results"]}
        self.assertEqual(rows[f"g{self.design.pk}"] | {"last_at": None}, {
            "kind": "chat", "key": f"g{self.design.pk}", "id": self.design.pk, "chat_kind": "group",
            "title": "Design team", "subtitle": "2 people", "picture_url": None, "last_at": None})
        self.assertEqual(rows[f"d{self.dm.pk}"]["chat_kind"], "direct")
        self.assertEqual((rows[f"d{self.dm.pk}"]["title"], rows[f"d{self.dm.pk}"]["subtitle"]),
                         ("Priya Nair", "Direct chat"))
        self.assertEqual(rows["admin"], {"kind": "chat", "key": "admin", "id": None, "chat_kind": "admin",
                                         "title": "Ananya", "subtitle": "Your manager", "picture_url": None,
                                         "last_at": None})
        task = rows[f"t{self.banner.pk}"]
        self.assertEqual(list(task), ["kind", "key", "id", "title", "subtitle", "status", "last_at"])
        self.assertEqual((task["title"], task["status"]), ("Send the BluePeak banner set", "progress"))
        self.assertTrue(task["last_at"].endswith("Z"))
        note = rows[f"n{self.team_rw.pk}"]
        self.assertEqual(list(note), ["kind", "key", "id", "title", "subtitle", "last_at"])
        self.assertEqual(note["subtitle"], "Shared with the team")
        self.assertEqual(rows[f"n{self.mine.pk}"]["subtitle"], "Only you")

    def test_a_secret_note_shows_its_title_and_sharing_only(self) -> None:
        row = next(r for r in self.ok(self.member_get(limit=50))["results"] if r["key"] == f"n{self.wifi.pk}")
        self.assertEqual(row | {"last_at": None}, {"kind": "note", "key": f"n{self.wifi.pk}", "id": self.wifi.pk,
                                                   "title": "Office wifi", "subtitle": "Shared with 1 person",
                                                   "last_at": None})
        self.assertNotIn("never read", str(self.ok(self.member_get(limit=50))))

    def test_a_task_the_member_marked_done_is_not_listed(self) -> None:
        TaskPerson.objects.filter(task=self.banner, member=self.karan).update(done_at=timezone.now())
        self.assertNotIn(f"t{self.banner.pk}", self.keys(self.member_get(limit=50)))

    def test_the_owner_gets_groups_admin_chats_assigned_tasks_and_their_notes(self) -> None:
        body = self.ok(self.owner_get(limit=50))
        keys = [r["key"] for r in body["results"]]
        self.assertCountEqual(keys, [
            f"g{self.design.pk}", f"g{self.ops.pk}", f"g{self.news.pk}", f"g{self.old.pk}",
            f"a{self.karan.pk}", f"a{self.priya.pk}", f"a{self.raj.pk}",
            # "Done, waiting for your OK" is still open for the owner.
            f"t{self.banner.pk}", f"t{self.priyas.pk}", f"t{self.waiting.pk}",
            f"n{self.owners.pk}", f"n{self.team_ro.pk}", f"n{self.team_rw.pk}",
        ])
        # Never a direct chat, a personal task (even one the owner may read), a closed task, a member's private note
        # or a note the owner can read but not edit.
        self.assertFalse([k for k in keys if k.startswith("d")])
        for absent in (f"t{self.milk.pk}", f"t{self.readable.pk}", f"t{self.closed.pk}",
                       f"n{self.mine.pk}", f"n{self.wifi.pk}", f"n{self.priya_private.pk}"):
            self.assertNotIn(absent, keys)
        rows = {r["key"]: r for r in body["results"]}
        self.assertEqual(rows[f"a{self.karan.pk}"] | {"last_at": None}, {
            "kind": "chat", "key": f"a{self.karan.pk}", "id": self.karan.pk, "chat_kind": "admin",
            "title": "Karan Acme", "subtitle": "Admin chat", "picture_url": None, "last_at": None})
        self.assertEqual(body["can"], {"new_task": True, "new_note": True, "files": "none"})

    def test_an_inactive_member_has_no_admin_chat_row(self) -> None:
        Member.objects.filter(pk=self.raj.pk).update(is_active=False)
        self.assertNotIn(f"a{self.raj.pk}", self.keys(self.owner_get(limit=50)))

    def test_another_company_sees_only_its_own(self) -> None:
        keys = self.keys(self.owner_get(self.other.owner_token, limit=50))
        self.assertEqual(len([k for k in keys if k.startswith("g")]), 1)
        self.assertEqual(len([k for k in keys if k.startswith("t")]), 1)
        self.assertEqual(len([k for k in keys if k.startswith("n")]), 1)
        for k in (f"g{self.design.pk}", f"t{self.banner.pk}", f"n{self.team_rw.pk}", f"a{self.karan.pk}"):
            self.assertNotIn(k, keys)

    def test_newest_first(self) -> None:
        chat.post(self.design, "Hero v3 is up", self.priya, self.design.people.get(member=self.priya))
        devices.send_message(self.owner, self.karan, "", "Please check", "info")
        data = self.ok(self.member_get(limit=50))["results"]
        stamps = [r["last_at"] or "" for r in data]
        self.assertEqual(stamps, sorted(stamps, reverse=True))
        self.assertNotEqual(next(r for r in data if r["key"] == "admin")["last_at"], None)


class QueryTests(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.design = chat.create_group(self.owner, "Design team", "", [self.karan.pk, self.priya.pk])
        self.sales = chat.create_group(self.owner, "Sales", "", [self.karan.pk])
        self.task = _task(self.owner, self.karan, "Design the banner")
        self.other_task = _task(self.owner, self.karan, "Call the bank")
        self.note = _note(self.owner, "Design notes", by=self.karan)

    def test_q_matches_titles(self) -> None:
        keys = self.keys(self.member_get(q="desi"))
        self.assertCountEqual(keys, [f"g{self.design.pk}", f"t{self.task.pk}", f"n{self.note.pk}"])
        self.assertCountEqual(self.keys(self.owner_get(q="DESIGN")), [f"g{self.design.pk}", f"t{self.task.pk}"])
        self.assertEqual(self.keys(self.owner_get(q="karan")), [f"a{self.karan.pk}"])
        self.assertEqual(self.keys(self.member_get(q="anany")), ["admin"])

    def test_a_q_shorter_than_two_characters_is_ignored(self) -> None:
        self.assertEqual(sorted(self.keys(self.member_get(q="d"))), sorted(self.keys(self.member_get())))

    def test_kinds(self) -> None:
        self.assertEqual(self.keys(self.member_get(kinds="note")), [f"n{self.note.pk}"])
        self.assertCountEqual(self.keys(self.member_get(kinds="task, note")),
                              [f"t{self.task.pk}", f"t{self.other_task.pk}", f"n{self.note.pk}"])
        for bad in ("chat,file", "files", ","):
            r = self.member_get(kinds=bad)
            self.assertEqual(r.status_code, 400, bad)
            self.assertEqual(list(r.json()), ["kinds"])
        self.assertEqual(self.owner_get(kinds="people").status_code, 400)

    def test_limit(self) -> None:
        self.assertEqual(len(self.ok(self.member_get(limit=2))["results"]), 2)
        self.assertEqual(len(self.ok(self.member_get())["results"]), 6)  # 2 groups, admin, 2 tasks, 1 note
        for bad in ("0", "51", "x", "-1"):
            r = self.owner_get(limit=bad)
            self.assertEqual((r.status_code, list(r.json())), (400, ["limit"]), bad)

    def test_can_files_follows_drive(self) -> None:
        from z_drive.models import DriveConnection

        DriveConnection.objects.create(owner=self.owner, state=DriveConnection.State.CONNECTED)
        with mock.patch("z_drive.status.drive_enabled", return_value=True):
            self.assertEqual(self.ok(self.member_get())["can"]["files"], "drive")
            self.assertEqual(self.ok(self.owner_get())["can"]["files"], "drive")
            DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.BROKEN)
            self.assertEqual(self.ok(self.member_get())["can"]["files"], "none")
            self.assertEqual(self.ok(self.owner_get())["can"]["files"], "none")

    def test_a_plan_without_team_chat_has_no_chat_or_task_rows(self) -> None:
        plan = Plan.objects.get(code="businesses")
        plan.modules = [m for m in plan.modules if m != "team_chat"]
        plan.save(update_fields=["modules"])
        cache.clear()
        member = self.ok(self.member_get())
        self.assertEqual([r["key"] for r in member["results"]], [f"n{self.note.pk}"])
        self.assertEqual(member["can"], {"new_task": False, "new_note": True, "files": "none"})
        owner = self.ok(self.owner_get())
        self.assertEqual(owner["results"], [])
        self.assertFalse(owner["can"]["new_task"])

    def test_answers_are_not_cached(self) -> None:
        self.assertEqual(self.member_get()["Cache-Control"], "no-store")
        self.assertEqual(self.owner_get()["Cache-Control"], "no-store")


class WhoMayCallTests(_Case):
    def test_member_route_takes_a_member_session_only(self) -> None:
        for header in (f"Device {self.c.device_token}", f"Token {self.c.owner_token}", None):
            r = self.api.get(MEMBER_URL, **({"HTTP_AUTHORIZATION": header} if header else {}))
            self.assertEqual(r.status_code, 401, header)

    def test_owner_route_takes_the_owners_token_only(self) -> None:
        for header in (f"Device {self.c.device_token}", f"Member {self.c.member_token}", None):
            r = self.api.get(OWNER_URL, **({"HTTP_AUTHORIZATION": header} if header else {}))
            self.assertEqual(r.status_code, 401, header)
        staff = User.objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True)
        r = self.api.get(OWNER_URL, HTTP_AUTHORIZATION=f"Token {Token.objects.create(user=staff).key}")
        self.assertEqual(r.status_code, 403)
        self.api.force_login(self.owner)  # a session cookie alone is never enough
        self.assertIn(self.api.get(OWNER_URL).status_code, (401, 403))

    def test_a_member_who_has_not_accepted_the_notice_gets_403(self) -> None:
        _, token = make_session(self.priya, consent_version="")
        r = self.member_get(token)
        self.assertEqual((r.status_code, r.json()["code"]), (403, "consent_required"))

    def test_an_old_app_gets_426_on_both_routes(self) -> None:
        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="9.0")
        AppVersionRule.objects.create(app="zinwe_business", platform="android", min_version="9.0")
        versions.clear_cache()
        r = self.api.get(MEMBER_URL, HTTP_AUTHORIZATION=f"Member {self.c.member_token}",
                         HTTP_X_ZINWE_APP="zinwe/1.9.0 (android; 1)")
        self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"))
        r = self.api.get(OWNER_URL, HTTP_AUTHORIZATION=f"Token {self.c.owner_token}",
                         HTTP_X_ZINWE_APP="zinwe_business/1.9.0 (android; 1)")
        self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"))

    def test_a_pc_is_never_a_member(self) -> None:
        self.assertTrue(Device.objects.filter(owner=self.owner).exists())
        self.assertEqual(self.api.get(OWNER_URL, HTTP_AUTHORIZATION=f"Device {self.c.bare_device_token}").status_code,
                         401)

    def test_old_member_session_after_the_session_ends(self) -> None:
        session, token = make_session(self.priya)
        self.assertEqual(self.member_get(token).status_code, 200)
        type(session).objects.filter(pk=session.pk).update(revoked_at=timezone.now() - timedelta(seconds=1),
                                                          revoke_reason="signed_out")
        self.assertEqual(self.member_get(token).status_code, 401)


class DirectChatRuleTests(_Case):
    """Wave 17 findings 6/16: the picker reads the direct-chat switch and the group mates once per call, not twice
    per direct chat. Its rule must stay `z_chat.can_post`'s for every chat, and the cost must not grow with them."""

    def setUp(self) -> None:
        super().setUp()
        o = self.owner
        self.design = chat.create_group(o, "Design team", "", [self.karan.pk, self.priya.pk])
        self.dm, _ = chat.start_direct(self.karan, self.priya.pk)
        side = chat.create_group(o, "Side", "", [self.karan.pk, self.raj.pk])
        self.raj_dm, _ = chat.start_direct(self.karan, self.raj.pk)
        ConversationMember.objects.filter(conversation=side, member=self.raj).update(left_at=timezone.now())
        self.asha = Member.objects.create(owner=o, name="Asha Rao", email="asha@acme.in")
        chat.create_group(o, "Asha's", "", [self.karan.pk, self.asha.pk])
        self.asha_dm, _ = chat.start_direct(self.karan, self.asha.pk)
        Member.objects.filter(pk=self.asha.pk).update(is_active=False)

    def assert_same_as_can_post(self) -> None:
        member = Member.objects.get(pk=self.karan.pk)
        pairs = chat.conversations_for_member(member)
        allow = chat.settings_for(member.owner).allow_member_dm
        mates = share._group_mates(pairs, member)
        for conv, row in pairs:
            self.assertEqual(share._can_post(conv, row, member, allow, mates), chat.can_post(conv, row, member),
                             conv.name or conv.pk)

    def test_the_rule_matches_can_post_for_every_chat(self) -> None:
        self.assert_same_as_can_post()
        keys = self.keys(self.member_get(limit=50))
        self.assertIn(f"d{self.dm.pk}", keys)
        self.assertNotIn(f"d{self.raj_dm.pk}", keys)  # no group shared any more
        self.assertNotIn(f"d{self.asha_dm.pk}", keys)  # the other person left the team
        ConversationMember.objects.filter(conversation=self.dm, member=self.priya).update(left_at=timezone.now())
        self.assert_same_as_can_post()
        chat.update_settings(self.owner, {"allow_member_dm": False})  # the owner turned direct chats off
        self.assert_same_as_can_post()
        self.assertFalse([k for k in self.keys(self.member_get(limit=50)) if k.startswith("d")])

    def count(self) -> int:
        with CaptureQueriesContext(connection) as ctx:
            self.ok(self.member_get(limit=50, kinds="chat"))
        return len(ctx.captured_queries)

    def test_the_query_count_does_not_grow_with_direct_chats(self) -> None:
        before = self.count()
        team = [Member.objects.create(owner=self.owner, name=f"Mate {i}", email=f"mate{i}@acme.in")
                for i in range(12)]
        chat.create_group(self.owner, "Everyone", "", [self.karan.pk] + [m.pk for m in team])
        for m in team:
            chat.start_direct(self.karan, m.pk)
        self.assertEqual(self.count(), before + 0, "each direct chat must not add queries")
        self.assertLessEqual(before, 9)  # the ceiling today (12 before the fix, with 3 direct chats)


class ShareCountTests(_Case):
    def test_shared_with_counts_people_still_on_the_team(self) -> None:
        # Wave 17 finding 15: a member who left the team no longer counts, as `access.audience` has it.
        note = _note(self.owner, "Brief", by=self.karan, share="people", people=[self.priya, self.raj])
        rows = {r["key"]: r for r in self.ok(self.member_get(limit=50, kinds="note"))["results"]}
        self.assertEqual(rows[f"n{note.pk}"]["subtitle"], "Shared with 2 people")
        Member.objects.filter(pk=self.raj.pk).update(is_active=False)
        rows = {r["key"]: r for r in self.ok(self.member_get(limit=50, kinds="note"))["results"]}
        self.assertEqual(rows[f"n{note.pk}"]["subtitle"], "Shared with 1 person")
