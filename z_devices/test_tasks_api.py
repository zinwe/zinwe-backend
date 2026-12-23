"""
BE-02 / TASK-04, be-tasks D3: the `/api/tasks/` views (contract tasks 2, 5, 6.4, 6.5, 7; C31 = DECISIONS L17-L22).

Who may call is also walked route by route by the auth sweep (`z_apps/test_auth_sweep.py`, rows T1-T3, T5). These
tests cover each kind of caller end to end (owner Token, a PC's Device token, a member session), the Task JSON v2,
the error shapes, and the C31 amendments: L17 order, L18 group 403, L19 created_via from the session, L20 retry after
delete, L22 changed_since (10 s overlap, removal tombstones, keyset cursor).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from datetime import timezone as dt_tz
from typing import Any

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import status

from z_apps._testing import make_company, make_session

from . import task_service
from .models import Device, Task, TaskPerson, TaskRemoval
from .task_service import SYNC_OVERLAP
from .work_tasks import TaskRefused
from .test_task_service import ServiceCase
from .test_plan_limits import PlanTestCase
from .tests import MEMBERS_URL

API = "/api/tasks/"


def url(task_id: int, tail: str = "") -> str:
    return f"{API}{task_id}/{tail}"


class ApiCase(ServiceCase):
    """Owner, Asha (PC self.token + a phone session), Karan and Emily (PCs)."""

    def setUp(self) -> None:
        super().setUp()
        self.phone_session, self.phone = make_session(self.member)
        _, self.karan_phone = make_session(self.karan)

    def as_member(self, token: str | None = None) -> None:
        self.client.credentials(HTTP_AUTHORIZATION=f"Member {token or self.phone}")

    def call(self, method: str, path: str, body: Any = None, **query: Any):  # type: ignore[no-untyped-def]
        with self.captureOnCommitCallbacks(execute=True):
            if method == "get":
                return self.client.get(path, query)
            return getattr(self.client, method)(path, body if body is not None else {}, format="json")

    def ok(self, response: Any, code: int = 200) -> Any:
        self.assertEqual(response.status_code, code, response.content)
        return response.json() if response.content else None

    def listed(self, **query: Any) -> list[int]:
        return [t["id"] for t in self.ok(self.call("get", API, **query))["results"]]


# --- Each kind of caller ----------------------------------------------------------------------------------------


class OwnerApiTests(ApiCase):
    def test_create_answers_the_v2_task_json(self) -> None:
        self.as_owner()
        body = self.ok(self.call("post", API, {
            "title": "Send the GST invoice", "who": {"member_ids": [self.member.pk, self.karan.pk]},
            "due": {"date": "2026-12-12", "time": "16:00"}, "priority": "high",
            "checklist": [{"title": "Draft", "owner_id": self.karan.pk}, "Send"], "client_id": "web-0001-abcd",
        }), 201)
        for key in ("id", "rev", "kind", "visibility", "title", "note", "due", "due_at", "priority", "status", "people",
                    "steps", "created_by", "created_by_member_id", "created_via", "source", "my_undo", "client_id",
                    "deleted", "created_at", "updated_at", "message_id", "chat", "activity"):
            self.assertIn(key, body)
        self.assertEqual((body["kind"], body["visibility"], body["created_by"], body["created_via"]),
                         ("assigned", "team", "owner", "dashboard"))
        self.assertEqual(body["due"], {"date": "2026-12-12", "time": "16:00"})
        self.assertEqual((body["client_id"], body["deleted"], body["source"]), ("web-0001-abcd", False, None))
        self.assertNotIn("me", body)  # the owner has no `me`
        self.assertEqual([p["member_id"] for p in body["people"]], [self.member.pk, self.karan.pk])
        # The same client_id again: 200 with that task, nothing new.
        again = self.ok(self.call("post", API, {"title": "Other", "who": {"member_ids": [self.member.pk]},
                                                "client_id": "web-0001-abcd"}))
        self.assertEqual(again["id"], body["id"])
        self.assertEqual(Task.objects.count(), 1)

    def test_list_envelope_detail_and_filters(self) -> None:
        a = self.assigned(title="A")
        b = self.assigned(title="B", who={"member_ids": [self.karan.pk]})
        self.as_owner()
        page = self.ok(self.call("get", API))
        self.assertEqual(set(page), {"results", "next_cursor", "server_time"})
        self.assertEqual([t["id"] for t in page["results"]], [b.pk, a.pk])
        self.assertIsNone(page["next_cursor"])
        self.assertEqual(self.listed(member=self.karan.pk), [b.pk])
        self.assertEqual(self.ok(self.call("get", url(a.pk)))["title"], "A")
        self.assertEqual(self.call("get", url(999999)).status_code, 404)
        self.assertIn("view", self.ok(self.call("get", API, view="day", cursor="x"), 400))  # D6: the board loads in full
        self.assertIn("order", self.ok(self.call("get", API, order="priority"), 400))

    def test_patch_applies_mode_and_if_rev_conflicts(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]})
        self.as_owner()
        body = self.ok(self.call("patch", url(task.pk), {"mode": "any", "due": {"date": "2026-12-20"}}))
        self.assertEqual(body["mode"], "any")  # P2
        self.assertEqual(body["due"], {"date": "2026-12-20", "time": None})
        stale = self.ok(self.call("patch", url(task.pk), {"title": "New", "if_rev": body["rev"] - 1}), 409)
        self.assertEqual((stale["code"], stale["task"]["id"], stale["task"]["title"]),
                         ("conflict", task.pk, "Send the GST invoice"))
        self.assertEqual(self.ok(self.call("patch", url(task.pk), {"title": "New", "if_rev": body["rev"]}))["title"],
                         "New")
        self.assertEqual(self.ok(self.call("patch", url(task.pk), {"title": " "}), 400), {"title": ["Give the task a title."]})

    def test_owner_actions_undo_and_move_due(self) -> None:
        task = self.assigned()
        self.as_owner()
        moved = self.ok(self.call("post", url(task.pk, "action/"), {"action": "move_due",
                                                                       "due": {"date": "2026-12-24", "time": "10:30"}}))
        self.assertEqual(moved["due"], {"date": "2026-12-24", "time": "10:30"})
        approved = self.ok(self.call("post", url(task.pk, "action/"), {"action": "approve"}))
        self.assertEqual(approved["my_undo"]["action"], "approved")
        undone = self.ok(self.call("post", url(task.pk, "action/"), {"action": "undo"}))
        self.assertIsNone(undone["my_undo"])
        self.ok(self.call("post", url(task.pk, "action/"), {"action": "undo"}))  # a repeat undo: unchanged, 200
        # The owner approves after the member's done: the member's undo is refused with the task as it is now.
        self.as_member()
        self.ok(self.call("post", url(task.pk, "action/"), {"action": "done"}))
        self.as_owner()
        self.ok(self.call("post", url(task.pk, "action/"), {"action": "approve"}))
        self.as_member()
        again = self.ok(self.call("post", url(task.pk, "action/"), {"action": "undo"}), 409)
        self.assertEqual((again["code"], again["task"]["id"], again["task"]["status"]),
                         ("undo_conflict", task.pk, "approved"))
        self.assertIn("me", again["task"])
        self.as_owner()
        self.assertEqual(self.ok(self.call("post", url(task.pk, "action/"), {"action": "start"}), 400),
                         {"action": ["That isn't something you can do to a task."]})

    def test_owner_cannot_delete_or_reach_a_private_personal_task(self) -> None:
        task = self.assigned()
        own = self.personal()
        self.as_owner()
        self.assertEqual(self.ok(self.call("delete", url(task.pk)), 403), {"detail": "Cancel it instead."})
        self.assertNotIn(own.pk, self.listed(scope="all", status="all"))
        for method, tail, body in (("get", "", None), ("patch", "", {"title": "x"}), ("delete", "", None),
                                   ("post", "action/", {"action": "approve"}), ("get", "chat/", None),
                                   ("post", "chat/", {"body": "hi"}), ("post", "chat/read/", None)):
            self.assertEqual(self.call(method, url(own.pk, tail), body).status_code, 404, (method, tail))

    def test_owner_reads_but_never_edits_an_owner_can_read_personal_task(self) -> None:
        own = self.personal()
        Task.objects.filter(pk=own.pk).update(visibility=Task.Visibility.OWNER_CAN_READ)
        self.as_owner()
        self.assertEqual(self.ok(self.call("get", url(own.pk)))["visibility"], "owner_can_read")
        self.assertEqual(self.call("patch", url(own.pk), {"title": "x"}).status_code, 403)
        self.assertEqual(self.call("post", url(own.pk, "action/"), {"action": "approve"}).status_code, 403)
        line = self.ok(self.call("post", url(own.pk, "chat/"), {"body": "How is it going?"}), 201)
        self.assertEqual(line["by"]["kind"], "owner")

    def test_attachment_ids_must_name_files_d5(self) -> None:
        self.as_owner()
        refused = self.ok(self.call("post", API, {"title": "x", "who": {"member_ids": [self.member.pk]},
                                                   "attachment_ids": ["7f0c"]}), 400)
        self.assertIn("attachment_ids", refused)
        self.assertEqual(Task.objects.count(), 0)


class MemberSessionApiTests(ApiCase):
    def test_personal_create_records_the_session_app_l19(self) -> None:
        self.as_member()
        body = self.ok(self.call("post", API, {"title": "Call the bank", "who": {"me": True},
                                                "due": {"date": "2026-12-12"}}), 201)
        self.assertEqual((body["kind"], body["visibility"], body["created_by"], body["created_by_member_id"]),
                         ("personal", "private", "member", self.member.pk))
        self.assertEqual(body["created_via"], "member_app")
        self.assertEqual(body["status"], "todo")
        self.assertIn("me", body)
        _, web = make_session(self.member, platform="web", device_name="Chrome")
        self.as_member(web)
        self.assertEqual(self.ok(self.call("post", API, {"title": "Web", "who": {"me": True}}), 201)["created_via"],
                         "member_web")
        _, ext = make_session(self.member, app="extension", platform="chrome")
        self.as_member(ext)
        self.assertEqual(self.ok(self.call("post", API, {"title": "Ext", "who": {"me": True}}), 201)["created_via"],
                         "extension")
        self.as_member()  # a client that names its app keeps it
        self.assertEqual(self.ok(self.call("post", API, {"title": "Voice", "who": {"me": True},
                                                          "created_via": "android"}), 201)["created_via"], "android")

    def test_a_member_creates_for_themselves_only_l18(self) -> None:
        from z_chat import services as chat

        group = chat.create_group(self.owner, "Launch", member_ids=[self.member.pk, self.karan.pk])
        self.as_member()
        for who in ({"group_id": group.pk}, {"me": True, "group_id": group.pk}, {"member_ids": [self.karan.pk]}):
            body = self.ok(self.call("post", API, {"title": "x", "who": who}), 403)
            self.assertEqual(body["code"], "assign_not_allowed", who)
        self.assertEqual(Task.objects.count(), 0)
        self.assertEqual(self.ok(self.call("post", API, {"title": "x", "who": {}}), 400), {"who": ["Say who the task is for."]})

    def test_files_need_a_pc(self) -> None:
        self.as_member()
        body = self.ok(self.call("post", API, {"title": "x", "who": {"me": True}, "attachment_ids": ["7f0c"]}), 403)
        self.assertEqual(body["code"], "files_need_pc")
        self.assertEqual(Task.objects.count(), 0)

    def test_retry_after_delete_answers_the_tombstone_l20(self) -> None:
        self.as_member()
        made = self.ok(self.call("post", API, {"title": "Call the bank", "who": {"me": True},
                                                "client_id": "todo-0009-zzzz"}), 201)
        self.assertEqual(self.call("delete", url(made["id"])).status_code, 204)
        again = self.call("post", API, {"title": "Call the bank", "who": {"me": True}, "client_id": "todo-0009-zzzz"})
        body = self.ok(again, 200)
        self.assertEqual((body["id"], body["deleted"]), (made["id"], True))
        self.assertIsNotNone(body["deleted_at"])
        self.assertEqual(Task.objects.count(), 1)
        self.assertEqual(self.call("get", url(made["id"])).status_code, 404)  # gone from a plain read

    def test_one_list_with_scope_and_the_me_block(self) -> None:
        assigned = self.assigned()
        own = self.personal()
        theirs = self.assigned(who={"member_ids": [self.karan.pk]})
        self.as_member()
        self.assertEqual(self.listed(), [own.pk, assigned.pk])
        self.assertEqual(self.listed(scope="personal"), [own.pk])
        self.assertEqual(self.listed(scope="assigned"), [assigned.pk])
        self.assertNotIn(theirs.pk, self.listed(status="all"))
        self.assertEqual(self.call("get", url(theirs.pk)).status_code, 404)
        detail = self.ok(self.call("get", url(assigned.pk)))
        self.assertEqual(detail["me"]["state"], "sent")

    def test_member_actions_edits_and_undo(self) -> None:
        task = self.assigned()
        own = self.personal(checklist=["One", "Two"])
        self.as_member()
        self.assertEqual(self.call("patch", url(task.pk), {"title": "x"}).status_code, 403)
        self.assertEqual(self.call("delete", url(task.pk)).status_code, 403)
        self.assertEqual(self.ok(self.call("post", url(task.pk, "action/"), {"action": "approve"}), 400),
                         {"action": ["That isn't something you can do to a task."]})
        done = self.ok(self.call("post", url(task.pk, "action/"), {"action": "done"}))
        self.assertEqual((done["status"], done["my_undo"]["action"]), ("review", "done"))
        self.assertEqual(self.ok(self.call("post", url(task.pk, "action/"), {"action": "undo",
                                                                              "undo_of": done["my_undo"]["activity_id"]}))
                         ["my_undo"], None)
        edited = self.ok(self.call("patch", url(own.pk), {"title": "Call the bank today", "priority": "high"}))
        self.assertEqual((edited["title"], edited["priority"]), ("Call the bank today", "high"))
        self.assertEqual(self.ok(self.call("patch", url(own.pk), {"mode": "any"}), 400),
                         {"mode": ["Your own task has no team mode."]})
        step = edited["steps"][0]["id"]
        self.assertEqual(self.ok(self.call("post", url(own.pk, "action/"), {"action": "tick", "step_id": step}))
                         ["status"], "progress")

    def test_task_chat_and_private_tasks_have_none(self) -> None:
        task = self.assigned()
        own = self.personal()
        self.as_member()
        line = self.ok(self.call("post", url(task.pk, "chat/"), {"body": "On it."}), 201)
        self.assertEqual(set(line), {"id", "by", "body", "at", "via"})  # v2.0 V8 `via`
        self.assertEqual((line["by"]["kind"], line["by"]["member_id"]), ("member", self.member.pk))
        self.assertEqual([x["id"] for x in self.ok(self.call("get", url(task.pk, "chat/")))], [line["id"]])
        self.assertEqual(self.ok(self.call("post", url(task.pk, "chat/read/"))), {"ok": True})
        self.assertEqual(self.ok(self.call("post", url(own.pk, "chat/"), {"body": "x"}), 403),
                         {"detail": "Private tasks have no chat."})
        self.assertEqual(self.ok(self.call("get", url(own.pk, "chat/"))), [])
        self.as_owner()
        self.assertEqual([x["body"] for x in self.ok(self.call("get", url(task.pk, "chat/")))], ["On it."])

    def test_another_companys_member_gets_404(self) -> None:
        task = self.assigned()
        other = make_company("other")
        self.as_member(other.member_token)
        for method, tail, body in (("get", "", None), ("patch", "", {"title": "x"}), ("delete", "", None),
                                   ("post", "action/", {"action": "done"}), ("get", "chat/", None),
                                   ("post", "chat/", {"body": "x"}), ("post", "chat/read/", None)):
            self.assertEqual(self.call(method, url(task.pk, tail), body).status_code, 404, (method, tail))
        self.assertEqual(self.listed(status="all"), [])

    def test_a_signed_out_session_gets_401_with_its_code(self) -> None:
        self.phone_session.revoked_at = timezone.now()
        self.phone_session.save(update_fields=["revoked_at"])
        self.as_member()
        response = self.call("get", API)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "session_revoked")


class DeviceApiTests(ApiCase):
    def test_a_pc_with_a_member_uses_the_same_api(self) -> None:
        task = self.assigned()
        self.as_device(self.token)
        page = self.ok(self.call("get", API))
        self.assertEqual([t["id"] for t in page["results"]], [task.pk])
        self.assertIn("me", page["results"][0])
        made = self.ok(self.call("post", API, {"title": "From the tray", "who": {"me": True}}), 201)
        self.assertEqual((made["kind"], made["created_via"]), ("personal", "windows"))
        self.assertEqual(self.ok(self.call("post", url(task.pk, "action/"), {"action": "start"}))["status"], "progress")

    def test_a_pc_without_a_member_is_refused(self) -> None:
        from z_apps._testing import make_device

        _, bare = make_device(self.owner, None, "SPARE-PC")
        self.as_device(bare)
        self.assertEqual(self.call("get", API).status_code, 403)
        self.assertEqual(self.call("post", API, {"title": "x", "who": {"me": True}}).status_code, 403)


class PlanGateApiTests(PlanTestCase):
    """Tasks ride on team_chat: the owner gets 403 (module named), a PC or phone an empty list and 403 elsewhere."""

    def setUp(self) -> None:
        super().setUp()
        self.token = self.enroll().json()["device_token"]
        self.as_owner()
        self.task_id = self.client.post(f"{MEMBERS_URL}{self.member.id}/tasks/", {"title": "x"}, format="json").json()["id"]
        self.use_plan("startups")  # no team_chat in the split

    def test_v17_api_is_gated_too(self) -> None:
        self.as_owner()
        for response in (self.client.get(API), self.client.get(url(self.task_id)),
                         self.client.post(API, {"title": "x", "who": {"member_ids": [self.member.pk]}}, format="json")):
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json()["module"], "team_chat")
        _, phone = make_session(self.member)
        for header in (f"Device {self.token}", f"Member {phone}"):
            self.client.credentials(HTTP_AUTHORIZATION=header)
            page = self.client.get(API).json()
            self.assertEqual((page["results"], page["next_cursor"]), ([], None))
            # Review #4: the same plan body as the owner's, so a member client can tell a plan lock from other 403s.
            for response in (self.client.get(url(self.task_id)),
                             self.client.post(API, {"title": "x", "who": {"me": True}}, format="json"),
                             self.client.post(url(self.task_id, "action/"), {"action": "start"}, format="json")):
                self.assertEqual(response.status_code, 403, header)
                self.assertEqual((response.json()["code"], response.json()["module"]), ("plan_feature", "team_chat"))
        self.assertEqual(Task.objects.count(), 1)


# --- C31: order (L17) and changed_since (L22) --------------------------------------------------------------------


class OrderL17Tests(ApiCase):
    def make_at(self, title: str, minutes_ago: int, **kw: Any) -> Task:
        task = self.assigned(title=title, **kw)
        at = timezone.now() - timedelta(minutes=minutes_ago)
        Task.objects.filter(pk=task.pk).update(created_at=at, updated_at=at, status_changed_at=at)
        return task

    def test_every_order_keeps_open_before_done(self) -> None:
        done_soon = self.make_at("done, due soon", 5, due={"date": date(2026, 12, 1), "time": None})
        open_late = self.make_at("open, due late", 30, due={"date": date(2027, 3, 1), "time": None})
        open_none = self.make_at("open, no due", 40)
        Task.objects.filter(pk=done_soon.pk).update(status="approved", updated_at=timezone.now())
        self.assertEqual(self.ids(self.boss, status="all", order="due"), [open_late.pk, open_none.pk, done_soon.pk])
        self.assertEqual(self.ids(self.boss, status="all", order="updated"), [open_late.pk, open_none.pk, done_soon.pk])
        self.assertEqual(self.ids(self.boss, status="all"), [open_late.pk, open_none.pk, done_soon.pk])
        self.as_owner()
        self.assertEqual(self.listed(status="all", order="due"), [open_late.pk, open_none.pk, done_soon.pk])

    def test_due_ties_go_newest_first(self) -> None:
        older = self.make_at("older", 20, due={"date": date(2027, 1, 2), "time": None})
        newer = self.make_at("newer", 10, due={"date": date(2027, 1, 2), "time": None})
        self.assertEqual(self.ids(self.boss, order="due"), [newer.pk, older.pk])


class SyncL22Tests(ApiCase):
    def make_at(self, title: str, minutes_ago: int, **kw: Any) -> Task:
        task = self.assigned(title=title, **kw)
        at = timezone.now() - timedelta(minutes=minutes_ago)
        Task.objects.filter(pk=task.pk).update(created_at=at, updated_at=at, status_changed_at=at)
        return task

    def test_server_time_overlaps_by_ten_seconds(self) -> None:
        self.as_owner()
        before = timezone.now()
        server_time = parse_datetime(self.ok(self.call("get", API))["server_time"])
        after = timezone.now()
        self.assertEqual(SYNC_OVERLAP, timedelta(seconds=10))
        self.assertTrue(before - SYNC_OVERLAP <= server_time <= after - SYNC_OVERLAP)
        # A write saved 5 s before the query (committed after it) is inside the next window.
        late = self.assigned(title="late commit")
        Task.objects.filter(pk=late.pk).update(updated_at=server_time + timedelta(seconds=5))
        self.assertIn(late.pk, self.listed(changed_since=server_time.isoformat()))

    def pages(self, actor_kind: str = "owner", **query: Any) -> list[int]:
        seen: list[int] = []
        cursor = ""
        for _ in range(50):
            page = self.ok(self.call("get", API, cursor=cursor, **query))
            seen += [t["id"] for t in page["results"]]
            if not page["next_cursor"]:
                return seen
            cursor = page["next_cursor"]
        self.fail("paging never ended")

    def test_keyset_cursor_walks_every_order_with_ties(self) -> None:
        made = [self.make_at(f"t{i}", 10, due={"date": date(2027, 1, 1 + i % 3), "time": None} if i % 2 else None)
                for i in range(7)]  # identical created_at: the id breaks the tie
        Task.objects.filter(pk=made[0].pk).update(status="approved")
        self.as_owner()
        for order in ("newest", "due", "updated"):
            whole = self.listed(status="all", order=order, limit=300)
            self.assertEqual(sorted(whole), sorted(t.pk for t in made), order)
            self.assertEqual(self.pages(status="all", order=order, limit=2), whole, order)
        self.assertEqual(self.listed(status="all")[-1], made[0].pk)  # done after open (L17)

    def test_an_insert_between_pages_neither_repeats_nor_skips(self) -> None:
        made = [self.make_at(f"t{i}", 10 - i) for i in range(4)]
        self.as_owner()
        first = self.ok(self.call("get", API, limit=2))
        self.make_at("newcomer", 0)  # sorts first (newest): an offset cursor would repeat a row
        rest = self.ok(self.call("get", API, limit=10, cursor=first["next_cursor"]))
        got = [t["id"] for t in first["results"]] + [t["id"] for t in rest["results"]]
        self.assertEqual(got, [t.pk for t in reversed(made)])

    def test_a_cursor_works_only_for_its_order(self) -> None:
        for i in range(3):
            self.make_at(f"t{i}", 5 - i)
        self.as_owner()
        cursor = self.ok(self.call("get", API, limit=1))["next_cursor"]
        self.assertEqual(self.ok(self.call("get", API, order="due", cursor=cursor), 400),
                         {"cursor": ["That cursor isn't valid."]})
        self.assertEqual(self.call("get", API, cursor="nonsense!").status_code, 400)
        self.assertEqual(self.call("get", API, cursor="eyJvIjoibmV3ZXN0In0").status_code, 400)  # {"o":"newest"}

    def tombstones(self, **query: Any) -> dict[int, dict[str, Any]]:
        page = self.ok(self.call("get", API, status="all", **query))
        return {t["id"]: t for t in page["results"] if t.get("removed")}

    def test_an_any_mode_take_leaves_a_tombstone_for_the_others(self) -> None:
        task = self.assigned(who={"member_ids": [self.member.pk, self.karan.pk]}, mode="any")
        mark = (timezone.now() - timedelta(seconds=1)).isoformat()
        rev_before = Task.objects.get(pk=task.pk).rev
        self.as_member(self.karan_phone)
        self.ok(self.call("post", url(task.pk, "action/"), {"action": "start"}))
        self.as_member()
        gone = self.tombstones(changed_since=mark)
        self.assertEqual(set(gone), {task.pk})
        # C33 (L46): exactly {id, rev, kind, removed: true, reason, updated_at}; `reason` is a task.removed word.
        self.assertEqual(set(gone[task.pk]), {"id", "rev", "kind", "removed", "reason", "updated_at"})
        self.assertIs(gone[task.pk]["removed"], True)
        self.assertEqual((gone[task.pk]["reason"], gone[task.pk]["kind"]), ("taken", "assigned"))
        self.assertGreater(gone[task.pk]["rev"], rev_before)
        self.assertNotIn("deleted", gone[task.pk])  # `deleted` stays the personal-task delete flag
        self.assertNotIn("title", gone[task.pk])  # nothing of the task's content
        self.assertEqual(self.tombstones(), {})  # only on changed_since syncs
        self.as_member(self.karan_phone)
        self.assertEqual(self.tombstones(changed_since=mark), {})  # Karan still has it

    def test_a_reassign_leaves_a_tombstone_for_the_old_person(self) -> None:
        task = self.assigned()
        mark = (timezone.now() - timedelta(seconds=1)).isoformat()
        self.as_owner()
        self.ok(self.call("post", url(task.pk, "action/"), {"action": "reassign", "member_id": self.karan.pk}))
        self.as_member()
        self.assertEqual(self.tombstones(changed_since=mark)[task.pk]["reason"], "unassigned")
        self.assertEqual(self.tombstones(changed_since=mark, scope="personal"), {})
        self.as_owner()
        self.assertEqual(self.tombstones(changed_since=mark), {})  # the owner still sees it

    def test_undoing_an_approve_tombstones_the_deleted_repeat_copy(self) -> None:
        task = self.assigned(repeat="week")
        self.as_owner()
        self.ok(self.call("post", url(task.pk, "action/"), {"action": "approve"}))
        copy = Task.objects.get(repeat_of=task)
        mark = (timezone.now() - timedelta(seconds=1)).isoformat()
        self.ok(self.call("post", url(task.pk, "action/"), {"action": "undo"}))
        self.assertFalse(Task.objects.filter(pk=copy.pk).exists())
        self.assertEqual(self.tombstones(changed_since=mark)[copy.pk]["reason"], "deleted")
        self.as_member()
        self.assertEqual(self.tombstones(changed_since=mark)[copy.pk]["reason"], "deleted")
        self.as_member(self.karan_phone)
        self.assertEqual(self.tombstones(changed_since=mark), {})

    def test_tombstones_page_after_the_tasks(self) -> None:
        mark = timezone.now() - timedelta(seconds=1)
        kept = [self.assigned(title=f"kept {i}") for i in range(2)]
        for i in range(3):
            TaskRemoval.objects.create(task_id=900000 + i, owner=self.owner, member=self.member, rev=5,
                                       reason="unassigned", at=timezone.now())
        TaskRemoval.objects.create(task_id=kept[0].pk, owner=self.owner, member=self.member, rev=2,
                                   reason="unassigned", at=timezone.now())  # visible again: left out
        TaskRemoval.objects.create(task_id=800000, owner=self.owner, member=self.karan, rev=5, reason="taken")
        self.as_member()
        seen: list[tuple[int, bool]] = []
        cursor = ""
        for _ in range(10):
            page = self.ok(self.call("get", API, changed_since=mark.isoformat(), limit=2, cursor=cursor))
            self.assertLessEqual(len(page["results"]), 2)
            seen += [(t["id"], bool(t.get("removed"))) for t in page["results"]]
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(seen, [(kept[1].pk, False), (kept[0].pk, False),
                                (900000, True), (900001, True), (900002, True)])

    def test_service_returns_removals_apart_from_tasks(self) -> None:
        TaskRemoval.objects.create(task_id=777, owner=self.owner, member=None, rev=3, reason="deleted")
        page = task_service.list_tasks(self.boss, changed_since=timezone.now() - timedelta(minutes=1))
        self.assertEqual(page["results"], [])
        self.assertEqual([r.task_id for r in page["removed"]], [777])
        self.assertEqual(task_service.list_tasks(self.boss)["removed"], [])
        self.assertIsInstance(page["server_time"], datetime)


# --- D3 review fixes ---------------------------------------------------------------------------------------------


def _cursor(payload: dict[str, Any]) -> str:
    import base64
    import json

    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


class SyncWalkFixTests(ApiCase):
    """Review #1/#9 (one server_time per walk), #2/#12 (crafted cursors), #10 (changed_since ignores status)."""

    def make_at(self, title: str, minutes_ago: int, **kw: Any) -> Task:
        task = self.assigned(title=title, **kw)
        at = timezone.now() - timedelta(minutes=minutes_ago)
        Task.objects.filter(pk=task.pk).update(created_at=at, updated_at=at, status_changed_at=at)
        return task

    def test_every_page_answers_page_ones_server_time_however_long_paging_takes(self) -> None:
        from unittest import mock

        for i in range(3):
            self.make_at(f"t{i}", 10 - i)
        self.as_owner()
        first = self.ok(self.call("get", API, limit=1))
        sent = first["results"][0]["id"]
        # The owner edits the task page 1 already sent; the client loads the other pages 30 s later.
        self.ok(self.call("patch", url(sent), {"title": "Edited after page 1"}))
        later = timezone.now() + timedelta(seconds=30)
        cursor, stamps = first["next_cursor"], [first["server_time"]]
        with mock.patch("django.utils.timezone.now", return_value=later):
            while cursor:
                page = self.ok(self.call("get", API, limit=1, cursor=cursor))
                stamps.append(page["server_time"])
                cursor = page["next_cursor"]
        self.assertEqual(len(stamps), 3)
        self.assertEqual(set(stamps), {first["server_time"]})
        # The next sync from the walk's server_time brings the edit (a per-page server_time lost it for good).
        synced = self.ok(self.call("get", API, changed_since=stamps[-1]))["results"]
        self.assertEqual([(t["id"], t["title"]) for t in synced if t["id"] == sent], [(sent, "Edited after page 1")])

    def test_the_tombstone_pages_keep_the_walks_server_time(self) -> None:
        mark = timezone.now() - timedelta(seconds=1)
        self.assigned(title="kept")
        for i in range(3):
            TaskRemoval.objects.create(task_id=900000 + i, owner=self.owner, member=self.member, rev=5,
                                       reason="unassigned", at=timezone.now())
        self.as_member()
        stamps, cursor = [], ""
        for _ in range(10):
            page = self.ok(self.call("get", API, changed_since=mark.isoformat(), limit=1, cursor=cursor))
            stamps.append(page["server_time"])
            cursor = page["next_cursor"]
            if not cursor:
                break
        self.assertEqual(len(stamps), 4)
        self.assertEqual(len(set(stamps)), 1)

    def test_crafted_cursors_answer_400_never_500(self) -> None:
        self.make_at("t0", 5)
        self.make_at("t1", 4)
        self.as_owner()
        good = self.ok(self.call("get", API, limit=1))["server_time"]
        when = timezone.now().isoformat()
        bad = {"cursor": ["That cursor isn't valid."]}
        for payload, since in (
            ({"o": "newest", "s": good, "p": "t", "k": [0, "2026-13-45T00:00:00+00:00"], "i": 1}, None),
            ({"o": "due", "s": good, "p": "t", "k": [0, "2026-02-30T10:00:00", "2026-01-01T00:00:00"], "i": 1}, None),
            ({"o": "newest", "s": good, "p": "g", "a": "2026-13-45T00:00:00+00:00", "i": 1}, when),
            ({"o": "newest", "s": good, "p": "g", "a": when}, when),  # a keyset time with no id
            ({"o": "newest", "s": good, "p": "g", "a": when, "i": None}, when),
            ({"o": "newest", "s": good, "p": "g", "a": None, "i": 5}, when),  # an id with no time
            ({"o": "newest", "p": "t", "k": [0, when], "i": 1}, None),  # no server_time
            ({"o": "newest", "s": "2026-13-45T00:00:00", "p": "t", "k": [0, when], "i": 1}, None),
            ({"o": "newest", "s": 12, "p": "t", "k": [0, when], "i": 1}, None),
        ):
            query = {"cursor": _cursor(payload)}
            if since:
                query["changed_since"] = (timezone.now() - timedelta(minutes=1)).isoformat()
            self.assertEqual(self.ok(self.call("get", API, **query), 400), bad, payload)
        # The service raises the same plain refusal.
        with self.assertRaises(TaskRefused):
            task_service.list_tasks(self.boss, changed_since=timezone.now() - timedelta(minutes=1),
                                    cursor=_cursor({"o": "newest", "s": good, "p": "g", "a": when}))

    def test_a_delta_sync_returns_a_task_that_became_done_whatever_the_status(self) -> None:
        task = self.assigned()
        self.as_member()
        mark = self.ok(self.call("get", API))["server_time"]
        self.ok(self.call("post", url(task.pk, "action/"), {"action": "done"}))  # review: done for Asha
        self.assertEqual(self.listed(), [])  # a full load of open tasks leaves it out
        synced = self.ok(self.call("get", API, changed_since=mark))["results"]  # default status=open
        self.assertEqual([(t["id"], t["status"]) for t in synced], [(task.pk, "review")])
        self.assertEqual([t["id"] for t in self.ok(self.call("get", API, changed_since=mark, status="done"))
                          ["results"]], [task.pk])
        self.as_owner()
        mark = self.ok(self.call("get", API))["server_time"]
        self.ok(self.call("post", url(task.pk, "action/"), {"action": "approve"}))  # done for the owner
        synced = self.ok(self.call("get", API, changed_since=mark))["results"]
        self.assertEqual([(t["id"], t["status"]) for t in synced], [(task.pk, "approved")])
        # ...and an open task still comes back to a status=done delta sync.
        fresh = self.assigned(title="fresh")
        self.assertIn(fresh.pk, [t["id"] for t in self.ok(self.call("get", API, changed_since=mark, status="done"))
                                 ["results"]])

    def test_a_sync_older_than_the_tombstone_keep_asks_for_a_full_load(self) -> None:
        from .task_gone import KEEP

        self.as_owner()
        too_old = (timezone.now() - KEEP - timedelta(minutes=1)).isoformat()
        body = self.ok(self.call("get", API, changed_since=too_old), 400)
        self.assertEqual(list(body), ["changed_since"])
        recent = (timezone.now() - KEEP + timedelta(minutes=1)).isoformat()
        self.ok(self.call("get", API, changed_since=recent))


class C33ContractTests(ApiCase):
    """tasks C33 (DECISIONS L46-L48) as written: tombstone shape, changed_since rules (a)-(d)."""

    def test_l46_a_removal_tombstone_is_exactly_the_c33_shape(self) -> None:
        task = self.assigned()
        mark = (timezone.now() - timedelta(seconds=1)).isoformat()
        self.as_owner()
        self.ok(self.call("post", url(task.pk, "action/"), {"action": "reassign", "member_id": self.karan.pk}))
        self.as_member()
        page = self.ok(self.call("get", API, changed_since=mark))
        gone = [t for t in page["results"] if t.get("removed")]
        self.assertEqual(len(gone), 1)
        self.assertEqual(set(gone[0]), {"id", "rev", "kind", "removed", "reason", "updated_at"})
        self.assertEqual((gone[0]["id"], gone[0]["kind"], gone[0]["removed"], gone[0]["reason"]),
                         (task.pk, "assigned", True, "unassigned"))
        self.assertIn(gone[0]["reason"], ("deleted", "unassigned", "taken"))  # the 8 task.removed words
        self.assertIsNotNone(parse_datetime(gone[0]["updated_at"]))

    def test_l46_a_deleted_personal_task_keeps_the_deleted_flag_not_removed(self) -> None:
        self.as_member()
        made = self.ok(self.call("post", API, {"title": "Gone soon", "who": {"me": True}}), 201)
        mark = self.ok(self.call("get", API))["server_time"]
        self.assertEqual(self.call("delete", url(made["id"])).status_code, 204)
        rows = [t for t in self.ok(self.call("get", API, changed_since=mark))["results"] if t["id"] == made["id"]]
        self.assertEqual(len(rows), 1)
        self.assertIs(rows[0]["deleted"], True)
        self.assertNotIn("removed", rows[0])

    def test_l48b_older_than_90_days_answers_400_on_changed_since(self) -> None:
        from .task_gone import KEEP

        self.assertEqual(KEEP, timedelta(days=90))
        self.as_member()
        body = self.ok(self.call("get", API, changed_since=(timezone.now() - timedelta(days=91)).isoformat()), 400)
        self.assertEqual(list(body), ["changed_since"])
        self.assertIsInstance(body["changed_since"], list)
        self.assertTrue(all(isinstance(m, str) and m for m in body["changed_since"]))

    def test_l48d_other_filters_still_apply_on_a_delta(self) -> None:
        mine = self.assigned(title="Asha's")
        karans = self.assigned(title="Karan's", who={"member_ids": [self.karan.pk]})
        self.as_owner()
        mark = (timezone.now() - timedelta(seconds=1)).isoformat()
        self.ok(self.call("patch", url(mine.pk), {"title": "Asha's, edited"}))
        self.ok(self.call("patch", url(karans.pk), {"title": "Karan's, edited"}))
        both = [t["id"] for t in self.ok(self.call("get", API, changed_since=mark))["results"]]
        self.assertEqual(set(both), {mine.pk, karans.pk})
        only = [t["id"] for t in self.ok(self.call("get", API, changed_since=mark, member=self.karan.pk))["results"]]
        self.assertEqual(only, [karans.pk])
        self.as_member()
        own = self.personal(title="Mine")
        assigned_only = self.ok(self.call("get", API, changed_since=mark, scope="assigned"))["results"]
        self.assertNotIn(own.pk, [t["id"] for t in assigned_only])
        personal_only = self.ok(self.call("get", API, changed_since=mark, scope="personal"))["results"]
        self.assertEqual([t["id"] for t in personal_only], [own.pk])


class RemovalPruneTests(ApiCase):
    """Review #5/#14: removal tombstones are pruned after task_gone.KEEP by run_jobs."""

    def test_prune_deletes_only_rows_past_keep(self) -> None:
        from z_main.management.commands.run_jobs import JOBS

        from . import task_gone

        now = timezone.now()
        old = TaskRemoval.objects.create(task_id=1, owner=self.owner, member=self.member, rev=2, reason="taken",
                                         at=now - task_gone.KEEP - timedelta(hours=1))
        kept = TaskRemoval.objects.create(task_id=2, owner=self.owner, member=None, rev=2, reason="deleted",
                                          at=now - task_gone.KEEP + timedelta(hours=1))
        self.assertEqual(task_gone.prune(now, dry_run=True).deleted, 1)
        self.assertTrue(TaskRemoval.objects.filter(pk=old.pk).exists())
        result = task_gone.prune(now)
        self.assertEqual(result.deleted, 1)
        self.assertIn("1 removal tombstone(s)", result.summary())
        self.assertEqual(list(TaskRemoval.objects.values_list("pk", flat=True)), [kept.pk])
        self.assertIn(task_gone.prune, [job for _, job in JOBS])


class CreatedViaFixTests(ApiCase):
    """Review #14: a member can't label a task with an owner app (dashboard, business) or a server label."""

    def test_member_callers_name_member_apps_only(self) -> None:
        for token_kind in ("member", "device"):
            if token_kind == "member":
                self.as_member()
            else:
                self.as_device(self.token)
            for via in ("dashboard", "business", "whatsapp", "repeat", "legacy"):
                self.assertEqual(self.ok(self.call("post", API, {"title": "x", "who": {"me": True},
                                                                  "created_via": via}), 400),
                                 {"created_via": ["Say which app made the task."]}, (token_kind, via))
            for via in ("member_app", "member_web", "windows", "extension", "android", "voice", "chat"):
                made = self.ok(self.call("post", API, {"title": via, "who": {"me": True}, "created_via": via}), 201)
                self.assertEqual(made["created_via"], via)
        self.as_owner()
        self.assertEqual(self.ok(self.call("post", API, {"title": "x", "who": {"member_ids": [self.member.pk]},
                                                          "created_via": "business"}), 201)["created_via"], "business")


class ChatRevFixTests(ApiCase):
    """Review #11 (F-16): a new thread line changes the Task JSON `chat` block, so `rev` goes up on every path."""

    def rev(self, task: Task) -> int:
        return Task.objects.get(pk=task.pk).rev

    def test_task_chat_lines_bump_rev_for_owner_and_member(self) -> None:
        task = self.assigned()
        self.as_owner()
        before = self.ok(self.call("get", url(task.pk)))
        self.ok(self.call("post", url(task.pk, "chat/"), {"body": "Any news?"}), 201)
        after = self.ok(self.call("get", url(task.pk)))
        self.assertGreater(after["rev"], before["rev"])
        self.assertEqual((before["chat"]["count"], after["chat"]["count"]), (0, 1))
        self.as_member()
        self.ok(self.call("post", url(task.pk, "chat/"), {"body": "On it."}), 201)
        self.assertGreater(self.rev(task), after["rev"])
        # A read mark changes only the reader's unread count: no bump.
        held = self.rev(task)
        self.ok(self.call("post", url(task.pk, "chat/read/")))
        self.assertEqual(self.rev(task), held)

    def test_chat_lines_about_a_task_bump_rev_too(self) -> None:
        from . import services

        task = self.assigned()
        held = self.rev(task)
        services.send_message(self.owner, self.member, title="", body="About the invoice", severity="info",
                              about_task=task)
        self.assertEqual(self.rev(task), held + 1)
        services.reply_from_member(Device.objects.get(member=self.member), "Sent it", about_task_id=task.pk)
        self.assertEqual(self.rev(task), held + 2)
        services.send_message(self.owner, self.member, title="", body="Plain line", severity="info")
        self.assertEqual(self.rev(task), held + 2)


# --- tasks C37 (DECISIONS L74(2)): a PC's own clock on PATCH / POST ------------------------------------------------


class DeviceLastWriteWinsC37Tests(ApiCase):
    """A Device caller's optional `client_updated_at` decides last-write-wins against the personal task's stored one
    (the legacy to-do PUT's rule); owner and member-session callers are unchanged; absent = server time as before."""

    T0 = datetime(2026, 12, 20, 9, 0, tzinfo=dt_tz.utc)

    def stamp(self, minutes: int) -> str:
        return (self.T0 + timedelta(minutes=minutes)).isoformat()

    def made_on_pc(self, minutes: int = 0, client_id: str = "pc-todo-0001") -> dict[str, Any]:
        self.as_device(self.token)
        return self.ok(self.call("post", API, {"title": "Call the bank", "who": {"me": True}, "client_id": client_id,
                                               "client_updated_at": self.stamp(minutes)}), 201)

    def stored(self, task_id: int) -> Task:
        return Task.objects.get(pk=task_id)

    def test_post_stores_the_pcs_clock(self) -> None:
        made = self.made_on_pc(5)
        self.assertEqual(self.stored(made["id"]).client_updated_at, self.T0 + timedelta(minutes=5))

    def test_a_newer_patch_applies_and_stores_its_clock(self) -> None:
        made = self.made_on_pc(0)
        body = self.ok(self.call("patch", url(made["id"]), {"title": "Call the bank at 4",
                                                             "client_updated_at": self.stamp(10)}))
        self.assertEqual(body["title"], "Call the bank at 4")
        task = self.stored(made["id"])
        self.assertEqual(task.client_updated_at, self.T0 + timedelta(minutes=10))
        self.assertGreater(task.rev, made["rev"])

    def test_an_older_or_equal_patch_answers_the_stored_task_and_writes_nothing(self) -> None:
        made = self.made_on_pc(10)
        for minutes in (5, 10):
            body = self.ok(self.call("patch", url(made["id"]), {"title": f"Old edit {minutes}",
                                                                 "client_updated_at": self.stamp(minutes)}))
            self.assertEqual((body["title"], body["rev"]), ("Call the bank", made["rev"]))
            task = self.stored(made["id"])
            self.assertEqual((task.title, task.rev, task.client_updated_at),
                             ("Call the bank", made["rev"], self.T0 + timedelta(minutes=10)))
        self.assertFalse(task.activity.filter(action="edited").exists())

    def test_an_older_patch_with_a_stale_if_rev_is_no_conflict(self) -> None:
        made = self.made_on_pc(0)
        self.ok(self.call("patch", url(made["id"]), {"title": "Newer", "client_updated_at": self.stamp(20)}))
        body = self.ok(self.call("patch", url(made["id"]), {"title": "Older", "if_rev": made["rev"],
                                                             "client_updated_at": self.stamp(10)}))
        self.assertEqual(body["title"], "Newer")
        # A newer edit with a stale rev is still the 409 conflict it always was.
        r = self.call("patch", url(made["id"]), {"title": "Newest", "if_rev": made["rev"],
                                                 "client_updated_at": self.stamp(30)})
        self.assertEqual((r.status_code, r.json()["code"]), (409, "conflict"))

    def test_a_newer_patch_that_changes_nothing_still_moves_the_clock(self) -> None:
        made = self.made_on_pc(0)
        body = self.ok(self.call("patch", url(made["id"]), {"title": "Call the bank",
                                                             "client_updated_at": self.stamp(30)}))
        task = self.stored(made["id"])
        self.assertEqual((task.rev, task.client_updated_at), (body["rev"], self.T0 + timedelta(minutes=30)))
        self.assertEqual(body["rev"], made["rev"])  # same JSON: no new rev, no event
        stale = self.ok(self.call("patch", url(made["id"]), {"title": "Late retry", "client_updated_at": self.stamp(20)}))
        self.assertEqual(stale["title"], "Call the bank")

    def test_a_patch_clock_far_ahead_is_400_clock_skew_and_writes_nothing(self) -> None:
        # Wave 9 finding 10: "counts as now" let every replay of the same queued edit win again (each replay got a
        # later now). A clock more than a day ahead is refused instead, the same way on every replay.
        made = self.made_on_pc(0)
        far = (timezone.now() + timedelta(days=30)).isoformat()
        for _ in range(2):  # the first send and its replay
            r = self.call("patch", url(made["id"]), {"title": "From the future", "client_updated_at": far})
            self.assertEqual(r.status_code, 400, r.content)
            body = r.json()
            self.assertEqual(body["code"], "clock_skew")
            self.assertIn("client_updated_at", body)
            self.assertLess(abs(parse_datetime(body["server_time"]) - timezone.now()), timedelta(minutes=1))
        task = self.stored(made["id"])
        self.assertEqual((task.title, task.rev, task.client_updated_at),
                         ("Call the bank", made["rev"], self.T0))
        # Up to a day ahead is still a clock: it applies, and an honest edit a moment later loses to it (L16).
        near = timezone.now() + timedelta(hours=20)
        self.assertEqual(self.ok(self.call("patch", url(made["id"]), {"title": "Near future",
                                                                      "client_updated_at": near.isoformat()}))["title"],
                         "Near future")
        # Without a clock the same edit applies on server time.
        self.assertEqual(self.ok(self.call("patch", url(made["id"]), {"title": "No clock"}))["title"], "No clock")

    def test_a_post_clock_far_ahead_counts_as_now(self) -> None:
        self.as_device(self.token)
        far = (timezone.now() + timedelta(days=30)).isoformat()
        made = self.ok(self.call("post", API, {"title": "Ahead", "who": {"me": True}, "client_id": "pc-todo-far1",
                                               "client_updated_at": far}), 201)
        self.assertLess(self.stored(made["id"]).client_updated_at, timezone.now() + timedelta(minutes=1))

    def test_without_a_clock_the_server_time_is_used_as_today(self) -> None:
        self.as_device(self.token)
        made = self.ok(self.call("post", API, {"title": "No clock", "who": {"me": True}}), 201)
        before = timezone.now()
        self.ok(self.call("patch", url(made["id"]), {"title": "Still no clock"}))
        self.assertGreaterEqual(self.stored(made["id"]).client_updated_at, before)

    def test_the_legacy_put_and_the_patch_share_one_clock(self) -> None:
        made = self.made_on_pc(0, client_id="pc-todo-0002")
        todo = "/api/devices/todos/pc-todo-0002/"
        self.ok(self.call("put", todo, {"title": "Via the old PUT", "updated_at": self.stamp(10)}))
        # A PATCH older than the PUT loses; a newer one wins, and the old agents see its clock.
        self.assertEqual(self.ok(self.call("patch", url(made["id"]), {"title": "Old PATCH",
                                                                      "client_updated_at": self.stamp(5)}))["title"],
                         "Via the old PUT")
        self.ok(self.call("patch", url(made["id"]), {"title": "New PATCH", "client_updated_at": self.stamp(15)}))
        rows = {r["client_id"]: r for r in self.ok(self.call("get", "/api/devices/todos/"))["todos"]}
        self.assertEqual(rows["pc-todo-0002"]["title"], "New PATCH")
        self.assertEqual(parse_datetime(rows["pc-todo-0002"]["updated_at"]), self.T0 + timedelta(minutes=15))
        # And a PUT older than the PATCH changes nothing.
        self.ok(self.call("put", todo, {"title": "Late old PUT", "updated_at": self.stamp(12)}))
        self.assertEqual(self.stored(made["id"]).title, "New PATCH")

    def test_a_post_retry_with_a_clock_changes_nothing(self) -> None:
        made = self.made_on_pc(10)
        again = self.ok(self.call("post", API, {"title": "Other words", "who": {"me": True},
                                                "client_id": "pc-todo-0001", "client_updated_at": self.stamp(50)}))
        self.assertEqual((again["id"], again["title"]), (made["id"], "Call the bank"))
        self.assertEqual(self.stored(made["id"]).client_updated_at, self.T0 + timedelta(minutes=10))

    def test_a_member_session_clock_is_ignored(self) -> None:
        self.as_member()
        made = self.ok(self.call("post", API, {"title": "From the phone", "who": {"me": True},
                                               "client_updated_at": self.stamp(0)}), 201)
        self.assertGreater(self.stored(made["id"]).client_updated_at, self.T0 + timedelta(days=1))
        body = self.ok(self.call("patch", url(made["id"]), {"title": "Phone edit", "client_updated_at": self.stamp(-60)}))
        self.assertEqual(body["title"], "Phone edit")  # unchanged rules: the phone's edit applies

    def test_an_owner_clock_is_ignored(self) -> None:
        task = self.assigned()
        self.as_owner()
        body = self.ok(self.call("patch", url(task.pk), {"title": "Owner edit", "client_updated_at": self.stamp(-60)}))
        self.assertEqual(body["title"], "Owner edit")

    def test_a_bad_clock_is_a_400_on_the_field(self) -> None:
        made = self.made_on_pc(0)
        r = self.call("patch", url(made["id"]), {"title": "x", "client_updated_at": "yesterday"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("client_updated_at", r.json())

    def test_the_version_route_advertises_it(self) -> None:
        self.client.credentials()
        r = self.client.get("/api/app/version/", {"app": "windows", "platform": "windows"})
        self.assertIs(self.ok(r)["tasks_lww"], True)


class DeviceClockOnEveryWriteC37Tests(ApiCase):
    """
    Wave 9 findings 1/8: the PC's actions (done, tick, undo), its delete and (test_task_files) its files took server
    time while its PATCH took its own clock, so a PC whose clock runs behind lost its next edit (200, nothing
    written). With `client_updated_at` on those writes every PC write is on one clock. It only dates the write: an
    action is never refused by it, and the stored clock never moves back.
    """

    T0 = DeviceLastWriteWinsC37Tests.T0
    stamp = DeviceLastWriteWinsC37Tests.stamp
    made_on_pc = DeviceLastWriteWinsC37Tests.made_on_pc
    stored = DeviceLastWriteWinsC37Tests.stored

    def act(self, task_id: int, minutes: int | None, **body: Any) -> Any:
        if minutes is not None:
            body["client_updated_at"] = self.stamp(minutes)
        return self.ok(self.call("post", url(task_id, "action/"), body))

    def test_done_then_an_edit_on_a_slow_pc_clock_applies(self) -> None:
        # The finding's own case: the PC (clock days behind the server here) marks it done, edits 10 s later.
        made = self.made_on_pc(0)
        self.assertEqual(self.act(made["id"], 1, action="done")["status"], "done")
        self.assertEqual(self.stored(made["id"]).client_updated_at, self.T0 + timedelta(minutes=1))
        later = (self.T0 + timedelta(minutes=1, seconds=10)).isoformat()
        body = self.ok(self.call("patch", url(made["id"]), {"title": "Call the bank today", "client_updated_at": later}))
        self.assertEqual(body["title"], "Call the bank today")

    def test_tick_and_undo_take_the_pc_clock(self) -> None:
        self.as_device(self.token)
        made = self.ok(self.call("post", API, {"title": "Pack", "who": {"me": True}, "client_id": "pc-todo-tick",
                                               "checklist": ["Box", "Tape"], "client_updated_at": self.stamp(0)}), 201)
        step = made["steps"][0]["id"]
        self.act(made["id"], 2, action="tick", step_id=step)
        self.assertEqual(self.stored(made["id"]).client_updated_at, self.T0 + timedelta(minutes=2))
        done = self.act(made["id"], 3, action="done")
        self.act(made["id"], 4, action="undo", undo_of=done["my_undo"]["activity_id"])
        task = self.stored(made["id"])
        self.assertEqual((task.status, task.client_updated_at), ("progress", self.T0 + timedelta(minutes=4)))

    def test_an_older_action_clock_never_moves_the_stored_one_back_and_still_acts(self) -> None:
        made = self.made_on_pc(10)
        self.assertEqual(self.act(made["id"], 5, action="done")["status"], "done")
        self.assertEqual(self.stored(made["id"]).client_updated_at, self.T0 + timedelta(minutes=10))

    def test_an_action_without_a_clock_is_server_time_as_before(self) -> None:
        made = self.made_on_pc(0)
        before = timezone.now()
        self.act(made["id"], None, action="done")
        self.assertGreaterEqual(self.stored(made["id"]).client_updated_at, before)

    def test_a_member_session_action_clock_is_ignored(self) -> None:
        made = self.made_on_pc(0)
        self.as_member()
        before = timezone.now()
        self.act(made["id"], 5, action="done")
        self.assertGreaterEqual(self.stored(made["id"]).client_updated_at, before)

    def test_delete_takes_the_pc_clock_from_the_query(self) -> None:
        from urllib.parse import urlencode

        made = self.made_on_pc(0)
        r = self.call("delete", url(made["id"]) + "?" + urlencode({"client_updated_at": self.stamp(7)}))
        self.assertEqual(r.status_code, 204, r.content)
        task = self.stored(made["id"])
        self.assertIsNotNone(task.deleted_at)
        self.assertEqual(task.client_updated_at, self.T0 + timedelta(minutes=7))

    def test_delete_with_a_bad_clock_is_400_and_deletes_nothing(self) -> None:
        made = self.made_on_pc(0)
        r = self.call("delete", url(made["id"]) + "?client_updated_at=yesterday")
        self.assertEqual(r.status_code, 400)
        self.assertIn("client_updated_at", r.json())
        self.assertIsNone(self.stored(made["id"]).deleted_at)

    def test_delete_without_a_clock_is_server_time_as_before(self) -> None:
        made = self.made_on_pc(0)
        before = timezone.now()
        self.assertEqual(self.call("delete", url(made["id"])).status_code, 204)
        self.assertGreaterEqual(self.stored(made["id"]).client_updated_at, before)


class DeletedTaskPatchC38Tests(ApiCase):
    """C38: a PATCH on a deleted task answers 404, whatever its `client_updated_at` (the tombstone wins); the task
    stays deleted and nothing is written."""

    T0 = DeviceLastWriteWinsC37Tests.T0
    stamp = DeviceLastWriteWinsC37Tests.stamp
    made_on_pc = DeviceLastWriteWinsC37Tests.made_on_pc

    def test_a_newer_pc_patch_on_a_deleted_task_is_404(self) -> None:
        from urllib.parse import urlencode

        made = self.made_on_pc(0)
        self.assertEqual(self.call("delete", url(made["id"]) + "?" + urlencode(
            {"client_updated_at": self.stamp(5)})).status_code, 204)
        response = self.call("patch", url(made["id"]), {"title": "Back from the dead",
                                                         "client_updated_at": self.stamp(60)})
        self.assertEqual(response.status_code, 404, response.content)
        task = Task.objects.get(pk=made["id"])
        self.assertIsNotNone(task.deleted_at)
        self.assertNotEqual(task.title, "Back from the dead")
        self.assertEqual(task.client_updated_at, self.T0 + timedelta(minutes=5))

    def test_a_member_session_patch_on_a_deleted_task_is_404(self) -> None:
        made = self.made_on_pc(0)
        self.assertEqual(self.call("delete", url(made["id"])).status_code, 204)
        self.as_member()
        self.assertEqual(self.call("patch", url(made["id"]), {"title": "x"}).status_code, 404)
        self.assertIsNotNone(Task.objects.get(pk=made["id"]).deleted_at)
