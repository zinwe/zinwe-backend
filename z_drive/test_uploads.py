"""
Z3b / Z4a / Z5 (FILE-02, FILE-04, L12 G3; spec v18 §3.1, §3.6, §3.7, §3.10):

- register with `target` / `store_choice` / `voice_note` on the owner, PC and member prefixes (v1.7 golden without a
  target), the upload session Google gets (folder, size, Origin allow-list), `drive/session|done|failed`;
- attach binding (`wrong_target`, `upload_not_done`, `new_task`), the 24 h lifetime of a holder-less upload;
- the state rules of a Drive file (ready: no end, never pruned, a lost PC copy doesn't matter; missing -> gone);
- tickets (Drive ticket without a holder key or a Drive id; holder ticket; 409 drive_disconnected / drive_not_ready);
- FileJSON additions, `state_at` + `stopped_by`, G3 / admin chat / task events;
- the member file routes F1–F8 (DECISIONS L76(1)), `files_send` and the reconcile job.
Google is always the fake (`DriveCase`); nothing here talks to Google.
"""
from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from unittest import mock
from urllib.parse import parse_qs, unquote, urlsplit

from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from z_apps import versions
from z_apps.models import AppVersionRule
from z_chat import files
from z_chat import services as chat
from z_chat.models import ChatFile, ChatMessage
from z_devices.models import Member, Message, Task
from z_live.models import LiveEvent
from z_relay import tickets

from . import rules, uploads
from ._testing import DriveCase
from .google import GoogleError
from .models import DriveConnection

OWNER = "/api/chat/files/"
DEVICE = "/api/devices/chat/files/"
MEMBER = "/api/member/chat/files/"
BROWSER = "br-7f3a9c21e5"
PDF = {"name": "invoice-1142.pdf", "size": 81234, "mime": "application/pdf"}


class _Case(DriveCase):
    def setUp(self) -> None:
        super().setUp()
        self.connect()
        self.priya = Member.objects.create(owner=self.owner, name="Priya Nair", email="priya@acme.in")
        self.group = chat.create_group(self.owner, "Design", "", [self.c.member.pk, self.priya.pk])
        self.o = self.owner_api()
        self.m = self.api(self.c.member_token, "Member")
        self.d = self.api(self.c.device_token, "Device")

    # --- helpers --------------------------------------------------------------------------------------------------

    def reg(self, client: Any, prefix: str, target: Any = None, **extra: Any) -> Any:
        body: dict[str, Any] = {**PDF, **extra}
        if target is not None:
            body["target"] = target
        return client.post(prefix, body, format="json")

    def group_target(self) -> dict[str, Any]:
        return {"kind": "group", "id": self.group.pk}

    def phone_file(self, target: dict[str, Any] | None = None) -> dict[str, Any]:
        r = self.reg(self.m, MEMBER, target or self.group_target())
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def owner_file(self, target: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
        r = self.reg(self.o, OWNER, target or self.group_target(), **extra)
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()

    def finish_upload(self, client: Any, prefix: str, body: dict[str, Any], **override: Any) -> Any:
        drive_id = self.g.complete_upload(body["upload"]["session_url"], **override)
        return client.post(f"{prefix}{body['id']}/drive/done/", {"drive_file_id": drive_id}, format="json")

    def ready_owner_file(self, target: dict[str, Any] | None = None) -> dict[str, Any]:
        body = self.owner_file(target)
        r = self.finish_upload(self.o, OWNER, body)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def post_group(self, file_id: str, client: Any = None) -> Any:
        return (client or self.o).post(f"/api/chat/groups/{self.group.pk}/messages/", {"body": "", "file_id": file_id},
                                       format="json")

    def row(self, file_id: str) -> ChatFile:
        return ChatFile.objects.get(pk=file_id)

    def events(self, type_: str | None = None) -> list[LiveEvent]:
        qs = LiveEvent.objects.order_by("id")
        return list(qs.filter(type=type_) if type_ else qs)

    def clear_events(self) -> None:
        LiveEvent.objects.all().delete()


# --- register --------------------------------------------------------------------------------------------------------


class RegisterTests(_Case):
    def test_no_target_is_v17_byte_for_byte(self) -> None:
        r = self.reg(self.o, OWNER, local_ref="C:\\Docs\\invoice.pdf", browser_id=BROWSER)
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertNotIn("upload", body)
        self.assertEqual((body["store"], body["drive"], body["opens"], body["stopped_by"]),
                         ("pc", None, "holder_online", None))
        f = self.row(body["id"])
        self.assertEqual((f.target_kind, f.store, f.drive_state), ("", "pc", ""))
        # v1.7: local_ref stays required without a target; a member session can't send at all.
        self.assertEqual(self.reg(self.o, OWNER, browser_id=BROWSER).status_code, 400)
        r = self.reg(self.m, MEMBER, local_ref="x")
        self.assertEqual((r.status_code, r.json()),
                         (403, {"code": "files_need_pc", "detail": "Add files from the Zinwe app on your PC."}))

    def test_a_phone_upload_opens_a_session_in_the_chat_folder(self) -> None:
        body = self.phone_file()
        self.assertEqual((body["store"], body["drive"], body["opens"], body["state"]),
                         ("drive", {"state": "uploading"}, "no", "ok"))
        self.assertEqual(set(body["upload"]), {"session_url", "expires_at", "chunk_bytes"})
        self.assertEqual(body["upload"]["chunk_bytes"], 8388608)
        self.assertTrue(body["upload"]["session_url"].startswith("https://www.googleapis.com/upload/drive/v3/files"))
        session = self.g.sessions[body["upload"]["session_url"]]
        conn = DriveConnection.objects.get(owner=self.owner)
        self.assertEqual(session["metadata"]["parents"], [conn.chat_folder_id])
        self.assertEqual(session["metadata"]["appProperties"],
                         {"zinwe_file": body["id"], "zinwe_owner": str(self.owner.pk)})
        self.assertEqual((session["size"], session["mime"], session["origin"]), (81234, "application/pdf", ""))
        f = self.row(body["id"])
        self.assertEqual((f.holder, f.local_ref, f.by_member_id, f.drive_sessions), ("", "", self.c.member.pk, 1))
        self.assertEqual((f.target_kind, f.target_id), ("group", self.group.pk))
        # The session URL is never kept on the server.
        stored = json.dumps([str(getattr(f, fld.attname)) for fld in ChatFile._meta.concrete_fields])
        self.assertNotIn("upload_id", stored)

    def test_a_task_file_goes_to_the_task_folder(self) -> None:
        task = Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Fix")
        body = self.owner_file({"kind": "task", "id": task.pk})
        conn = DriveConnection.objects.get(owner=self.owner)
        self.assertEqual(self.g.sessions[body["upload"]["session_url"]]["metadata"]["parents"], [conn.task_folder_id])

    def test_origin_only_from_the_allow_list(self) -> None:
        with override_settings(ZINWE_DRIVE_UPLOAD_ORIGINS=["https://portal.test"]):
            good = self.o.post(OWNER, {**PDF, "target": self.group_target()}, format="json",
                               HTTP_ORIGIN="https://portal.test")
            bad = self.o.post(OWNER, {**PDF, "target": self.group_target()}, format="json",
                              HTTP_ORIGIN="https://evil.example")
        self.assertEqual(self.g.sessions[good.json()["upload"]["session_url"]]["origin"], "https://portal.test")
        self.assertEqual(self.g.sessions[bad.json()["upload"]["session_url"]]["origin"], "")

    def test_a_pc_upload_keeps_its_copy_and_gets_a_session(self) -> None:
        r = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\Docs\\invoice.pdf")
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual((body["store"], body["opens"]), ("drive", "holder_online"))
        self.assertIn("upload", body)
        self.assertTrue(self.row(body["id"]).holder.startswith("d"))
        # A caller that keeps the file must say where it is.
        self.assertEqual(self.reg(self.d, DEVICE, self.group_target()).json(), {"local_ref": ["This field is required."]})

    def test_drive_not_connected(self) -> None:
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        r = self.reg(self.m, MEMBER, self.group_target())
        self.assertEqual((r.status_code, r.json()["code"], r.json()["reason"]), (403, "files_need_pc", "no_drive"))
        r = self.reg(self.o, OWNER, self.group_target())  # the Business app (no browser_id) can't keep it either
        self.assertEqual(r.status_code, 403)
        r = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf")
        self.assertEqual((r.status_code, r.json()["store"]), (201, "pc"))
        self.assertNotIn("upload", r.json())

    def test_ask_needs_a_store_choice_and_a_voice_note_never_asks(self) -> None:
        rules.save(self.owner, self.owner, {"mode": "ask", "rules": []})
        r = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf")
        self.assertEqual((r.status_code, r.json()), (400, {"code": "store_choice_required", "choices": ["drive", "pc"],
                                                          "detail": "Choose where this file goes."}))
        r = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf", store_choice="pc")
        self.assertEqual((r.status_code, r.json()["store"]), (201, "pc"))
        r = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf", store_choice="drive")
        self.assertEqual((r.status_code, r.json()["store"]), (201, "drive"))
        voice = {"name": "voice.webm", "size": 5000, "mime": "audio/webm", "duration_s": 12, "voice_note": True,
                 "local_ref": "C:\\v.webm", "target": self.group_target()}
        r = self.d.post(DEVICE, voice, format="json")
        self.assertEqual((r.status_code, r.json()["store"], r.json()["kind"]), (201, "drive", "audio"))
        self.assertEqual(self.reg(self.m, MEMBER, self.group_target()).json()["store"], "drive")  # can't hold: drive

    def test_a_pc_rule_refuses_a_phone_with_its_reason(self) -> None:
        rules.save(self.owner, self.owner, {"mode": "drive", "rules": [{"kinds": ["document"], "over_mb": 1,
                                                                         "then": "pc"}]})
        r = self.reg(self.m, MEMBER, self.group_target(), size=2 * 1048576)
        self.assertEqual((r.status_code, r.json()), (403, {"code": "files_need_pc", "reason": "rule_pc",
                                                          "detail": "Documents over 1 MB are sent from a PC."}))
        self.assertEqual(self.reg(self.m, MEMBER, self.group_target()).status_code, 201)

    def test_a_direct_chat_and_a_private_task_stay_on_the_pc(self) -> None:
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        target = {"kind": "direct", "id": conv.pk}
        r = self.reg(self.m, MEMBER, target)
        self.assertEqual((r.status_code, r.json()["reason"]), (403, "direct_chat"))
        r = self.reg(self.d, DEVICE, target, local_ref="C:\\x.pdf")
        self.assertEqual((r.status_code, r.json()["store"]), (201, "pc"))
        self.assertEqual(self.reg(self.o, OWNER, target).status_code, 404)  # never the owner
        r = self.reg(self.m, MEMBER, {"kind": "new_task", "personal": True})
        self.assertEqual((r.status_code, r.json()["reason"]), (403, "private_task"))
        private = Task.objects.create(owner=self.owner, member=self.c.member, kind="personal", visibility="private",
                                      title="Mine")
        r = self.reg(self.m, MEMBER, {"kind": "task", "id": private.pk})
        self.assertEqual((r.status_code, r.json()["reason"]), (403, "private_task"))

    def test_targets_the_caller_cant_post_to_are_404(self) -> None:
        other_group = chat.create_group(self.other.owner, "Theirs", "", [self.other.member.pk])
        other_task = Task.objects.create(owner=self.other.owner, member=self.other.member, kind="assigned", title="X")
        for target in ({"kind": "group", "id": other_group.pk}, {"kind": "admin", "id": self.other.member.pk},
                       {"kind": "task", "id": other_task.pk}, {"kind": "new_task", "personal": True}):
            self.assertEqual(self.reg(self.o, OWNER, target).status_code, 404, target)
        self.assertEqual(self.reg(self.m, MEMBER, {"kind": "admin", "id": self.priya.pk}).status_code, 404)
        self.assertEqual(self.reg(self.m, MEMBER, {"kind": "new_task", "personal": False}).status_code, 404)
        self.assertEqual(self.reg(self.m, MEMBER, {"kind": "group", "id": other_group.pk}).status_code, 404)
        # v1.9 BD5b: `note` is a real target now: a note the caller can't add files to is 404 like the rest.
        self.assertEqual(self.reg(self.o, OWNER, {"kind": "note", "id": 1}).status_code, 404)
        for bad in ({"kind": "note"}, {"kind": "group"}, {"kind": "group", "id": "7"}, "group",
                    {"kind": "new_task"}, {"kind": "planet", "id": 1}):
            r = self.reg(self.o, OWNER, bad)
            self.assertEqual(r.status_code, 400, bad)
            self.assertIn("target", r.json())
        self.assertEqual(ChatFile.objects.count(), 0)

    def test_a_task_target_refuses_a_risky_file(self) -> None:
        task = Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Fix")
        r = self.reg(self.o, OWNER, {"kind": "task", "id": task.pk}, name="setup.exe", mime="")
        self.assertEqual(r.status_code, 400)
        self.assertIn("name", r.json())

    def test_a_failed_session_open(self) -> None:
        self.g.session_error = GoogleError("server_error", 503)
        r = self.reg(self.m, MEMBER, self.group_target())
        self.assertEqual((r.status_code, r.json()["code"]), (503, "drive_unreachable"))
        self.assertEqual(ChatFile.objects.count(), 0)  # a phone has no copy: nothing kept
        self.g.session_error = GoogleError("server_error", 503)
        r = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf")
        self.assertEqual((r.status_code, r.json()["drive"]), (201, {"state": "failed"}))
        self.assertNotIn("upload", r.json())
        self.assertEqual(r.json()["opens"], "holder_online")

    def test_a_trashed_folder_is_made_again(self) -> None:
        conn = DriveConnection.objects.get(owner=self.owner)
        self.g.files[conn.chat_folder_id]["trashed"] = True
        body = self.phone_file()
        conn.refresh_from_db()
        self.assertEqual(self.g.sessions[body["upload"]["session_url"]]["metadata"]["parents"], [conn.chat_folder_id])
        self.assertFalse(self.g.files[conn.chat_folder_id]["trashed"])


# --- session / done / failed -----------------------------------------------------------------------------------------


class DoneTests(_Case):
    def test_done_makes_it_ready(self) -> None:
        body = self.phone_file()
        r = self.finish_upload(self.m, MEMBER, body)
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()
        self.assertEqual((out["store"], out["drive"], out["opens"], out["expires_at"]),
                         ("drive", {"state": "ready"}, "anywhere", None))
        self.assertIsNotNone(out["state_at"])
        f = self.row(body["id"])
        self.assertEqual((f.drive_state, f.drive_sub, f.drive_md5, f.expires_at), ("ready", "g-sub-1", "0" * 32, None))
        self.assertIsNotNone(f.drive_uploaded_at)
        self.assertNotIn(f.drive_file_id, r.content.decode())  # never the Drive id in FileJSON

    def test_done_is_idempotent(self) -> None:
        body = self.phone_file()
        drive_id = self.g.complete_upload(body["upload"]["session_url"])
        url = f"{MEMBER}{body['id']}/drive/done/"
        self.assertEqual(self.m.post(url, {"drive_file_id": drive_id}, format="json").status_code, 200)
        self.assertEqual(self.m.post(url, {"drive_file_id": drive_id}, format="json").status_code, 200)
        r = self.m.post(url, {"drive_file_id": "1AnotherDriveId0000"}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "already_on_drive"))

    def test_done_refuses_a_bad_or_unknown_id(self) -> None:
        body = self.phone_file()
        url = f"{MEMBER}{body['id']}/drive/done/"
        for bad in ("short", "has spaces in it!", "x" * 129):
            r = self.m.post(url, {"drive_file_id": bad}, format="json")
            self.assertEqual((r.status_code, r.json()["code"]), (400, "drive_file_mismatch"), bad)
        r = self.m.post(url, {"drive_file_id": "1NoSuchFile00000"}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (400, "drive_file_mismatch"))
        self.assertEqual(self.row(body["id"]).drive_state, "uploading")

    def test_a_wrong_size_or_parent_is_trashed(self) -> None:
        for override in ({"size": 5}, {"parents": ["somewhere-else"]}):
            body = self.phone_file()
            r = self.finish_upload(self.m, MEMBER, body, **override)
            self.assertEqual((r.status_code, r.json()["code"]), (400, "drive_file_mismatch"), override)
            self.assertEqual(len(self.g.trashed), 1 if "size" in override else 2)
            self.assertEqual(self.row(body["id"]).drive_state, "uploading")

    def test_a_sha_mismatch_is_refused(self) -> None:
        body = self.phone_file()
        f = self.row(body["id"])
        ChatFile.objects.filter(pk=f.pk).update(sha256="a" * 64)
        r = self.finish_upload(self.m, MEMBER, body, sha256Checksum="b" * 64)
        self.assertEqual((r.status_code, r.json()["code"]), (400, "drive_file_mismatch"))

    def test_another_files_upload_is_refused_and_never_trashed(self) -> None:
        mine, theirs = self.phone_file(), self.phone_file()
        their_drive_id = self.g.complete_upload(theirs["upload"]["session_url"])
        r = self.m.post(f"{MEMBER}{mine['id']}/drive/done/", {"drive_file_id": their_drive_id}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (400, "drive_file_mismatch"))
        self.assertEqual(self.g.trashed, [])
        self.g.files[their_drive_id]["trashed"] = True  # a trashed upload of its own: refused
        r = self.m.post(f"{MEMBER}{theirs['id']}/drive/done/", {"drive_file_id": their_drive_id}, format="json")
        self.assertEqual(r.status_code, 400)

    def test_done_after_stop_is_ready_but_stays_stopped(self) -> None:
        body = self.phone_file()
        self.assertEqual(self.m.post(f"{MEMBER}{body['id']}/stop/").status_code, 200)
        r = self.finish_upload(self.m, MEMBER, body)
        self.assertEqual((r.status_code, r.json()["state"], r.json()["opens"]), (200, "stopped", "no"))
        self.assertEqual(self.row(body["id"]).drive_state, "ready")

    def test_done_while_drive_is_disconnected_marks_failed(self) -> None:
        body = self.phone_file()
        drive_id = self.g.complete_upload(body["upload"]["session_url"])
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        r = self.m.post(f"{MEMBER}{body['id']}/drive/done/", {"drive_file_id": drive_id}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_disconnected"))
        self.assertEqual(self.row(body["id"]).drive_state, "failed")

    def test_done_on_a_file_that_never_went_to_drive(self) -> None:
        r = self.reg(self.d, DEVICE, local_ref="C:\\x.pdf")
        r = self.d.post(f"{DEVICE}{r.json()['id']}/drive/done/", {"drive_file_id": "1DriveFile000001abc"},
                        format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_not_ready"))

    def test_failed(self) -> None:
        body = self.phone_file()
        url = f"{MEMBER}{body['id']}/drive/failed/"
        r = self.m.post(url, {"reason": "boredom"}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (400, "bad_reason"))
        r = self.m.post(url, {"reason": "network"}, format="json")
        self.assertEqual((r.status_code, r.json()["drive"]), (200, {"state": "failed"}))
        self.assertIsNotNone(self.row(body["id"]).state_at)
        self.assertEqual(self.finish_upload(self.m, MEMBER, body).status_code, 200)  # a late done still wins
        r = self.m.post(url, {"reason": "network"}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "already_on_drive"))


class SessionTests(_Case):
    def test_another_session_up_to_five(self) -> None:
        body = self.phone_file()
        url = f"{MEMBER}{body['id']}/drive/session/"
        for n in range(2, 6):
            r = self.m.post(url)
            self.assertEqual(r.status_code, 200, r.content)
            self.assertEqual(set(r.json()), {"session_url", "expires_at", "chunk_bytes"})
            self.assertEqual(self.row(body["id"]).drive_sessions, n)
        r = self.m.post(url)
        self.assertEqual((r.status_code, r.json()["code"]), (409, "too_many_tries"))

    def test_a_ready_stopped_or_pc_file(self) -> None:
        body = self.phone_file()
        self.finish_upload(self.m, MEMBER, body)
        r = self.m.post(f"{MEMBER}{body['id']}/drive/session/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "already_on_drive"))
        body = self.phone_file()
        self.m.post(f"{MEMBER}{body['id']}/stop/")
        self.assertEqual(self.m.post(f"{MEMBER}{body['id']}/drive/session/").status_code, 410)
        # A file kept on a PC never goes to Drive on its own (DR7 holds for a direct chat's file too).
        pc = self.reg(self.d, DEVICE, local_ref="C:\\x.pdf").json()
        r = self.d.post(f"{DEVICE}{pc['id']}/drive/session/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "not_movable"))

    def test_session_when_drive_is_disconnected(self) -> None:
        body = self.phone_file()
        self.m.post(f"{MEMBER}{body['id']}/drive/failed/", {"reason": "network"}, format="json")
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        r = self.m.post(f"{MEMBER}{body['id']}/drive/session/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_not_connected"))

    def test_only_the_registrant_or_the_holder(self) -> None:
        body = self.phone_file()
        for client, prefix in ((self.o, OWNER), (self.api(self.other.member_token, "Member"), MEMBER)):
            for action in ("session", "done", "failed"):
                r = client.post(f"{prefix}{body['id']}/drive/{action}/", {"reason": "network"}, format="json")
                self.assertEqual(r.status_code, 404, (prefix, action))
        # The same member on their PC may finish it.
        r = self.d.post(f"{DEVICE}{body['id']}/drive/failed/", {"reason": "other"}, format="json")
        self.assertEqual(r.status_code, 200)
        # The owner's own upload through the owner prefix.
        mine = self.owner_file()
        self.assertEqual(self.o.post(f"{OWNER}{mine['id']}/drive/session/").status_code, 200)


# --- attach ----------------------------------------------------------------------------------------------------------


class AttachTests(_Case):
    def test_a_holder_less_file_attaches_only_when_ready(self) -> None:
        body = self.owner_file()
        r = self.post_group(body["id"])
        self.assertEqual((r.status_code, r.json()), (409, {"code": "upload_not_done",
                                                          "detail": "This file is still uploading to Google Drive."}))
        self.finish_upload(self.o, OWNER, body)
        r = self.post_group(body["id"])
        self.assertEqual(r.status_code, 201, r.content)
        self.assertIsNone(r.json()["file"]["expires_at"])
        self.assertIsNone(self.row(body["id"]).expires_at)

    def test_a_pc_file_attaches_while_uploading(self) -> None:
        body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        r = self.d.post(f"/api/devices/chat/{self.group.pk}/messages/", {"body": "", "file_id": body["id"]},
                        format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["file"]["opens"], "holder_online")
        self.assertIsNotNone(self.row(body["id"]).expires_at)  # 30 days until Drive has it

    def test_wrong_target(self) -> None:
        other = chat.create_group(self.owner, "Sales", "", [self.priya.pk])
        body = self.ready_owner_file()
        r = self.o.post(f"/api/chat/groups/{other.pk}/messages/", {"body": "", "file_id": body["id"]}, format="json")
        self.assertEqual((r.status_code, r.json()), (400, {"code": "wrong_target", "detail": "Attach it again."}))
        r = self.o.post(f"/api/devices/members/{self.c.member.pk}/message/", {"body": "", "file_id": body["id"]},
                        format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (400, "wrong_target"))
        self.assertEqual(self.post_group(body["id"]).status_code, 201)  # the right place still works

    def test_a_group_file_cant_go_to_a_direct_chat(self) -> None:
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        r = self.d.post(f"/api/devices/chat/{conv.pk}/messages/", {"body": "", "file_id": body["id"]}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (400, "wrong_target"))

    def test_admin_chat_both_ways(self) -> None:
        body = self.ready_owner_file({"kind": "admin", "id": self.priya.pk})
        r = self.o.post(f"/api/devices/members/{self.c.member.pk}/message/", {"body": "", "file_id": body["id"]},
                        format="json")
        self.assertEqual(r.status_code, 400)
        r = self.o.post(f"/api/devices/members/{self.priya.pk}/message/", {"body": "", "file_id": body["id"]},
                        format="json")
        self.assertEqual(r.status_code, 201, r.content)
        reply = self.reg(self.d, DEVICE, {"kind": "admin", "id": None}, local_ref="C:\\x.pdf").json()
        r = self.d.post("/api/devices/messages/", {"body": "", "file_id": reply["id"]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)

    def test_new_task_kind_must_match(self) -> None:
        task_file = self.ready_owner_file({"kind": "task", "id": Task.objects.create(
            owner=self.owner, member=self.c.member, kind="assigned", title="Fix").pk})
        r = self.o.post("/api/tasks/", {"title": "New", "who": {"member_ids": [self.c.member.pk]},
                                        "attachment_ids": [task_file["id"]]}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (400, "wrong_target"))
        new = self.ready_owner_file({"kind": "new_task", "personal": False})
        r = self.o.post("/api/tasks/", {"title": "New", "who": {"member_ids": [self.c.member.pk]},
                                        "attachment_ids": [new["id"]]}, format="json")
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(self.row(new["id"]).task_id, r.json()["id"])

    def test_a_phone_attaches_to_a_task_only_with_drive(self) -> None:
        task = Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Fix")
        body = self.phone_file({"kind": "task", "id": task.pk})
        url = f"/api/tasks/{task.pk}/attachments/"
        r = self.m.post(url, {"file_id": body["id"]}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "upload_not_done"))
        self.finish_upload(self.m, MEMBER, body)
        r = self.m.post(url, {"file_id": body["id"]}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        r = self.m.post(url, {"file_id": body["id"]}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "files_need_pc"))

    def test_a_holder_less_upload_waits_24_hours(self) -> None:
        phone = self.owner_file()
        pc = self.reg(self.o, OWNER, self.group_target(), local_ref="C:\\x.pdf", browser_id=BROWSER).json()
        two_hours_ago = timezone.now() - timedelta(hours=2)
        ChatFile.objects.filter(pk__in=[phone["id"], pc["id"]]).update(created_at=two_hours_ago)
        self.assertEqual(files.waiting(self.owner.pk, None), 1)  # only the Drive upload still counts
        self.finish_upload(self.o, OWNER, phone)
        self.assertEqual(self.post_group(phone["id"]).status_code, 201)
        r = self.post_group(pc["id"])
        self.assertEqual(r.status_code, 400)
        ChatFile.objects.filter(pk=phone["id"]).update(attached_at=None, chat_line=None,
                                                       created_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(files.waiting(self.owner.pk, None), 0)


# --- state rules ------------------------------------------------------------------------------------------------------


class StateTests(_Case):
    def test_a_ready_drive_file_never_grows_old_and_ignores_a_lost_pc_copy(self) -> None:
        body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        self.assertEqual(self.finish_upload(self.d, DEVICE, body).status_code, 200)
        self.d.post(f"/api/devices/chat/{self.group.pk}/messages/", {"body": "", "file_id": body["id"]}, format="json")
        self.assertIsNone(self.row(body["id"]).expires_at)
        ChatFile.objects.filter(pk=body["id"]).update(created_at=timezone.now() - timedelta(days=40))
        result = files.prune_chat_files()
        self.assertEqual(result.expired, 0)
        r = self.d.patch(f"{DEVICE}{body['id']}/", {"gone": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.status_code, r.json()["state"], r.json()["opens"]), (200, "ok", "anywhere"))
        f = self.row(body["id"])
        self.assertIsNotNone(f.gone_at)
        ChatFile.objects.filter(pk=f.pk).update(drive_state=files.DRIVE_MISSING)
        r = self.d.get(f"{DEVICE}{body['id']}/")
        self.assertEqual((r.json()["state"], r.json()["available"], r.json()["opens"]), ("gone", False, "no"))

    def test_a_failed_upload_keeps_the_30_days_and_its_pc(self) -> None:
        body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        r = self.d.post(f"{DEVICE}{body['id']}/drive/failed/", {"reason": "quota"}, format="json")
        self.assertEqual((r.json()["opens"], r.json()["drive"]), ("holder_online", {"state": "failed"}))
        self.assertIsNotNone(r.json()["expires_at"])

    def test_prune_leaves_holder_less_rows_to_reconcile(self) -> None:
        body = self.owner_file()
        ChatFile.objects.filter(pk=body["id"]).update(created_at=timezone.now() - timedelta(hours=3))
        self.assertEqual(files.prune_chat_files().unattached, 0)
        self.assertTrue(ChatFile.objects.filter(pk=body["id"]).exists())

    def test_a_ready_file_of_another_google_account_is_off(self) -> None:
        body = self.ready_owner_file()
        ChatFile.objects.filter(pk=body["id"]).update(drive_sub="g-sub-someone-else")
        r = self.o.get(f"{OWNER}{body['id']}/")
        self.assertEqual((r.json()["drive"], r.json()["opens"]), ({"state": "off"}, "no"))


# --- tickets ---------------------------------------------------------------------------------------------------------


def _ticket_of(url: str) -> str:
    return unquote(parse_qs(urlsplit(url).query)["t"][0])


class TicketTests(_Case):
    def test_a_drive_ticket_has_no_holder_and_no_drive_id(self) -> None:
        body = self.ready_owner_file()
        self.post_group(body["id"])
        r = self.m.post(f"{MEMBER}{body['id']}/ticket/")
        self.assertEqual(r.status_code, 200, r.content)
        out = r.json()
        self.assertEqual(set(out), {"url", "inline_url", "status_url", "expires_at"})
        self.assertIn(f"/relay/drive/{body['id']}?t=", out["url"])
        self.assertTrue(out["inline_url"].endswith("&inline=1"))
        t = _ticket_of(out["url"])
        data = tickets.read(t, tickets.DRIVE)
        self.assertEqual((data["f"], data["s"]), (body["id"], 81234))
        self.assertNotIn("h", data)
        self.assertIsNone(tickets.read(t, tickets.GET))  # never a holder ticket
        drive_id = self.row(body["id"]).drive_file_id
        self.assertNotIn(drive_id, json.dumps(data))
        self.assertNotIn(drive_id, r.content.decode())

    def test_a_holder_ticket_still_has_no_drive_scope(self) -> None:
        body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        r = self.d.post(f"{DEVICE}{body['id']}/ticket/")
        self.assertIn(f"/relay/file/{body['id']}?t=", r.json()["url"])
        self.assertIsNone(tickets.read(_ticket_of(r.json()["url"]), tickets.DRIVE))
        self.assertIsNone(tickets.read(tickets.make_get(body["id"], 1, "a", "d1"), tickets.DRIVE))

    def test_409s_and_410(self) -> None:
        body = self.owner_file()
        r = self.o.post(f"{OWNER}{body['id']}/ticket/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_not_ready"))
        self.finish_upload(self.o, OWNER, body)
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        r = self.o.post(f"{OWNER}{body['id']}/ticket/")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "drive_disconnected"))
        self.assertEqual(self.o.get(f"{OWNER}{body['id']}/").json()["drive"], {"state": "off"})
        # A ready file whose PC still has it falls back to the PC.
        pc = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        ChatFile.objects.filter(pk=pc["id"]).update(store="drive", drive_state="ready", drive_sub="g-sub-1")
        self.assertIn("/relay/file/", self.d.post(f"{DEVICE}{pc['id']}/ticket/").json()["url"])
        files.stop(self.row(body["id"]))
        self.assertEqual(self.o.post(f"{OWNER}{body['id']}/ticket/").status_code, 410)


# --- events (Z5) -----------------------------------------------------------------------------------------------------


class EventTests(_Case):
    def test_ready_on_a_group_line_sends_g3(self) -> None:
        body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        line = self.d.post(f"/api/devices/chat/{self.group.pk}/messages/", {"body": "", "file_id": body["id"]},
                           format="json").json()
        self.clear_events()
        self.assertEqual(self.finish_upload(self.d, DEVICE, body).status_code, 200)
        rows = self.events()
        self.assertEqual({r.recipient for r in rows},
                         {f"o{self.owner.pk}", f"m{self.c.member.pk}", f"m{self.priya.pk}"})
        for row in rows:
            self.assertEqual((row.type, row.data["reason"]), ("chat.message.edited", "file_state"))
            self.assertEqual(row.data["line"]["file"]["drive"], {"state": "ready"})
            self.assertEqual(row.data["line"]["file"]["state_at"], self.events()[0].data["line"]["file"]["state_at"])
        self.assertIsNone(ChatMessage.objects.get(pk=line["id"]).edited_at)
        self.clear_events()
        self.d.patch(f"{DEVICE}{body['id']}/", {"gone": True}, format="json")
        self.assertEqual(self.events(), [])  # a ready Drive file: nothing changed for anyone

    def test_failed_and_gone_send_g3(self) -> None:
        body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        self.d.post(f"/api/devices/chat/{self.group.pk}/messages/", {"body": "", "file_id": body["id"]},
                    format="json")
        self.clear_events()
        self.d.post(f"{DEVICE}{body['id']}/drive/failed/", {"reason": "network"}, format="json")
        self.assertEqual({r.data["line"]["file"]["drive"]["state"] for r in self.events()}, {"failed"})
        self.clear_events()
        self.d.patch(f"{DEVICE}{body['id']}/", {"gone": True}, format="json")
        self.assertEqual({(r.type, r.data["reason"], r.data["line"]["file"]["state"]) for r in self.events()},
                         {("chat.message.edited", "file_state", "gone")})
        f = self.row(body["id"])
        self.assertEqual(f.state_at, f.gone_at)

    def test_an_unattached_file_tells_nobody(self) -> None:
        body = self.owner_file()
        self.clear_events()
        self.finish_upload(self.o, OWNER, body)
        self.assertEqual(self.events(), [])

    def test_a_direct_chat_file_never_reaches_the_owner(self) -> None:
        conv, _ = chat.start_direct(self.c.member, self.priya.pk)
        body = self.reg(self.d, DEVICE, {"kind": "direct", "id": conv.pk}, local_ref="C:\\x.pdf").json()
        self.d.post(f"/api/devices/chat/{conv.pk}/messages/", {"body": "", "file_id": body["id"]}, format="json")
        self.clear_events()
        self.assertEqual(self.d.post(f"{DEVICE}{body['id']}/stop/").status_code, 200)
        rows = self.events()
        self.assertTrue(rows)
        self.assertNotIn(f"o{self.owner.pk}", {r.recipient for r in rows})
        self.assertEqual(self.row(body["id"]).stopped_by, "sender")

    def test_an_admin_chat_file_updates_the_admin_line(self) -> None:
        body = self.reg(self.d, DEVICE, {"kind": "admin", "id": None}, local_ref="C:\\x.pdf").json()
        msg = self.d.post("/api/devices/messages/", {"body": "", "file_id": body["id"]}, format="json").json()
        self.clear_events()
        self.finish_upload(self.d, DEVICE, body)
        self.assertIn("admin_chat.message.updated", {r.type for r in self.events()})
        self.assertIsNotNone(Message.objects.get(pk=msg["id"]).edited_at)

    def test_a_task_file_sends_task_upsert_file_state(self) -> None:
        task = Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Fix")
        body = self.reg(self.d, DEVICE, {"kind": "task", "id": task.pk}, local_ref="C:\\x.pdf").json()
        self.assertEqual(self.d.post(f"/api/tasks/{task.pk}/attachments/", {"file_id": body["id"]},
                                     format="json").status_code, 200)
        self.clear_events()
        rev = Task.objects.get(pk=task.pk).rev
        self.finish_upload(self.d, DEVICE, body)
        upserts = self.events("task.upsert")
        self.assertTrue(upserts)
        self.assertEqual({r.data["reason"] for r in upserts}, {"file_state"})
        self.assertEqual(Task.objects.get(pk=task.pk).rev, rev + 1)
        self.clear_events()
        self.d.post(f"{DEVICE}{body['id']}/stop/")
        self.assertEqual({r.data["reason"] for r in self.events("task.upsert")}, {"file_removed"})


# --- member routes (F1–F8) and files_send ------------------------------------------------------------------------------


class MemberRouteTests(_Case):
    def test_f1_send_and_drive_block(self) -> None:
        r = self.m.get(MEMBER)
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual(set(body), {"allowed", "max_bytes", "keep_days", "send", "drive"})
        self.assertEqual((body["send"], body["drive"]["connected"], body["drive"]["can_hold"]), ("drive", True, False))
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.BROKEN)
        self.assertEqual(self.m.get(MEMBER).json()["send"], "none")

    def test_f3_f5_f6_f7(self) -> None:
        body = self.phone_file()
        self.finish_upload(self.m, MEMBER, body)
        r = self.m.get(f"{MEMBER}{body['id']}/")
        self.assertEqual((r.status_code, r.json()["mine"], r.json()["opens"]), (200, True, "anywhere"))
        self.assertEqual(self.m.get(f"{MEMBER}{body['id']}/thumb/").status_code, 404)  # no preview sent
        # Not attached yet: not in "Shared by me".
        self.assertEqual(self.m.get(f"{MEMBER}shared/").json(), [])
        ChatFile.objects.filter(pk=body["id"]).update(attached_at=timezone.now())
        shared = self.m.get(f"{MEMBER}shared/").json()
        self.assertEqual([s["id"] for s in shared], [body["id"]])
        self.assertFalse({"holder", "local_ref", "sha256"} & set(shared[0]))
        priya = Member.objects.get(pk=self.priya.pk)
        from z_apps._testing import make_session

        _, token = make_session(priya)
        self.assertEqual(self.api(token, "Member").post(f"{MEMBER}{body['id']}/stop/").status_code, 404)
        r = self.m.post(f"{MEMBER}{body['id']}/stop/")
        self.assertEqual((r.status_code, r.json()["state"], r.json()["stopped_by"]), (200, "stopped", "sender"))

    def test_the_old_app_gets_426(self) -> None:
        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="9.0")
        versions.clear_cache()
        self.addCleanup(versions.clear_cache)
        r = self.m.get(MEMBER, HTTP_X_ZINWE_APP="zinwe/1.8.0 (android; 1)")
        self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"))
        AppVersionRule.objects.create(app="zinwe_business", platform="android", min_version="9.0")
        versions.clear_cache()
        r = self.o.post(f"{OWNER}{self.owner_file()['id']}/drive/session/",
                        HTTP_X_ZINWE_APP="zinwe_business/1.8.0 (android; 1)")
        self.assertEqual(r.status_code, 426)
        r = self.o.post("/api/drive/connect/peek/", {"pending": "x"}, format="json",
                        HTTP_X_ZINWE_APP="zinwe_business/1.8.0 (android; 1)")
        self.assertEqual(r.status_code, 426)

    def test_files_send_on_me_and_today(self) -> None:
        self.assertEqual(self.m.get("/api/member/me/").json()["files_send"], "drive")
        with CaptureQueriesContext(connection) as ctx:
            r = self.m.get("/api/member/today/")
        self.assertEqual((r.status_code, r.json()["files_send"]), (200, "drive"))
        self.assertLessEqual(len(ctx.captured_queries), 15)
        DriveConnection.objects.filter(owner=self.owner).update(state=DriveConnection.State.DISCONNECTED)
        self.assertEqual(self.m.get("/api/member/today/").json()["files_send"], "none")


# --- reconcile -------------------------------------------------------------------------------------------------------


class ReconcileTests(_Case):
    def test_a_stuck_upload_found_in_drive_is_ready_else_failed(self) -> None:
        found, lost = self.phone_file(), self.phone_file()
        self.g.complete_upload(found["upload"]["session_url"])
        ChatFile.objects.filter(pk__in=[found["id"], lost["id"]]).update(
            created_at=timezone.now() - timedelta(hours=25), drive_started_at=timezone.now() - timedelta(hours=25),
            attached_at=timezone.now())
        result = uploads.reconcile()
        self.assertEqual((result.ready, result.failed, result.errors), (1, 1, []))
        self.assertEqual(self.row(found["id"]).drive_state, "ready")
        self.assertEqual(self.row(lost["id"]).drive_state, "failed")

    def test_an_unsent_upload_is_trashed_and_deleted(self) -> None:
        body, young = self.phone_file(), self.phone_file()
        drive_id = self.g.complete_upload(body["upload"]["session_url"])
        ChatFile.objects.filter(pk=body["id"]).update(created_at=timezone.now() - timedelta(hours=25),
                                                      drive_state="failed")
        result = uploads.reconcile()
        self.assertEqual((result.trashed, result.deleted), (1, 1))
        self.assertEqual(self.g.trashed, [drive_id])
        self.assertFalse(ChatFile.objects.filter(pk=body["id"]).exists())
        self.assertTrue(ChatFile.objects.filter(pk=young["id"]).exists())
        self.assertIn("deleted", result.summary())

    def test_google_down_leaves_the_rows(self) -> None:
        stuck, unsent = self.phone_file(), self.phone_file()
        ChatFile.objects.filter(pk=stuck["id"]).update(created_at=timezone.now() - timedelta(hours=25),
                                                       drive_started_at=timezone.now() - timedelta(hours=25),
                                                       attached_at=timezone.now())
        ChatFile.objects.filter(pk=unsent["id"]).update(created_at=timezone.now() - timedelta(hours=25))
        from . import tokens

        with mock.patch("z_drive.tokens.access_token", side_effect=tokens.google_down()):
            result = uploads.reconcile()
        self.assertEqual((result.ready, result.failed, result.deleted), (0, 0, 0))
        self.assertEqual(self.row(stuck["id"]).drive_state, "uploading")  # tried again next hour
        self.assertTrue(ChatFile.objects.filter(pk=unsent["id"]).exists())

    def test_run_jobs_runs_it(self) -> None:
        from z_main.management.commands.run_jobs import JOBS

        self.assertIn(("drive uploads", uploads.reconcile), JOBS)


# --- wave 9 review fixes ---------------------------------------------------------------------------------------------


NEED_PC = {"code": "files_need_pc", "detail": "Add files from the Zinwe app on your PC."}


class ReviewFixTests(_Case):
    """be-drive Z3b-Z5 review (wave 9): findings 1, 2, 3/9, 5, 6 and 11."""

    def group_line(self, file_id: str) -> Any:
        return self.d.post(f"/api/devices/chat/{self.group.pk}/messages/", {"body": "", "file_id": file_id},
                           format="json")

    def test_a_phone_without_a_target_gets_files_need_pc_finding_1(self) -> None:
        # Exactly what a phone or member web sends: no local_ref (it keeps no copy), no target.
        for body in (dict(PDF), {**PDF, "local_ref": ""}, {**PDF, "target": None}, {"name": "x.pdf"}, {}):
            r = self.m.post(MEMBER, body, format="json")
            self.assertEqual((r.status_code, r.json()), (403, NEED_PC), body)
        self.assertEqual(ChatFile.objects.count(), 0)
        # With a target the member register still validates its fields.
        r = self.m.post(MEMBER, {"size": 10, "target": self.group_target()}, format="json")
        self.assertEqual((r.status_code, set(r.json())), (400, {"name"}))
        # A PC (or the owner's browser) without a target must still say where its copy is (v1.7).
        self.assertEqual(self.reg(self.d, DEVICE).json(), {"local_ref": ["This field is required."]})

    def test_a_session_opened_late_is_not_stuck_finding_2(self) -> None:
        body = self.phone_file()
        old = timezone.now() - timedelta(hours=30)
        ChatFile.objects.filter(pk=body["id"]).update(created_at=old, drive_started_at=old, drive_state="failed",
                                                      attached_at=timezone.now())
        r = self.m.post(f"{MEMBER}{body['id']}/drive/session/")
        self.assertEqual(r.status_code, 200, r.content)
        f = self.row(body["id"])
        self.assertEqual(f.drive_state, "uploading")
        self.assertGreater(f.drive_started_at, timezone.now() - timedelta(minutes=1))
        self.clear_events()
        result = uploads.reconcile()
        self.assertEqual((result.ready, result.failed), (0, 0))
        self.assertEqual(self.row(body["id"]).drive_state, "uploading")  # its PUTs may still be going
        self.assertEqual(self.events(), [])
        # 24 hours after that session opened, it is stuck.
        result = uploads.reconcile(now=timezone.now() + timedelta(hours=25))
        self.assertEqual(result.failed, 1)
        self.assertEqual(self.row(body["id"]).drive_state, "failed")

    def test_a_row_without_a_start_stamp_falls_back_to_created_at_finding_2(self) -> None:
        young, old = self.phone_file(), self.phone_file()
        ChatFile.objects.filter(pk__in=[young["id"], old["id"]]).update(drive_started_at=None,
                                                                         attached_at=timezone.now())
        ChatFile.objects.filter(pk=old["id"]).update(created_at=timezone.now() - timedelta(hours=25))
        self.assertEqual(uploads.reconcile().failed, 1)
        self.assertEqual((self.row(young["id"]).drive_state, self.row(old["id"]).drive_state),
                         ("uploading", "failed"))

    def test_register_stamps_the_start(self) -> None:
        self.assertIsNotNone(self.row(self.phone_file()["id"]).drive_started_at)
        pc = self.reg(self.d, DEVICE, local_ref="C:\\x.pdf").json()
        self.assertIsNone(self.row(pc["id"]).drive_started_at)  # never went to Drive

    def test_gone_then_done_stamps_state_at_and_sends_g3_findings_3_9(self) -> None:
        body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        self.assertEqual(self.group_line(body["id"]).status_code, 201)
        self.assertEqual(self.d.patch(f"{DEVICE}{body['id']}/", {"gone": True}, format="json").json()["state"],
                         "gone")
        earlier = timezone.now() - timedelta(minutes=1)
        ChatFile.objects.filter(pk=body["id"]).update(state_at=earlier)
        self.clear_events()
        r = self.finish_upload(self.d, DEVICE, body)
        self.assertEqual((r.status_code, r.json()["state"], r.json()["opens"]), (200, "ok", "anywhere"))
        f = self.row(body["id"])
        self.assertGreater(f.state_at, earlier)
        rows = self.events()
        self.assertEqual({r.recipient for r in rows},
                         {f"o{self.owner.pk}", f"m{self.c.member.pk}", f"m{self.priya.pk}"})
        self.assertEqual({(r.type, r.data["reason"], r.data["line"]["file"]["state"], r.data["line"]["file"]["opens"])
                          for r in rows}, {("chat.message.edited", "file_state", "ok", "anywhere")})

    def test_gone_then_ready_by_reconcile_on_a_task_file_findings_3_9(self) -> None:
        task = Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Fix")
        body = self.reg(self.d, DEVICE, {"kind": "task", "id": task.pk}, local_ref="C:\\x.pdf").json()
        self.assertEqual(self.d.post(f"/api/tasks/{task.pk}/attachments/", {"file_id": body["id"]},
                                     format="json").status_code, 200)
        self.d.patch(f"{DEVICE}{body['id']}/", {"gone": True}, format="json")
        self.assertEqual(self.row(body["id"]).gone_at is not None, True)
        earlier = timezone.now() - timedelta(minutes=1)
        ChatFile.objects.filter(pk=body["id"]).update(state_at=earlier,
                                                      drive_started_at=timezone.now() - timedelta(hours=25))
        self.g.complete_upload(body["upload"]["session_url"])
        self.clear_events()
        rev = Task.objects.get(pk=task.pk).rev
        self.assertEqual(uploads.reconcile().ready, 1)
        f = self.row(body["id"])
        self.assertEqual(files.state(f), files.STATE_OK)
        self.assertGreater(f.state_at, earlier)
        self.assertEqual({r.data["reason"] for r in self.events("task.upsert")}, {"file_state"})
        self.assertEqual(Task.objects.get(pk=task.pk).rev, rev + 1)

    def test_a_stopped_file_turning_ready_stays_quiet(self) -> None:
        body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        self.group_line(body["id"])
        self.d.post(f"{DEVICE}{body['id']}/stop/")
        stamped = self.row(body["id"]).state_at
        self.clear_events()
        self.assertEqual(self.finish_upload(self.d, DEVICE, body).status_code, 200)
        self.assertEqual(self.row(body["id"]).state_at, stamped)
        self.assertEqual(self.events(), [])

    def test_a_ready_drive_file_whose_pc_lost_its_copy_still_attaches_finding_5(self) -> None:
        body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
        self.assertEqual(self.finish_upload(self.d, DEVICE, body).status_code, 200)
        self.assertEqual(self.d.patch(f"{DEVICE}{body['id']}/", {"gone": True}, format="json").json()["state"], "ok")
        r = self.group_line(body["id"])
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()["file"]["opens"], "anywhere")
        # Not in Drive yet: a lost copy still blocks the attach.
        other = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\y.pdf").json()
        self.d.patch(f"{DEVICE}{other['id']}/", {"gone": True}, format="json")
        r = self.group_line(other["id"])
        self.assertEqual((r.status_code, r.json()), (400, {"file_id": [files.NOT_FOUND]}))

    def test_a_second_finished_session_is_trashed_finding_6(self) -> None:
        body = self.phone_file()
        second = self.m.post(f"{MEMBER}{body['id']}/drive/session/").json()
        first_id = self.g.complete_upload(body["upload"]["session_url"])
        second_id = self.g.complete_upload(second["session_url"])
        url = f"{MEMBER}{body['id']}/drive/done/"
        self.assertEqual(self.m.post(url, {"drive_file_id": first_id}, format="json").status_code, 200)
        r = self.m.post(url, {"drive_file_id": second_id}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "already_on_drive"))
        self.assertEqual(self.g.trashed, [second_id])
        self.assertFalse(self.g.files[first_id]["trashed"])
        self.assertEqual(self.m.post(url, {"drive_file_id": first_id}, format="json").status_code, 200)
        # Another file's upload is never trashed through this file.
        other = self.phone_file()
        other_id = self.g.complete_upload(other["upload"]["session_url"])
        r = self.m.post(url, {"drive_file_id": other_id}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "already_on_drive"))
        self.assertEqual(self.g.trashed, [second_id])

    def test_two_dones_racing_trash_the_loser_finding_6(self) -> None:
        body = self.phone_file()
        second = self.m.post(f"{MEMBER}{body['id']}/drive/session/").json()
        first_id = self.g.complete_upload(body["upload"]["session_url"])
        second_id = self.g.complete_upload(second["session_url"])
        real_get = self.g.get_file

        def get_file(access: str, file_id: str, fields: str = "") -> dict[str, Any]:
            meta = real_get(access, file_id, fields)
            # The other session's done wins while this one is between files.get and the row lock.
            ChatFile.objects.filter(pk=body["id"]).update(store="drive", drive_state="ready", drive_file_id=first_id)
            return meta

        with mock.patch.object(self.g, "get_file", side_effect=get_file):
            r = self.m.post(f"{MEMBER}{body['id']}/drive/done/", {"drive_file_id": second_id}, format="json")
        self.assertEqual((r.status_code, r.json()["code"]), (409, "already_on_drive"))
        self.assertEqual(self.g.trashed, [second_id])
        self.assertEqual(self.row(body["id"]).drive_file_id, first_id)

    def test_reconcile_trashes_a_found_but_invalid_upload_finding_6(self) -> None:
        body = self.phone_file()
        drive_id = self.g.complete_upload(body["upload"]["session_url"], size=5)
        ChatFile.objects.filter(pk=body["id"]).update(drive_started_at=timezone.now() - timedelta(hours=25),
                                                      attached_at=timezone.now())
        result = uploads.reconcile()
        self.assertEqual((result.ready, result.failed, result.errors), (0, 1, []))
        self.assertEqual(self.g.trashed, [drive_id])
        self.assertEqual(self.row(body["id"]).drive_state, "failed")

    def test_the_session_url_goes_only_to_the_uploader_finding_11(self) -> None:
        import logging

        # Every log line, both the zinwe.* loggers (captured at DEBUG on "zinwe" itself, so its configured level
        # can't hide a line) and every other logger (root).
        with self.assertLogs(level="DEBUG") as root_logs, self.assertLogs("zinwe", level="DEBUG") as logs:
            logging.getLogger("zinwe.drive").debug("marker: capture is on")
            logging.getLogger("wave9.root").debug("marker: root capture is on")
            body = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\x.pdf").json()
            self.assertIn("upload_id", body["upload"]["session_url"])
            self.assertEqual(self.group_line(body["id"]).status_code, 201)
            again = self.d.post(f"{DEVICE}{body['id']}/drive/session/").json()
            self.assertIn("upload_id", again["session_url"])
            self.assertEqual(self.finish_upload(self.d, DEVICE, {"id": body["id"], "upload": again}).status_code, 200)
            task = Task.objects.create(owner=self.owner, member=self.c.member, kind="assigned", title="Fix")
            on_task = self.reg(self.d, DEVICE, {"kind": "task", "id": task.pk}, local_ref="C:\\t.pdf").json()
            self.d.post(f"/api/tasks/{task.pk}/attachments/", {"file_id": on_task["id"]}, format="json")
            self.finish_upload(self.d, DEVICE, on_task)
            # The failed-open paths: at register (a PC keeps its copy) and on a new session.
            self.g.session_error = GoogleError("server_error", 503)
            failed_open = self.reg(self.d, DEVICE, self.group_target(), local_ref="C:\\y.pdf").json()
            self.assertEqual(failed_open["drive"], {"state": "failed"})
            self.g.session_error = GoogleError("server_error", 503)
            r = self.d.post(f"{DEVICE}{failed_open['id']}/drive/session/")
            self.assertEqual(r.status_code, 503)
            self.d.post(f"{DEVICE}{failed_open['id']}/drive/failed/", {"reason": "network"}, format="json")
            self.assertEqual(self.group_line(failed_open["id"]).status_code, 201)  # its PC copy still serves
            self.d.patch(f"{DEVICE}{body['id']}/", {"gone": True}, format="json")
        captured = "\n".join(logs.output + root_logs.output)
        self.assertIn("marker: capture is on", captured)
        self.assertIn("marker: root capture is on", captured)
        self.assertIn("not opened", captured)  # the failed-open lines were written, without the URL
        self.assertNotIn("upload_id", captured)
        self.assertNotIn("googleapis", captured)
        for file_id in (body["id"], on_task["id"], failed_open["id"]):
            for client, prefix in ((self.o, OWNER), (self.d, DEVICE), (self.m, MEMBER)):
                r = client.get(f"{prefix}{file_id}/")
                self.assertEqual(r.status_code, 200, (prefix, r.content))
                self.assertNotIn("upload_id", r.content.decode(), prefix)
                self.assertNotIn("upload", r.json(), prefix)
        shared = self.m.get(f"{MEMBER}shared/")
        self.assertEqual(shared.status_code, 200)
        self.assertTrue(shared.json())
        self.assertNotIn("upload_id", shared.content.decode())
        task_body = self.d.get(f"/api/tasks/{task.pk}/").content.decode()
        self.assertNotIn("upload_id", task_body)
        rows = self.events()
        self.assertTrue({"chat.message.edited", "task.upsert"} <= {r.type for r in rows})
        for row in rows:
            self.assertNotIn("upload_id", json.dumps(row.data), row.type)
        # Nor is it ever stored (also checked at register).
        for f in ChatFile.objects.all():
            stored = json.dumps([str(getattr(f, fld.attname)) for fld in ChatFile._meta.concrete_fields])
            self.assertNotIn("upload_id", stored)
