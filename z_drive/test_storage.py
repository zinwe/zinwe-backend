"""
Z7a / Z7b / Z9 (FILE-03; spec v18 §3.9, §3.10 `file.drive_job`, DECISIONS L6) and the Y4 Drive part (version gate):

- `GET /api/storage/files/`: owner-visible ORIGINALS only (never a direct chat, a private task, an admin line about
  one, an unattached row), every filter, keyset paging stable under inserts, `also_in` without private places,
  `move`, `drive_url` (Storage answers only);
- `GET /api/storage/summary/`: numbers over originals that still open, `google_quota` cached 10 minutes;
- move to Drive (one, bulk, refusal codes), `file.drive_job` to the holder's subject, the PC heartbeat key, the owner
  browser route, and the move job finishing through `{P}<id>/drive/session|done`;
- owner stop of every copy (`stopped_by = owner`), trash in Drive;
- `POST /api/storage/import-drive/`: the server's own `files.get` check, `not_picked`, never a direct / private target;
- the owner `Token` only, and 426 for an old app on every `/api/storage/*` and `/api/drive/*` route but the callback.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from django.core.cache import cache
from django.utils import timezone

from z_chat import files
from z_chat import services as chat
from z_chat.models import ChatFile
from z_devices.models import Device, Message, Task

from .google import GoogleError
from .models import DriveConnection
from .test_uploads import DEVICE, OWNER, _Case

LIST = "/api/storage/files/"
SUMMARY = "/api/storage/summary/"
BULK = "/api/storage/move-to-drive/"
IMPORT = "/api/storage/import-drive/"
BROWSER = "br-7f3a9c21e5"


class _StorageCase(_Case):
    def setUp(self) -> None:
        super().setUp()
        self.ops = chat.create_group(self.owner, "Ops", "", [self.c.member.pk])
        self.pc = Device.objects.get(member=self.c.member)

    def ready_on_group(self, group: Any = None, **extra: Any) -> dict[str, Any]:
        group = group or self.group
        body = self.owner_file({"kind": "group", "id": group.pk}, **extra)
        self.assertEqual(self.finish_upload(self.o, OWNER, body).status_code, 200)
        r = self.o.post(f"/api/chat/groups/{group.pk}/messages/", {"body": "", "file_id": body["id"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return body

    def pc_on_group(self, group: Any = None, name: str = "plan.pdf") -> str:
        """A file a PC keeps (store pc) on a group line: the move-to-Drive candidate."""
        group = group or self.group
        from .rules import save

        save(self.owner, self.owner, {"mode": "pc", "rules": []})
        body = self.reg(self.d, DEVICE, {"kind": "group", "id": group.pk}, local_ref="C:\\plan.pdf", name=name).json()
        save(self.owner, self.owner, {"mode": "drive", "rules": []})
        self.assertEqual(body["store"], "pc")
        r = self.d.post(f"/api/devices/chat/{group.pk}/messages/", {"body": "", "file_id": body["id"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        return body["id"]

    def list(self, **params: Any) -> Any:
        r = self.o.get(LIST, params)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def listed(self, **params: Any) -> list[str]:
        return [row["file"]["id"] for row in self.list(**params)["results"]]


# --- list (Z7a) --------------------------------------------------------------------------------------------------------


class ListTests(_StorageCase):
    def test_rows_are_owner_visible_originals(self) -> None:
        design = self.ready_on_group()
        copy = self.o.post(f"/api/chat/groups/{self.ops.pk}/messages/", {"body": "", "file_ref": design["id"]},
                           format="json").json()["file"]["id"]
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        direct = self.reg(self.d, DEVICE, {"kind": "direct", "id": conv.pk}, local_ref="C:\\d.pdf").json()
        self.d.post(f"/api/devices/chat/{conv.pk}/messages/", {"body": "", "file_id": direct["id"]}, format="json")
        private = Task.objects.create(owner=self.owner, member=self.c.member, kind="personal", visibility="private",
                                      title="Mine")
        on_private = self.reg(self.d, DEVICE, {"kind": "task", "id": private.pk}, local_ref="C:\\p.pdf").json()
        self.d.post(f"/api/tasks/{private.pk}/attachments/", {"file_id": on_private["id"]}, format="json")
        about_private = self.reg(self.d, DEVICE, {"kind": "admin", "id": None}, local_ref="C:\\a.pdf").json()
        r = self.d.post("/api/devices/messages/", {"body": "", "file_id": about_private["id"]}, format="json")
        Message.objects.filter(pk=r.json()["id"]).update(about_task=private)
        unattached = self.owner_file()
        got = self.listed()
        self.assertEqual(got, [design["id"]])
        for hidden in (copy, direct["id"], on_private["id"], about_private["id"], unattached["id"]):
            self.assertNotIn(hidden, got)
        row = self.list()["results"][0]
        self.assertEqual(set(row), {"file", "sender", "place", "also_in", "also_in_more", "move"})
        self.assertEqual(row["sender"], {"kind": "owner", "member_id": None, "name": self.owner.full_name})
        self.assertEqual(row["place"], {"kind": "group", "id": self.group.pk, "name": "Design"})
        self.assertEqual(row["also_in"], [{"kind": "group", "id": self.ops.pk, "name": "Ops"}])
        self.assertEqual(row["also_in_more"], 0)
        self.assertIsNone(row["move"])
        drive_id = self.row(design["id"]).drive_file_id
        self.assertEqual(row["file"]["drive_url"], f"https://drive.google.com/file/d/{drive_id}/view")
        self.assertEqual((row["file"]["store"], row["file"]["opens"]), ("drive", "anywhere"))

    def test_also_in_never_names_a_direct_or_private_place(self) -> None:
        design = self.ready_on_group()
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        self.d.post(f"/api/devices/chat/{conv.pk}/messages/", {"body": "", "file_ref": design["id"]}, format="json")
        private = Task.objects.create(owner=self.owner, member=self.c.member, kind="personal", visibility="private",
                                      title="Secret plan")
        self.d.post(f"/api/tasks/{private.pk}/attachments/", {"file_ref": design["id"]}, format="json")
        self.assertEqual(ChatFile.objects.filter(reuse_of_id=design["id"]).count(), 2)
        r = self.o.get(LIST)
        self.assertEqual(r.json()["results"][0]["also_in"], [])
        self.assertNotIn("Secret plan", r.content.decode())
        self.assertNotIn("Priya", r.content.decode())

    def test_also_in_caps_at_three(self) -> None:
        design = self.ready_on_group()
        tasks = [Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title=f"T{i}")
                 for i in range(5)]
        for task in tasks:
            self.o.post(f"/api/tasks/{task.pk}/attachments/", {"file_ref": design["id"]}, format="json")
        row = self.list()["results"][0]
        self.assertEqual((len(row["also_in"]), row["also_in_more"]), (3, 2))
        self.assertEqual(row["also_in"][0], {"kind": "task", "id": tasks[-1].pk, "title": "T4"})  # newest first

    def test_filters(self) -> None:
        invoice = self.ready_on_group(name="Quote-Lumen.pdf")
        logo = self.ready_on_group(self.ops, name="logo.png", mime="image/png")
        plan = self.pc_on_group()
        task = Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Fix")
        on_task = self.ready_owner_file({"kind": "task", "id": task.pk})
        self.o.post(f"/api/tasks/{task.pk}/attachments/", {"file_id": on_task["id"]}, format="json")
        admin = self.reg(self.d, DEVICE, {"kind": "admin", "id": None}, local_ref="C:\\a.pdf").json()
        self.d.post("/api/devices/messages/", {"body": "", "file_id": admin["id"]}, format="json")
        self.assertEqual(self.listed(q="QUOTE"), [invoice["id"]])
        self.assertEqual(set(self.listed(person="owner")), {invoice["id"], logo["id"], on_task["id"]})
        self.assertEqual(set(self.listed(person=f"m{self.c.member.pk}")), {plan, admin["id"]})
        self.assertEqual(set(self.listed(chat=f"g{self.group.pk}")), {invoice["id"], plan})
        self.assertEqual(self.listed(chat=f"a{self.c.member.pk}"), [admin["id"]])
        self.assertEqual(self.listed(task=str(task.pk)), [on_task["id"]])
        self.assertEqual(self.listed(kind="image"), [logo["id"]])
        self.assertEqual(set(self.listed(store="pc")), {plan, admin["id"]})
        self.assertEqual(set(self.listed(store="drive")), {invoice["id"], logo["id"], on_task["id"]})
        files.stop(self.row(logo["id"]))
        self.assertEqual(self.listed(state="stopped"), [logo["id"]])
        self.assertNotIn(logo["id"], self.listed(state="ok"))
        ChatFile.objects.filter(pk=plan).update(gone_at=timezone.now())
        self.assertEqual(self.listed(state="gone"), [plan])
        ChatFile.objects.filter(pk=admin["id"]).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.listed(state="old"), [admin["id"]])
        self.assertEqual(set(self.listed(state="ok")), {invoice["id"], on_task["id"]})
        today = timezone.localdate().isoformat()
        self.assertEqual(len(self.listed(**{"from": today, "to": today})), 5)
        yesterday = (timezone.localdate() - timedelta(days=1)).isoformat()
        self.assertEqual(self.listed(to=yesterday), [])
        for bad in ({"person": "x"}, {"chat": "z1"}, {"task": "abc"}, {"kind": "exe"}, {"store": "cloud"},
                    {"state": "lost"}, {"from": "12/09/2026"}, {"limit": "101"}, {"limit": "0"}, {"cursor": "%%%"}):
            r = self.o.get(LIST, bad)
            self.assertEqual(r.status_code, 400, (bad, r.content))
            self.assertEqual(list(r.json()), [next(iter(bad))], bad)

    def test_keyset_paging_is_stable_under_inserts(self) -> None:
        made = [self.ready_on_group(name=f"f{i}.pdf")["id"] for i in range(5)]
        now = timezone.now()
        for i, pk in enumerate(made):  # distinct, known times; two share one to test the id tie-break
            ChatFile.objects.filter(pk=pk).update(attached_at=now - timedelta(minutes=10 - min(i, 3)))
        first = self.list(limit=2)
        self.assertEqual(len(first["results"]), 2)
        self.assertIsNotNone(first["next_cursor"])
        self.ready_on_group(name="new.pdf")  # a newer row arrives between pages
        second = self.list(limit=2, cursor=first["next_cursor"])
        third = self.list(limit=2, cursor=second["next_cursor"])
        walked = [r["file"]["id"] for page in (first, second, third) for r in page["results"]]
        self.assertEqual(sorted(walked), sorted(made))
        self.assertEqual(len(set(walked)), 5)
        self.assertIsNone(third["next_cursor"])

    def test_move_block_and_an_old_pc(self) -> None:
        plan = self.pc_on_group()
        Device.objects.filter(pk=self.pc.pk).update(agent_version="1.7.4.0")
        self.assertEqual(self.o.post(f"/api/storage/files/{plan}/move-to-drive/").status_code, 202)
        row = self.list()["results"][0]
        self.assertEqual(row["move"], {"state": "requested", "holder": self.pc.hostname, "needs_update": True})
        self.assertIsNone(row["file"]["drive_url"])
        Device.objects.filter(pk=self.pc.pk).update(agent_version="1.8.0.0")
        self.assertFalse(self.list()["results"][0]["move"]["needs_update"])

    def test_only_the_owner_token(self) -> None:
        self.ready_on_group()
        self.assertEqual(self.api(self.c.member_token, "Member").get(LIST).status_code, 401)
        self.assertIn(self.d.get(LIST).status_code, (401, 403))
        other = self.api(self.other.owner_token)
        self.assertEqual(other.get(LIST).json(), {"results": [], "next_cursor": None})


# --- summary -----------------------------------------------------------------------------------------------------------


class SummaryTests(_StorageCase):
    def test_numbers_and_the_quota_cache(self) -> None:
        self.ready_on_group()                                     # 81234 bytes on Drive
        self.ready_on_group(name="logo.png", mime="image/png")    # 81234 bytes on Drive
        plan = self.pc_on_group()                                 # 81234 bytes on a PC
        moving = self.pc_on_group(name="b.pdf")
        self.o.post(f"/api/storage/files/{moving}/move-to-drive/")
        stopped = self.ready_on_group()
        files.stop(self.row(stopped["id"]))                       # stopped: not counted
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        direct = self.reg(self.d, DEVICE, {"kind": "direct", "id": conv.pk}, local_ref="C:\\d.pdf").json()
        self.d.post(f"/api/devices/chat/{conv.pk}/messages/", {"body": "", "file_id": direct["id"]}, format="json")
        r = self.o.get(SUMMARY)
        self.assertEqual(r.status_code, 200, r.content)
        body = r.json()
        size = 81234
        self.assertEqual(body["totals"], {"files": 4, "bytes": 4 * size})
        self.assertEqual(body["on_drive"], {"files": 2, "bytes": 2 * size})
        self.assertEqual(body["on_pcs"], {"files": 2, "bytes": 2 * size, "moving": 1})
        self.assertEqual({k["kind"]: k["files"] for k in body["by_kind"]}, {"document": 3, "image": 1})
        self.assertEqual(body["google_quota"], {"limit": 16106127360, "usage": 1000})
        self.assertIsNotNone(plan)
        abouts = self.g.names().count("about")
        self.o.get(SUMMARY)
        self.assertEqual(self.g.names().count("about"), abouts)  # cached 10 minutes
        cache.delete(f"zinwe:drive:quota:{self.owner.pk}")
        self.g.about_error = GoogleError("server_error", 503)
        self.assertIsNone(self.o.get(SUMMARY).json()["google_quota"])  # Google won't say: null, not cached
        self.assertEqual(self.o.get(SUMMARY).json()["google_quota"]["usage"], 1000)
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        cache.delete(f"zinwe:drive:quota:{self.owner.pk}")
        self.assertIsNone(self.o.get(SUMMARY).json()["google_quota"])


# --- move to Drive, drive jobs (Z7b) -----------------------------------------------------------------------------------


class MoveTests(_StorageCase):
    def test_move_one_announces_the_job_to_the_pc_and_the_pc_finishes_it(self) -> None:
        plan = self.pc_on_group()
        self.clear_events()
        r = self.o.post(f"/api/storage/files/{plan}/move-to-drive/")
        self.assertEqual(r.status_code, 202, r.content)
        self.assertEqual(r.json()["move"]["state"], "requested")
        self.assertEqual(r.json()["file"]["drive"], {"state": "requested"})
        jobs = self.events("file.drive_job")
        self.assertEqual([(e.recipient, e.data) for e in jobs],
                         [(f"m{self.c.member.pk}", {"file_id": plan, "holder": f"d{self.pc.pk}"})])
        self.assertIn("chat.message.edited", {e.type for e in self.events()})  # G3: the line's drive block changed
        # The heartbeat carries the job (old agents ignore the key).
        hb = self.d.post("/api/devices/heartbeat/", {}, format="json")
        self.assertEqual(hb.json()["drive_jobs"], [plan])
        self.assertEqual(self.api(self.other.device_token, "Device").post(
            "/api/devices/heartbeat/", {}, format="json").json()["drive_jobs"], [])
        # Asking again announces nothing new.
        self.clear_events()
        self.assertEqual(self.o.post(f"/api/storage/files/{plan}/move-to-drive/").status_code, 202)
        self.assertEqual(self.events("file.drive_job"), [])
        # The holder uploads: session, then done.
        s = self.d.post(f"{DEVICE}{plan}/drive/session/")
        self.assertEqual(s.status_code, 200, s.content)
        self.assertEqual(self.d.post("/api/devices/heartbeat/", {}, format="json").json()["drive_jobs"], [])
        drive_id = self.g.complete_upload(s.json()["session_url"])
        done = self.d.post(f"{DEVICE}{plan}/drive/done/", {"drive_file_id": drive_id}, format="json")
        self.assertEqual(done.status_code, 200, done.content)
        f = self.row(plan)
        self.assertEqual((f.store, f.drive_state), ("drive", "ready"))
        row = self.list()["results"][0]
        self.assertIsNone(row["move"])
        self.assertEqual(row["file"]["opens"], "anywhere")
        r = self.o.post(f"/api/storage/files/{plan}/move-to-drive/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "already_on_drive"))

    def test_a_browser_holder_gets_its_jobs_on_its_route(self) -> None:
        from .rules import save

        save(self.owner, self.owner, {"mode": "pc", "rules": []})
        body = self.reg(self.o, OWNER, self.group_target(), local_ref="C:\\b.pdf", browser_id=BROWSER).json()
        save(self.owner, self.owner, {"mode": "drive", "rules": []})
        self.post_group(body["id"])
        self.clear_events()
        self.assertEqual(self.o.post(f"/api/storage/files/{body['id']}/move-to-drive/").status_code, 202)
        self.assertEqual([e.recipient for e in self.events("file.drive_job")], [f"o{self.owner.pk}"])
        r = self.o.get("/api/chat/files/drive-jobs/", {"browser_id": BROWSER})
        self.assertEqual((r.status_code, r.json()), (200, {"jobs": [body["id"]]}))
        self.assertEqual(self.o.get("/api/chat/files/drive-jobs/", {"browser_id": "br-other-123"}).json(),
                         {"jobs": []})
        self.assertEqual(self.o.get("/api/chat/files/drive-jobs/").status_code, 400)
        self.assertIn(self.d.get("/api/chat/files/drive-jobs/", {"browser_id": BROWSER}).status_code, (401, 403))

    def test_refusals(self) -> None:
        ready = self.ready_on_group()
        r = self.o.post(f"/api/storage/files/{ready['id']}/move-to-drive/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "already_on_drive"))
        gone = self.pc_on_group(name="gone.pdf")
        ChatFile.objects.filter(pk=gone).update(gone_at=timezone.now())
        r = self.o.post(f"/api/storage/files/{gone}/move-to-drive/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "not_movable"))
        stopped = self.pc_on_group(name="stopped.pdf")
        files.stop(self.row(stopped))
        self.assertEqual(self.o.post(f"/api/storage/files/{stopped}/move-to-drive/").json()["code"], "not_movable")
        # A direct chat's file is never listed: 404, and nothing changes.
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        direct = self.reg(self.d, DEVICE, {"kind": "direct", "id": conv.pk}, local_ref="C:\\d.pdf").json()
        self.d.post(f"/api/devices/chat/{conv.pk}/messages/", {"body": "", "file_id": direct["id"]}, format="json")
        self.assertEqual(self.o.post(f"/api/storage/files/{direct['id']}/move-to-drive/").status_code, 404)
        self.assertEqual(self.row(direct["id"]).drive_state, "")
        self.assertEqual(self.o.post(f"/api/storage/files/{uuid.uuid4()}/move-to-drive/").status_code, 404)
        plan = self.pc_on_group(name="plan2.pdf")
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        r = self.o.post(f"/api/storage/files/{plan}/move-to-drive/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_not_connected"))

    def test_bulk(self) -> None:
        a, b = self.pc_on_group(name="a.pdf"), self.pc_on_group(name="b.pdf")
        ready = self.ready_on_group()
        unknown = str(uuid.uuid4())
        r = self.o.post(BULK, {"ids": [a, b, a, ready["id"], unknown]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json(), {"requested": 2, "skipped": [{"id": ready["id"], "code": "already_on_drive"},
                                                               {"id": unknown, "code": "not_found"}]})
        self.assertEqual({self.row(a).drive_state, self.row(b).drive_state}, {"requested"})
        self.assertEqual(sorted(self.d.post("/api/devices/heartbeat/", {}, format="json").json()["drive_jobs"]),
                         sorted([a, b]))
        for bad in ({"ids": []}, {"ids": "x"}, {"ids": [str(uuid.uuid4())] * 201}, {}):
            self.assertEqual(self.o.post(BULK, bad, format="json").status_code, 400, bad)

    def test_heartbeat_jobs_cap_at_twenty(self) -> None:
        plan = self.pc_on_group()
        root = self.row(plan)
        holder = root.holder
        now = timezone.now()
        ChatFile.objects.bulk_create([
            ChatFile(id=uuid.uuid4(), owner=self.owner, by_member=self.c.member, name=f"f{i}.pdf", size=1,
                     holder=holder, local_ref="C:\\f.pdf", created_at=now, attached_at=now,
                     expires_at=now + timedelta(days=5), drive_state="requested", state_at=now)
            for i in range(25)])
        self.assertEqual(len(self.d.post("/api/devices/heartbeat/", {}, format="json").json()["drive_jobs"]), 20)
        with self.settings(ZINWE_DRIVE_ENABLED=False):  # Drive off on this server: the key stays, always empty
            self.assertEqual(self.d.post("/api/devices/heartbeat/", {}, format="json").json()["drive_jobs"], [])


# --- owner stop, trash in Drive -----------------------------------------------------------------------------------------


class OwnerStopTests(_StorageCase):
    def test_the_owner_stops_a_members_file_and_every_copy(self) -> None:
        body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        self.finish_upload(self.d, DEVICE, body)
        self.d.post(f"/api/devices/chat/{self.group.pk}/messages/", {"body": "", "file_id": body["id"]},
                    format="json")
        copy = self.o.post(f"/api/chat/groups/{self.ops.pk}/messages/", {"body": "", "file_ref": body["id"]},
                           format="json").json()["file"]["id"]
        self.clear_events()
        r = self.o.post(f"/api/storage/files/{body['id']}/stop/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["file"]["state"], r.json()["file"]["stopped_by"]), ("stopped", "owner"))
        for pk in (body["id"], copy):
            f = self.row(pk)
            self.assertEqual((f.stopped_by, f.state_at), ("owner", f.stopped_at))
        edited = {e.data["line"]["file"]["id"] for e in self.events("chat.message.edited")}
        self.assertEqual(edited, {body["id"], copy})
        # The sender sees "Stopped by": stopped_by on its own routes.
        self.assertEqual(self.d.get(f"{DEVICE}{body['id']}/").json()["stopped_by"], "owner")
        # A copy id is not a row of the list: 404.
        self.assertEqual(self.o.post(f"/api/storage/files/{copy}/stop/").status_code, 404)

    def test_trash_in_drive(self) -> None:
        design = self.ready_on_group()
        drive_id = self.row(design["id"]).drive_file_id
        copy = self.o.post(f"/api/chat/groups/{self.ops.pk}/messages/", {"body": "", "file_ref": design["id"]},
                           format="json").json()["file"]["id"]
        r = self.o.post(f"/api/storage/files/{design['id']}/trash-in-drive/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn(drive_id, self.g.trashed)
        self.assertEqual(r.json()["file"]["stopped_by"], "owner")
        self.assertIsNotNone(self.row(copy).stopped_at)
        self.assertEqual(self.g.names().count("trash_file"), 1)

    def test_trash_refusals_change_nothing(self) -> None:
        pc = self.pc_on_group()
        r = self.o.post(f"/api/storage/files/{pc}/trash-in-drive/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_not_ready"))
        design = self.ready_on_group()
        self.g.files[self.row(design["id"]).drive_file_id]["owner_sub"] = "g-sub-1"
        original_trash = self.g.trash_file

        def broken(access: str, file_id: str) -> None:
            raise GoogleError("server_error", 503)

        self.g.trash_file = broken  # type: ignore[method-assign]
        r = self.o.post(f"/api/storage/files/{design['id']}/trash-in-drive/")
        self.assertEqual((r.status_code, r.json()["code"]), (503, "drive_unreachable"))
        self.assertIsNone(self.row(design["id"]).stopped_at)
        self.g.trash_file = original_trash  # type: ignore[method-assign]
        # Already gone from Drive: stopping is all that is left.
        del self.g.files[self.row(design["id"]).drive_file_id]
        self.assertEqual(self.o.post(f"/api/storage/files/{design['id']}/trash-in-drive/").status_code, 200)
        self.assertIsNotNone(self.row(design["id"]).stopped_at)
        other = self.ready_on_group()
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        r = self.o.post(f"/api/storage/files/{other['id']}/trash-in-drive/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_not_connected"))


# --- import from the Google Picker (Z9) -------------------------------------------------------------------------------


class ImportTests(_StorageCase):
    def picked(self, name: str = "Brief.pdf", mime: str = "application/pdf", size: int = 2048, **extra: Any) -> str:
        """A file the owner picked in Google's Picker: our drive.file token can `files.get` it."""
        drive_id = f"1Picked{len(self.g.files):06d}xyz"
        self.g.files[drive_id] = {"id": drive_id, "name": name, "mimeType": mime, "size": str(size), "trashed": False,
                                  "md5Checksum": "a" * 32, "owner_sub": self.g.sub, **extra}
        return drive_id

    def test_import_registers_ready_holder_less_rows_to_attach(self) -> None:
        a, b = self.picked(), self.picked("photo.jpg", "image/jpeg")
        r = self.o.post(IMPORT, {"drive_file_ids": [a, b, a], "target": self.group_target()}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        out = r.json()
        self.assertEqual([f["name"] for f in out], ["Brief.pdf", "photo.jpg"])
        self.assertTrue(all(f["drive_url"] for f in out))
        f = self.row(out[0]["id"])
        self.assertEqual((f.holder, f.store, f.drive_state, f.drive_file_id, f.drive_sub, f.by_member_id),
                         ("", "drive", "ready", a, "g-sub-1", None))
        self.assertEqual((f.target_kind, f.target_id, f.size, f.kind), ("group", self.group.pk, 2048, "document"))
        self.assertIsNone(f.attached_at)
        self.assertIsNone(f.expires_at)
        self.assertEqual(self.g.names().count("get_file"), 2)  # checked with the server's own token, once each
        r = self.post_group(out[0]["id"])
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["file"]["opens"], "anywhere")
        # It sits where it was in Drive: never moved, never shared.
        self.assertNotIn("parents", self.g.files[a])
        self.assertNotIn("trash_file", self.g.names())

    def test_not_picked_is_all_or_nothing(self) -> None:
        good = self.picked()
        before = ChatFile.objects.count()
        r = self.o.post(IMPORT, {"drive_file_ids": [good, "1NotOurs000000x"], "target": self.group_target()},
                        format="json")
        self.assertEqual(r.status_code, 400, r.content)
        self.assertEqual((r.json()["code"], r.json()["ids"]), ("not_picked", ["1NotOurs000000x"]))
        trashed = self.picked(trashed=True)
        folder = self.picked("Folder", "application/vnd.google-apps.folder")
        doc = self.picked("Notes", "application/vnd.google-apps.document")
        for bad in (trashed, folder, doc):
            r = self.o.post(IMPORT, {"drive_file_ids": [bad], "target": self.group_target()}, format="json")
            self.assertEqual(r.json()["code"], "not_picked", bad)
        self.assertEqual(ChatFile.objects.count(), before)

    def test_targets(self) -> None:
        good = self.picked()
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        r = self.o.post(IMPORT, {"drive_file_ids": [good], "target": {"kind": "direct", "id": conv.pk}},
                        format="json")
        self.assertEqual(r.status_code, 404)  # the owner never reaches a direct chat
        self.assertEqual(self.o.post(IMPORT, {"drive_file_ids": [good]}, format="json").status_code, 400)
        r = self.o.post(IMPORT, {"drive_file_ids": [good], "target": {"kind": "note"}}, format="json")
        self.assertEqual((r.status_code, list(r.json())), (400, ["target"]))
        r = self.o.post(IMPORT, {"drive_file_ids": [good], "target": {"kind": "note", "id": 1}}, format="json")
        self.assertEqual(r.status_code, 404)  # v1.9 BD5b: a real target; no such note for this owner
        task = Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Fix")
        video = self.picked("clip.mp4", "video/mp4")
        r = self.o.post(IMPORT, {"drive_file_ids": [video], "target": {"kind": "task", "id": task.pk}},
                        format="json")
        self.assertEqual((r.status_code, list(r.json())), (400, ["drive_file_ids"]))
        r = self.o.post(IMPORT, {"drive_file_ids": [good], "target": {"kind": "new_task", "personal": False}},
                        format="json")
        self.assertEqual(r.status_code, 201, r.content)
        for bad in ([], ["bad id!"], [good] * 21, "x"):
            r = self.o.post(IMPORT, {"drive_file_ids": bad, "target": self.group_target()}, format="json")
            self.assertEqual(r.status_code, 400, bad)
        big = self.picked(size=10 * 1024 ** 4)
        r = self.o.post(IMPORT, {"drive_file_ids": [big], "target": self.group_target()}, format="json")
        self.assertEqual((r.status_code, list(r.json())), (400, ["drive_file_ids"]))

    def test_google_down_and_drive_off(self) -> None:
        good = self.picked()
        self.g.get_error = GoogleError("server_error", 503)
        r = self.o.post(IMPORT, {"drive_file_ids": [good], "target": self.group_target()}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (503, "drive_unreachable"))
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.BROKEN)
        r = self.o.post(IMPORT, {"drive_file_ids": [good], "target": self.group_target()}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_not_connected"))

    def test_no_route_makes_a_picker_token(self) -> None:
        good = self.picked()
        r = self.o.post(IMPORT, {"drive_file_ids": [good], "target": self.group_target()}, format="json")
        self.assertNotIn("ya29.", r.content.decode())
        self.assertNotIn("ya29.", self.o.get("/api/drive/").content.decode())


# --- the version gate (Y4, Drive part) and the owner Token -------------------------------------------------------------


class GateTests(_StorageCase):
    def test_every_storage_and_drive_route_but_the_callback_answers_426_to_an_old_app(self) -> None:
        from z_apps import versions
        from z_apps.models import AppVersionRule

        AppVersionRule.objects.create(app="zinwe_business", platform="android", min_version="9.0")
        versions.clear_cache()
        self.addCleanup(versions.clear_cache)
        old = {"HTTP_X_ZINWE_APP": "zinwe_business/1.8.0 (android; 1)"}
        any_id = uuid.uuid4()
        calls = [
            ("get", "/api/drive/"), ("post", "/api/drive/connect/"), ("post", "/api/drive/connect/finish/"),
            ("post", "/api/drive/disconnect/"), ("put", "/api/drive/rules/"),
            ("get", LIST), ("get", SUMMARY), ("post", BULK), ("post", IMPORT),
            ("post", f"/api/storage/files/{any_id}/move-to-drive/"), ("post", f"/api/storage/files/{any_id}/stop/"),
            ("post", f"/api/storage/files/{any_id}/trash-in-drive/"), ("get", "/api/chat/files/drive-jobs/"),
            ("get", f"{OWNER}search/"),
        ]
        for method, path in calls:
            r = getattr(self.o, method)(path, {}, format="json", **old)
            self.assertEqual((r.status_code, r.json().get("code")), (426, "update_required"), (method, path))
        # Never gated: Google's redirect, the relay's loopback broker, a PC.
        self.assertEqual(self.o.get("/api/drive/callback/", **old).status_code, 302)
        self.assertEqual(self.client.post("/api/internal/drive/open/", {}, content_type="application/json",
                                          **old).status_code, 403)
        self.assertEqual(self.d.post("/api/devices/heartbeat/", {}, format="json", **old).status_code, 200)
        # A current app passes.
        ok = {"HTTP_X_ZINWE_APP": "zinwe_business/9.0.0 (android; 1)"}
        self.assertEqual(self.o.get(LIST, **ok).status_code, 200)

    def test_staff_and_cookies_never_reach_storage(self) -> None:
        from django.contrib.auth import get_user_model

        staff = get_user_model().objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True)
        from rest_framework.authtoken.models import Token

        r = self.api(Token.objects.create(user=staff).key).get(LIST)
        self.assertIn(r.status_code, (403, 404))
        self.client.force_login(self.owner)
        self.assertIn(self.client.get(LIST).status_code, (401, 403))
