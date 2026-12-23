"""
Z3a (FILE-02, spec v18 §3.5, §3.6; §10.1 "Rules"): DriveRules, `decide()`, the `drive` block of `GET {P}` and
`PUT /api/drive/rules/`.
"""
from __future__ import annotations

from django.test import SimpleTestCase

from z_devices.models import Member
from z_live.models import LiveEvent

from . import rules
from ._testing import DriveCase, drive_on
from .models import DriveRules
from .rules import MB, ChoiceRequired, Decision, Rules, Target, apply_choice, decide_with

DEFAULTS = rules.defaults()
VIDEO_RULE = {"kinds": ["video"], "over_mb": 100, "then": "pc"}


def d(*, connected: bool = True, rules_: Rules = DEFAULTS, kind: str = "document", size: int = 1,
      target: Target | None = None, can_hold: bool = True, voice_note: bool = False) -> Decision:
    return decide_with(connected=connected, rules=rules_, kind=kind, size=size, target=target, can_hold=can_hold,
                       voice_note=voice_note)


def made(mode: str, *rows: dict) -> Rules:
    return Rules(mode, tuple(rows), 3)


class DecideTests(SimpleTestCase):
    def test_not_connected_keeps_everything_on_the_pc(self) -> None:
        self.assertEqual(d(connected=False), Decision("pc", "no_drive", "document"))
        refused = d(connected=False, can_hold=False)
        self.assertTrue(refused.refused)
        self.assertEqual(refused.refusal(), {"code": "files_need_pc", "reason": "no_drive",
                                             "detail": "Add files from the Zinwe app on your PC."})

    def test_a_direct_chat_and_a_private_task_never_reach_drive(self) -> None:
        drive_all = made("drive")
        for target, reason, text in (
                (Target("direct", 4), "direct_chat",
                 "Files in a direct chat are sent from the Zinwe app on your PC."),
                (Target("task", 9, private=True), "private_task", "Files on a private task stay on your PC."),
                (Target("new_task", personal=True), "private_task", "Files on a private task stay on your PC.")):
            self.assertEqual(d(rules_=drive_all, target=target).store, "pc", target)
            self.assertEqual(d(rules_=drive_all, target=target).reason, reason, target)
            refused = d(rules_=drive_all, target=target, can_hold=False)
            self.assertEqual(refused.refusal(), {"code": "files_need_pc", "reason": reason, "detail": text})
        # Group chats, the admin chat, a shared task and a new shared task follow the rules.
        for target in (Target("group", 1), Target("admin", 2), Target("task", 3), Target("new_task", personal=False),
                       None):
            self.assertEqual(d(rules_=drive_all, target=target).store, "drive", target)

    def test_the_100_mb_edge(self) -> None:
        self.assertEqual(d(kind="video", size=100 * MB).store, "drive")      # exactly 100 MB: the mode
        self.assertEqual(d(kind="video", size=100 * MB + 1).store, "pc")     # one byte over: the rule
        self.assertEqual(d(kind="video", size=100 * MB + 1).reason, "rule_pc")
        self.assertEqual(d(kind="image", size=500 * MB).store, "drive")      # another kind

    def test_the_first_matching_rule_wins(self) -> None:
        set_ = made("ask", {"kinds": [], "over_mb": 1000, "then": "pc"},
                    {"kinds": ["image", "video"], "over_mb": None, "then": "drive"},
                    {"kinds": ["image"], "over_mb": None, "then": "pc"})
        self.assertEqual(d(rules_=set_, kind="image", size=2000 * MB).store, "pc")    # row 1 (any kind)
        self.assertEqual(d(rules_=set_, kind="image", size=5 * MB).store, "drive")    # row 2 before row 3
        self.assertEqual(d(rules_=set_, kind="document", size=5 * MB).store, "ask")   # no row: the mode

    def test_a_voice_note_never_asks(self) -> None:
        self.assertEqual(d(rules_=made("ask"), kind="audio", voice_note=True).store, "drive")
        self.assertEqual(d(rules_=made("ask"), kind="audio").store, "ask")
        self.assertEqual(d(rules_=made("pc"), kind="audio", voice_note=True).store, "pc")

    def test_a_caller_that_cant_hold_files(self) -> None:
        self.assertEqual(d(rules_=made("ask"), can_hold=False).store, "drive")
        self.assertEqual(d(rules_=made("drive"), can_hold=False).store, "drive")
        refused = d(kind="video", size=101 * MB, can_hold=False)
        self.assertEqual(refused.refusal(), {"code": "files_need_pc", "reason": "rule_pc",
                                             "detail": "Videos over 100 MB are sent from a PC."})
        refused = d(rules_=made("drive", {"kinds": ["document"], "over_mb": None, "then": "pc"}), can_hold=False)
        self.assertEqual(refused.refusal()["detail"], "Documents are sent from a PC.")
        # A size-less rule or mode `pc`: the kind's words without a size (the spec only words the sized rule).
        self.assertEqual(d(rules_=made("pc"), kind="file", can_hold=False).refusal()["detail"],
                         "Files are sent from a PC.")
        self.assertEqual(d(rules_=made("pc"), kind="video", can_hold=False).refusal()["reason"], "rule_pc")

    def test_apply_choice(self) -> None:
        self.assertEqual(apply_choice(Decision("ask"), "pc"), "pc")
        self.assertEqual(apply_choice(Decision("ask"), "drive"), "drive")
        for bad in (None, "", "cloud"):
            with self.assertRaises(ChoiceRequired) as caught:
                apply_choice(Decision("ask"), bad)
            self.assertEqual(caught.exception.body(), {"code": "store_choice_required", "choices": ["drive", "pc"],
                                                       "detail": "Choose where this file goes."})
        self.assertEqual(apply_choice(Decision("pc", "rule_pc"), "drive"), "pc")  # the server's answer wins
        self.assertEqual(apply_choice(Decision("drive"), "pc"), "drive")


class DecideWithTheDatabaseTests(DriveCase):
    def test_decide_reads_the_connection_and_the_rules(self) -> None:
        self.assertEqual(rules.decide(self.owner, "document", 1, None, True).reason, "no_drive")
        self.connect()
        self.assertEqual(rules.decide(self.owner, "document", 1, None, True).store, "drive")
        self.assertEqual(rules.decide(self.owner.pk, "video", 101 * MB, None, True).store, "pc")
        rules.save(self.owner, self.owner, {"mode": "ask", "rules": []})
        self.assertEqual(rules.decide(self.owner, "video", 101 * MB, None, True).store, "ask")
        self.owner_api().post("/api/drive/disconnect/")
        self.assertEqual(rules.decide(self.owner, "video", 1, None, True).reason, "no_drive")

    def test_damaged_stored_rows_are_skipped(self) -> None:
        DriveRules.objects.create(owner=self.owner, mode="nonsense", version=4,
                                  rules=[{"kinds": ["video"], "over_mb": 5, "then": "pc"}, "junk",
                                         {"kinds": ["spaceship"], "then": "pc"}])
        snap = rules.rules_for(self.owner.pk)
        self.assertEqual((snap.mode, snap.version, list(snap.rules)),
                         ("drive", 4, [{"kinds": ["video"], "over_mb": 5, "then": "pc"}]))


class PutRulesTests(DriveCase):
    URL = "/api/drive/rules/"

    def put(self, data: object):  # type: ignore[no-untyped-def]
        return self.owner_api().put(self.URL, data, format="json")

    def test_save_bumps_the_version_only_on_a_change(self) -> None:
        priya = Member.objects.create(owner=self.owner, name="Priya", email="priya@acme.in")
        body = {"mode": "ask", "rules": [{"kinds": ["video", "video"], "over_mb": 500, "then": "pc"},
                                         {"kinds": [], "over_mb": None, "then": "drive"}]}
        r = self.put(body)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json(), {"mode": "ask", "version": 2,
                                    "rules": [{"kinds": ["video"], "over_mb": 500, "then": "pc"},
                                              {"kinds": [], "over_mb": None, "then": "drive"}]})
        row = DriveRules.objects.get()
        self.assertEqual((row.updated_by, row.version), (self.owner, 2))
        events = LiveEvent.objects.filter(type="drive.changed")
        self.assertEqual(set(events.values_list("recipient", flat=True)),
                         {f"o{self.owner.pk}", f"m{self.c.member.pk}", f"m{priya.pk}"})
        self.assertEqual(events.get(recipient=f"o{self.owner.pk}").data["rules_version"], 2)
        # The same again: no new version, no event.
        self.assertEqual(self.put(body).json()["version"], 2)
        self.assertEqual(LiveEvent.objects.filter(type="drive.changed").count(), 3)
        self.assertEqual(self.put({"mode": "pc", "rules": []}).json()["version"], 3)
        self.assertEqual(self.owner_api().get("/api/drive/").json()["rules"], {"mode": "pc", "version": 3,
                                                                               "rules": []})

    def test_works_before_drive_is_connected(self) -> None:
        self.assertEqual(self.put({"mode": "pc", "rules": []}).status_code, 200)

    def test_errors_per_field(self) -> None:
        cases = (
            ({"mode": "cloud", "rules": []}, {"mode": ["Choose pc, drive or ask."]}),
            ({"rules": []}, {"mode": ["Choose pc, drive or ask."]}),
            ({"mode": "pc", "rules": "x"}, {"rules": ["A list of rules."]}),
            ({"mode": "pc", "rules": [VIDEO_RULE] * 11}, {"rules": ["Up to 10 rules."]}),
            ({"mode": "pc", "rules": [VIDEO_RULE, {"kinds": ["film"], "over_mb": 0, "then": "x"}]},
             {"rules[1].kinds": ["Kinds are any of: image, video, audio, document, file (empty = any file)."],
              "rules[1].over_mb": ["A size in MB from 1 to 100000, or null for any size."],
              "rules[1].then": ["Choose pc, drive or ask."]}),
            ({"mode": "pc", "rules": [{"kinds": "video", "over_mb": True, "then": "pc"}]},
             {"rules[0].kinds": ["Kinds are any of: image, video, audio, document, file (empty = any file)."],
              "rules[0].over_mb": ["A size in MB from 1 to 100000, or null for any size."]}),
            ({"mode": "pc", "rules": [{"over_mb": 100001, "then": "pc"}]},
             {"rules[0].over_mb": ["A size in MB from 1 to 100000, or null for any size."]}),
            ({"mode": "pc", "rules": ["junk"]}, {"rules[0]": ["Each rule is an object with kinds, over_mb and then."]}),
            ([1, 2], {"non_field_errors": ["Send {mode, rules}."]}),
        )
        for data, errors in cases:
            r = self.put(data)
            self.assertEqual((r.status_code, r.json()), (400, errors), data)
        self.assertFalse(DriveRules.objects.exists())  # nothing saved by a refused PUT
        self.assertFalse(LiveEvent.objects.filter(type="drive.changed").exists())
        self.assertEqual(self.put({"mode": "pc", "rules": [VIDEO_RULE] * 10}).status_code, 200)

    def test_drive_off_is_503(self) -> None:
        with drive_on(ZINWE_DRIVE_ENABLED=False):
            r = self.put({"mode": "pc", "rules": []})
        self.assertEqual((r.status_code, r.json()["code"]), (503, "drive_off"))
        self.assertFalse(DriveRules.objects.exists())


class FilesDriveBlockTests(DriveCase):
    OWNER = "/api/chat/files/"
    DEVICE = "/api/devices/chat/files/"

    def block(self, client, path: str):  # type: ignore[no-untyped-def]
        r = client.get(path)
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()["drive"]

    def test_the_owner_and_the_pc_get_the_same_rules(self) -> None:
        owner = self.block(self.owner_api(), self.OWNER)
        self.assertEqual(owner, {"connected": False, "mode": "drive", "version": 1, "rules": [VIDEO_RULE],
                                 "never_drive": ["direct", "private_task", "private_note"], "can_hold": False})
        self.assertTrue(self.block(self.owner_api(), self.OWNER + "?browser_id=tab-1234abcd")["can_hold"])
        for bad in ("short", "has space!", "x" * 65):
            self.assertFalse(self.block(self.owner_api(), f"{self.OWNER}?browser_id={bad}")["can_hold"], bad)
        device = self.block(self.api(self.c.device_token, "Device"), self.DEVICE)
        self.assertEqual({**device, "can_hold": False}, owner)
        self.assertTrue(device["can_hold"])

    def test_the_block_follows_connect_and_rules(self) -> None:
        self.connect()
        self.owner_api().put("/api/drive/rules/", {"mode": "ask", "rules": []}, format="json")
        device = self.block(self.api(self.c.device_token, "Device"), self.DEVICE)
        self.assertEqual((device["connected"], device["mode"], device["version"], device["rules"]),
                         (True, "ask", 2, []))
        self.assertEqual(self.block(self.owner_api(), self.OWNER)["version"], 2)

    def test_each_company_sees_its_own(self) -> None:
        self.connect()
        self.assertFalse(self.block(self.api(self.other.device_token, "Device"), self.DEVICE)["connected"])
