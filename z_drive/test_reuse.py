"""
Z6 (CHAT-05, FILE-05; spec v18 §3.8, tasks C36, member-api v1.8 block F9 / C5 / A2 / T2 / T4):

- `GET {P}search/` on the owner, PC and member prefixes: only ready Drive files of the connected account that the
  caller may open, one row per Drive file (copies collapse, `place` = the newest place the caller sees), never a direct
  chat's or a private task's place for the owner;
- `file_ref` on every line POST (owner group, owner admin chat, PC group / direct / admin chat): a COPY row
  (`reuse_of` = the root, holder "", ready, no end date, `target` = this place); its refusals;
- `attachment_refs` on `POST /api/tasks/` and `file_ref` on `POST /api/tasks/<id>/attachments/` (20-file cap, no
  video on tasks, all or nothing);
- "stop the original stops the copies" (each line gets G3); a copy's poster stops only that copy.
Google is always the fake (`DriveCase`); a search or a copy never calls Google.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from django.utils import timezone

from z_chat import files
from z_chat import services as chat
from z_chat.models import ChatFile
from z_devices.models import Member, Task

from .models import DriveConnection
from .test_uploads import DEVICE, MEMBER, OWNER, _Case

SEARCH = "search/"


class _ReuseCase(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.ops = chat.create_group(self.owner, "Ops", "", [self.c.member.pk])

    def ready_on_group(self, group: Any = None, **extra: Any) -> dict[str, Any]:
        """A ready Drive file the owner posted in a group (Design by default): returns its FileJSON."""
        group = group or self.group
        body = self.owner_file({"kind": "group", "id": group.pk}, **extra)
        self.assertEqual(self.finish_upload(self.o, OWNER, body).status_code, 200)
        r = self.o.post(f"/api/chat/groups/{group.pk}/messages/", {"body": "", "file_id": body["id"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return body

    def owner_ref(self, ref: str, group: Any = None, body: str = "Signed copy") -> Any:
        group = group or self.ops
        return self.o.post(f"/api/chat/groups/{group.pk}/messages/", {"body": body, "file_ref": ref}, format="json")

    def pc_ref(self, ref: str, conv_id: int, body: str = "") -> Any:
        return self.d.post(f"/api/devices/chat/{conv_id}/messages/", {"body": body, "file_ref": ref}, format="json")

    def search(self, client: Any, prefix: str, **params: Any) -> Any:
        return client.get(f"{prefix}{SEARCH}", params)

    def ids(self, r: Any) -> list[str]:
        self.assertEqual(r.status_code, 200, r.content)
        return [row["file"]["id"] for row in r.json()["results"]]

    def priya_api(self) -> Any:
        from z_apps._testing import make_session

        _, token = make_session(Member.objects.get(pk=self.priya.pk))
        return self.api(token, "Member")


# --- search ----------------------------------------------------------------------------------------------------------


class SearchTests(_ReuseCase):
    def test_owner_search_lists_ready_drive_files_it_may_open(self) -> None:
        ready = self.ready_on_group(name="Invoice-1142.pdf")
        self.ready_on_group(name="logo.png", mime="image/png")
        uploading = self.owner_file()  # not ready yet
        self.o.post(f"/api/chat/groups/{self.group.pk}/messages/", {"body": "", "file_id": uploading["id"]},
                    format="json")
        pc = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\pc.pdf", store_choice="pc").json()
        ChatFile.objects.filter(pk=pc["id"]).update(store="pc")
        unattached = self.ready_owner_file()
        r = self.search(self.o, OWNER)
        got = self.ids(r)
        self.assertIn(ready["id"], got)
        self.assertNotIn(uploading["id"], got)
        self.assertNotIn(pc["id"], got)
        self.assertNotIn(unattached["id"], got)  # unattached rows are no place
        row = next(x for x in r.json()["results"] if x["file"]["id"] == ready["id"])
        self.assertEqual(set(row), {"file", "place", "shared_at"})
        self.assertEqual(row["place"], {"kind": "group", "id": self.group.pk, "name": "Design"})
        self.assertEqual((row["file"]["store"], row["file"]["opens"]), ("drive", "anywhere"))
        self.assertNotIn("drive_url", row["file"])  # only the Storage routes carry a Drive link
        self.assertNotIn(self.row(ready["id"]).drive_file_id, r.content.decode())
        # q (case-insensitive contains), kind, limit.
        self.assertEqual(self.ids(self.search(self.o, OWNER, q="invoice")), [ready["id"]])
        self.assertEqual(len(self.ids(self.search(self.o, OWNER, kind="image"))), 1)
        self.assertEqual(len(self.ids(self.search(self.o, OWNER, limit=1))), 1)
        self.assertEqual(self.search(self.o, OWNER, limit=51).json(), {"limit": ["From 1 to 50."]})
        self.assertEqual(self.search(self.o, OWNER, limit="x").status_code, 400)
        self.assertEqual(self.search(self.o, OWNER, kind="exe").status_code, 400)
        # Newest first with an empty q.
        self.assertEqual(self.ids(self.search(self.o, OWNER))[0], self.ids(self.search(self.o, OWNER, kind="image"))[0])

    def test_stopped_missing_and_other_account_files_are_left_out(self) -> None:
        a, b, c = self.ready_on_group(), self.ready_on_group(), self.ready_on_group()
        files.stop(self.row(a["id"]))
        ChatFile.objects.filter(pk=b["id"]).update(drive_state="missing")
        ChatFile.objects.filter(pk=c["id"]).update(drive_sub="g-sub-other")
        self.assertEqual(self.ids(self.search(self.o, OWNER)), [])

    def test_disconnected_drive_gives_no_results(self) -> None:
        self.ready_on_group()
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        self.assertEqual(self.search(self.o, OWNER).json(), {"results": []})

    def test_a_search_never_calls_google(self) -> None:
        self.ready_on_group()
        before = len(self.g.calls)
        self.search(self.o, OWNER)
        self.search(self.m, MEMBER)
        self.search(self.d, DEVICE)
        self.assertEqual(len(self.g.calls), before)

    def test_members_see_only_what_they_may_open(self) -> None:
        design = self.ready_on_group()           # Karan and Priya are in Design
        ops = self.ready_on_group(self.ops)      # only Karan is in Ops
        self.assertEqual(set(self.ids(self.search(self.m, MEMBER))), {design["id"], ops["id"]})
        self.assertEqual(set(self.ids(self.search(self.d, DEVICE))), {design["id"], ops["id"]})
        self.assertEqual(self.ids(self.search(self.priya_api(), MEMBER)), [design["id"]])
        # The member route's FileJSON (F7 rule: no holder, no local_ref).
        row = self.search(self.m, MEMBER).json()["results"][0]
        self.assertFalse({"holder", "local_ref"} & set(row["file"]))
        # A PC without a member gets nothing (404), never the owner's view.
        self.assertEqual(self.search(self.api(self.c.bare_device_token, "Device"), DEVICE).status_code, 404)
        # Another company's member sees nothing of this one.
        other = self.api(self.other.member_token, "Member")
        self.assertEqual(self.ids(self.search(other, MEMBER)), [])

    def test_copies_collapse_and_the_owner_never_sees_a_direct_place(self) -> None:
        original = self.ready_on_group()
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        r = self.pc_ref(original["id"], conv.pk)
        self.assertEqual(r.status_code, 201, r.content)
        copy_id = r.json()["file"]["id"]
        # The owner: one row, the group place (the direct copy is never listed to the owner).
        r = self.search(self.o, OWNER)
        self.assertEqual(self.ids(r), [original["id"]])
        self.assertEqual(r.json()["results"][0]["place"]["kind"], "group")
        self.assertNotIn("direct", r.content.decode())
        # Karan: one row, the newest place he sees (the direct chat with Priya).
        r = self.search(self.m, MEMBER)
        self.assertEqual(self.ids(r), [copy_id])
        self.assertEqual(r.json()["results"][0]["place"], {"kind": "direct", "id": conv.pk, "name": "Priya Nair"})
        # A copy in another group: the owner now sees that newer place, still one row.
        self.assertEqual(self.owner_ref(original["id"]).status_code, 201)
        r = self.search(self.o, OWNER)
        self.assertEqual(len(r.json()["results"]), 1)
        self.assertEqual(r.json()["results"][0]["place"], {"kind": "group", "id": self.ops.pk, "name": "Ops"})

    def test_task_and_admin_places(self) -> None:
        task = Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Send the invoice")
        on_task = self.ready_owner_file({"kind": "task", "id": task.pk})
        self.assertEqual(self.o.post(f"/api/tasks/{task.pk}/attachments/", {"file_id": on_task["id"]},
                                     format="json").status_code, 200)
        admin = self.ready_owner_file({"kind": "admin", "id": self.c.member.pk})
        self.assertEqual(self.o.post(f"/api/devices/members/{self.c.member.pk}/message/",
                                     {"body": "", "file_id": admin["id"]}, format="json").status_code, 201)
        places = {row["file"]["id"]: row["place"] for row in self.search(self.o, OWNER).json()["results"]}
        self.assertEqual(places[on_task["id"]], {"kind": "task", "id": task.pk, "title": "Send the invoice"})
        self.assertEqual(places[admin["id"]]["kind"], "admin")
        self.assertEqual(places[admin["id"]]["member_id"], self.c.member.pk)
        mine = {row["file"]["id"]: row["place"] for row in self.search(self.m, MEMBER).json()["results"]}
        self.assertEqual(mine[admin["id"]]["kind"], "admin")
        self.assertEqual(mine[on_task["id"]]["kind"], "task")

    def test_a_private_task_file_is_never_in_the_owners_results(self) -> None:
        original = self.ready_on_group(self.ops)
        task = Task.objects.create(owner=self.owner, member=self.c.member, kind="personal", visibility="private",
                                   title="Mine")
        r = self.d.post(f"/api/tasks/{task.pk}/attachments/", {"file_ref": original["id"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        copy = ChatFile.objects.get(task=task)
        self.assertEqual(copy.reuse_of_id, uuid.UUID(original["id"]))
        r = self.search(self.o, OWNER)
        self.assertEqual(self.ids(r), [original["id"]])
        self.assertEqual(r.json()["results"][0]["place"]["kind"], "group")
        self.assertEqual(self.ids(self.search(self.m, MEMBER)), [str(copy.pk)])

    def test_the_old_app_gets_426_on_owner_and_member_search_but_a_pc_never(self) -> None:
        from z_apps import versions
        from z_apps.models import AppVersionRule

        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="9.0")
        AppVersionRule.objects.create(app="zinwe_business", platform="android", min_version="9.0")
        versions.clear_cache()
        self.addCleanup(versions.clear_cache)
        self.assertEqual(self.m.get(f"{MEMBER}{SEARCH}", HTTP_X_ZINWE_APP="zinwe/1.8.0 (android; 1)").status_code, 426)
        self.assertEqual(self.o.get(f"{OWNER}{SEARCH}",
                                    HTTP_X_ZINWE_APP="zinwe_business/1.8.0 (android; 1)").status_code, 426)
        self.assertEqual(self.d.get(f"{DEVICE}{SEARCH}", HTTP_X_ZINWE_APP="zinwe/1.8.0 (android; 1)").status_code, 200)


# --- file_ref on lines -------------------------------------------------------------------------------------------------


class FileRefLineTests(_ReuseCase):
    def test_an_owner_group_line_gets_a_copy_row(self) -> None:
        original = self.ready_on_group()
        root = self.row(original["id"])
        calls = len(self.g.calls)
        r = self.owner_ref(original["id"])
        self.assertEqual(r.status_code, 201, r.content)
        line = r.json()
        self.assertNotEqual(line["file"]["id"], original["id"])
        self.assertEqual(line["file"]["caption"], "Signed copy")
        self.assertEqual((line["file"]["store"], line["file"]["drive"], line["file"]["opens"]),
                         ("drive", {"state": "ready"}, "anywhere"))
        self.assertIsNone(line["file"]["expires_at"])
        copy = self.row(line["file"]["id"])
        self.assertEqual((copy.reuse_of_id, copy.holder, copy.local_ref, copy.store, copy.drive_state),
                         (root.pk, "", "", "drive", "ready"))
        self.assertEqual((copy.drive_file_id, copy.drive_sub, copy.size, copy.name, copy.kind, copy.sha256),
                         (root.drive_file_id, root.drive_sub, root.size, root.name, root.kind, root.sha256))
        self.assertEqual((copy.target_kind, copy.target_id, copy.by_member_id), ("group", self.ops.pk, None))
        self.assertIsNone(copy.expires_at)
        self.assertIsNotNone(copy.attached_at)
        self.assertEqual(len(self.g.calls), calls)  # nothing read from or written to Google
        # A receiver opens it from Drive.
        t = self.d.post(f"{DEVICE}{copy.pk}/ticket/")
        self.assertEqual(t.status_code, 200, t.content)
        self.assertIn(f"/relay/drive/{copy.pk}?t=", t.json()["url"])

    def test_a_copy_of_a_copy_points_to_the_root(self) -> None:
        original = self.ready_on_group()
        first = self.owner_ref(original["id"]).json()["file"]["id"]
        second = self.owner_ref(first, self.group).json()["file"]["id"]
        self.assertEqual(self.row(second).reuse_of_id, uuid.UUID(original["id"]))

    def test_a_pc_member_reposts_to_a_group_a_direct_chat_and_the_owner(self) -> None:
        original = self.ready_on_group()
        r = self.pc_ref(original["id"], self.ops.pk, "for ops")
        self.assertEqual(r.status_code, 201, r.content)
        copy = self.row(r.json()["file"]["id"])
        self.assertEqual((copy.by_member_id, copy.target_kind, copy.reuse_of_id),
                         (self.c.member.pk, "group", uuid.UUID(original["id"])))
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        r = self.pc_ref(original["id"], conv.pk)
        self.assertEqual(r.status_code, 201, r.content)  # a Drive file may go into a direct chat (§3.8)
        self.assertEqual(self.row(r.json()["file"]["id"]).target_kind, "direct")
        r = self.d.post("/api/devices/messages/", {"body": "here", "file_ref": original["id"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        admin_copy = ChatFile.objects.get(member_message_id=r.json()["id"])
        self.assertEqual((admin_copy.target_kind, admin_copy.target_id, admin_copy.reuse_of_id),
                         ("admin", None, uuid.UUID(original["id"])))

    def test_the_owner_reposts_to_an_admin_chat(self) -> None:
        original = self.ready_on_group()
        r = self.o.post(f"/api/devices/members/{self.priya.pk}/message/", {"body": "", "file_ref": original["id"]},
                        format="json")
        self.assertEqual(r.status_code, 201, r.content)
        copy = ChatFile.objects.get(member_message_id=r.json()["id"])
        self.assertEqual((copy.target_kind, copy.target_id, copy.by_member_id), ("admin", self.priya.pk, None))

    def test_refusals(self) -> None:
        original = self.ready_on_group(self.ops)  # Priya is not in Ops
        before = ChatFile.objects.count()
        # A file the caller can't open: 400 on file_ref, nothing leaks.
        priya_pc = self.api(self._priya_device(), "Device")
        r = priya_pc.post(f"/api/devices/chat/{self.group.pk}/messages/", {"body": "", "file_ref": original["id"]},
                          format="json")
        self.assertEqual((r.status_code, list(r.json())), (400, ["file_ref"]))
        unknown = self.owner_ref(str(uuid.uuid4()))
        self.assertEqual((unknown.status_code, list(unknown.json())), (400, ["file_ref"]))
        self.assertEqual(r.json(), unknown.json())
        self.assertEqual(self.owner_ref("not-a-uuid").status_code, 400)
        # Both file_id and file_ref.
        r = self.o.post(f"/api/chat/groups/{self.ops.pk}/messages/",
                        {"body": "", "file_id": original["id"], "file_ref": original["id"]}, format="json")
        self.assertEqual((r.status_code, r.json()), (400, {"file_ref": ["Send file_id or file_ref, not both."]}))
        # A file kept on a PC.
        pc = self.reg(self.d, DEVICE, {"kind": "group", "id": self.ops.pk}, local_ref="C:\\x.pdf",
                      store_choice="pc").json()
        ChatFile.objects.filter(pk=pc["id"]).update(store="pc")
        self.d.post(f"/api/devices/chat/{self.ops.pk}/messages/", {"body": "", "file_id": pc["id"]}, format="json")
        r = self.owner_ref(pc["id"], self.group)
        self.assertEqual((r.status_code, r.json()["code"]), (400, "file_ref_not_drive"))
        # A stopped file.
        stopped = self.ready_on_group(self.ops)
        files.stop(self.row(stopped["id"]))
        r = self.owner_ref(stopped["id"], self.group)
        self.assertEqual((r.status_code, list(r.json())), (400, ["file_ref"]))
        made = ChatFile.objects.count() - before
        self.assertEqual(made, 2)  # only the PC registration and the stopped file: no copy row was left behind
        # Drive not reachable now.
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.BROKEN)
        r = self.owner_ref(original["id"], self.group)
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_disconnected"))
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.CONNECTED,
                                                                google_sub="g-sub-other")
        r = self.owner_ref(original["id"], self.group)
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_disconnected"))

    def test_another_companys_file_is_not_found(self) -> None:
        original = self.ready_on_group()
        r = self.api(self.other.owner_token).post(
            "/api/chat/groups/0/messages/", {"body": "", "file_ref": original["id"]}, format="json")
        self.assertEqual(r.status_code, 404)
        other_pc = self.api(self.other.device_token, "Device")
        r = other_pc.post("/api/devices/messages/", {"body": "", "file_ref": original["id"]}, format="json")
        self.assertEqual((r.status_code, list(r.json())), (400, ["file_ref"]))

    def _priya_device(self) -> str:
        from z_apps._testing import make_device

        _, token = make_device(self.owner, Member.objects.get(pk=self.priya.pk), "PRIYA-PC")
        return token


# --- tasks: attachment_refs and file_ref ---------------------------------------------------------------------------


class TaskRefTests(_ReuseCase):
    def task(self, **extra: Any) -> Task:
        return Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Fix", **extra)

    def test_create_with_attachment_refs(self) -> None:
        original = self.ready_on_group()
        r = self.o.post("/api/tasks/", {"title": "Send it", "who": {"member_ids": [self.c.member.pk]},
                                        "attachment_refs": [original["id"]]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        task_id = r.json()["id"]
        copy = ChatFile.objects.get(task_id=task_id)
        self.assertEqual((copy.reuse_of_id, copy.target_kind, copy.target_personal, copy.store, copy.drive_state),
                         (uuid.UUID(original["id"]), "new_task", False, "drive", "ready"))
        self.assertIsNone(copy.expires_at)  # tasks C36: no 30-day limit for a Drive file
        self.assertEqual([a["id"] for a in r.json()["attachments"]], [str(copy.pk)])
        # A member on a PC makes a personal task with a Drive file.
        r = self.d.post("/api/tasks/", {"title": "Mine", "who": {"me": True}, "attachment_refs": [original["id"]]},
                        format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(ChatFile.objects.get(task_id=r.json()["id"]).target_personal, True)

    def test_a_bad_ref_on_create_makes_no_task(self) -> None:
        original = self.ready_on_group()
        tasks = Task.objects.count()
        r = self.o.post("/api/tasks/", {"title": "Send it", "who": {"member_ids": [self.c.member.pk]},
                                        "attachment_refs": [original["id"], str(uuid.uuid4())]}, format="json")
        self.assertEqual((r.status_code, list(r.json())), (400, ["attachment_refs"]))
        self.assertEqual(Task.objects.count(), tasks)
        self.assertFalse(ChatFile.objects.filter(reuse_of_id=original["id"]).exists())

    def test_attach_a_file_ref(self) -> None:
        original = self.ready_on_group()
        task = self.task()
        r = self.d.post(f"/api/tasks/{task.pk}/attachments/", {"file_ref": original["id"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        copy = ChatFile.objects.get(task=task)
        self.assertEqual((copy.target_kind, copy.target_id, copy.by_member_id, copy.reuse_of_id),
                         ("task", task.pk, self.c.member.pk, uuid.UUID(original["id"])))
        # A phone (member session) may too while Drive is connected.
        r = self.m.post(f"/api/tasks/{task.pk}/attachments/", {"file_ref": original["id"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        # Exactly one of file_id / file_ref.
        self.assertEqual(self.o.post(f"/api/tasks/{task.pk}/attachments/", {}, format="json").status_code, 400)
        r = self.o.post(f"/api/tasks/{task.pk}/attachments/", {"file_id": original["id"], "file_ref": original["id"]},
                        format="json")
        self.assertEqual(r.status_code, 400)
        # Refusals answer on file_ref.
        r = self.o.post(f"/api/tasks/{task.pk}/attachments/", {"file_ref": str(uuid.uuid4())}, format="json")
        self.assertEqual((r.status_code, list(r.json())), (400, ["file_ref"]))

    def test_no_video_on_tasks_and_the_20_file_cap(self) -> None:
        video = self.ready_on_group(name="clip.mp4", mime="video/mp4")
        task = self.task()
        r = self.o.post(f"/api/tasks/{task.pk}/attachments/", {"file_ref": video["id"]}, format="json")
        self.assertEqual((r.status_code, list(r.json())), (400, ["file_ref"]))
        self.assertFalse(ChatFile.objects.filter(task=task).exists())
        original = self.ready_on_group()
        now = timezone.now()
        root = self.row(original["id"])
        ChatFile.objects.bulk_create([
            ChatFile(id=uuid.uuid4(), owner=self.owner, name=f"f{i}.pdf", mime="application/pdf", size=10,
                     kind="document", holder="", created_at=now, attached_at=now, expires_at=None, task=task,
                     store="drive", drive_state="ready", drive_file_id=root.drive_file_id, drive_sub=root.drive_sub)
            for i in range(20)])
        r = self.o.post(f"/api/tasks/{task.pk}/attachments/", {"file_ref": original["id"]}, format="json")
        self.assertEqual((r.status_code, r.json()), (400, {"file_ref": ["A task holds at most 20 files."]}))
        self.assertEqual(ChatFile.objects.filter(task=task).count(), 20)

    def test_a_member_without_drive_gets_files_need_pc(self) -> None:
        original = self.ready_on_group()
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        task = self.task()
        r = self.m.post(f"/api/tasks/{task.pk}/attachments/", {"file_ref": original["id"]}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "files_need_pc"))
        r = self.m.post("/api/tasks/", {"title": "Mine", "who": {"me": True}, "attachment_refs": [original["id"]]},
                        format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "files_need_pc"))
        # A PC is not refused up front, but the copy needs Drive reachable.
        r = self.d.post(f"/api/tasks/{task.pk}/attachments/", {"file_ref": original["id"]}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_disconnected"))


# --- stopping copies -------------------------------------------------------------------------------------------------


class StopCopiesTests(_ReuseCase):
    def test_the_original_senders_stop_stops_every_copy_with_g3(self) -> None:
        original = self.ready_on_group()
        group_copy = self.owner_ref(original["id"]).json()["file"]["id"]
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        direct_copy = self.pc_ref(original["id"], conv.pk).json()["file"]["id"]
        task = Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Fix")
        self.o.post(f"/api/tasks/{task.pk}/attachments/", {"file_ref": original["id"]}, format="json")
        task_copy = str(ChatFile.objects.get(task=task).pk)
        self.clear_events()
        r = self.o.post(f"{OWNER}{original['id']}/stop/")
        self.assertEqual((r.status_code, r.json()["state"], r.json()["stopped_by"]), (200, "stopped", "sender"))
        for pk in (group_copy, direct_copy, task_copy):
            f = self.row(pk)
            self.assertIsNotNone(f.stopped_at, pk)
            self.assertEqual((f.stopped_by, f.state_at), ("sender", f.stopped_at))
        edited = self.events("chat.message.edited")
        lines = {(e.data["line"]["file"]["id"], e.recipient) for e in edited}
        self.assertIn((original["id"], f"o{self.owner.pk}"), lines)
        self.assertIn((group_copy, f"m{self.c.member.pk}"), lines)
        self.assertIn((direct_copy, f"m{self.priya.pk}"), lines)
        self.assertNotIn((direct_copy, f"o{self.owner.pk}"), lines)  # guard (a): never the owner for a direct chat
        self.assertTrue(all(e.data["reason"] == "file_state" for e in edited))
        self.assertIn("file_removed", {e.data["reason"] for e in self.events("task.upsert")})
        # The copies no longer open.
        self.assertEqual(self.d.post(f"{DEVICE}{group_copy}/ticket/").status_code, 410)

    def test_a_copys_poster_stops_only_that_copy(self) -> None:
        original = self.ready_on_group()
        mine = self.pc_ref(original["id"], self.ops.pk).json()["file"]["id"]
        other = self.owner_ref(original["id"], self.group).json()["file"]["id"]
        r = self.d.post(f"{DEVICE}{mine}/stop/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIsNotNone(self.row(mine).stopped_at)
        self.assertIsNone(self.row(original["id"]).stopped_at)
        self.assertIsNone(self.row(other).stopped_at)
        # The owner stopping their own copy stops only it too (it is not the original).
        self.o.post(f"{OWNER}{other}/stop/")
        self.assertIsNone(self.row(original["id"]).stopped_at)

    def test_a_task_file_detached_by_the_owner_does_not_stop_copies(self) -> None:
        task = Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Fix")
        body = self.reg(self.d, DEVICE, {"kind": "task", "id": task.pk}, local_ref="C:\\x.pdf").json()
        self.finish_upload(self.d, DEVICE, body)
        self.assertEqual(self.d.post(f"/api/tasks/{task.pk}/attachments/", {"file_id": body["id"]},
                                     format="json").status_code, 200)
        copy = self.owner_ref(body["id"]).json()["file"]["id"]
        r = self.o.delete(f"/api/tasks/{task.pk}/attachments/{body['id']}/")
        self.assertIn(r.status_code, (200, 204), r.content)
        self.assertEqual(self.row(body["id"]).stopped_by, "owner")
        self.assertIsNone(self.row(copy).stopped_at)

    def test_prune_never_ages_a_copy(self) -> None:
        original = self.ready_on_group()
        copy = self.owner_ref(original["id"]).json()["file"]["id"]
        ChatFile.objects.filter(pk=copy).update(created_at=timezone.now() - timedelta(days=90))
        files.prune_chat_files()
        f = self.row(copy)
        self.assertIsNone(f.deleted_at)
        self.assertEqual(files.state(f), files.STATE_OK)
