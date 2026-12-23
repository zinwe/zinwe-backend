"""
v1.9 VOICE-03 (BD8, specs/v19.md §8.3, §14 S9 / S10, §15 "be z_voice"): `POST /api/voice/command/`.

- the rules reader on a table of English / Hindi / Hinglish commands (tasks, notes, messages, dates, times, names, two
  people with the same name, a member giving a task to someone else);
- the AI reader through a FAKE client only (never the network, never any AI): what the prompt carries (exactly text,
  date, weekday and first names by index, S9; no ids, emails, group names, roles or the owner's name), structured
  outputs, the refusal fallback,
  refusal / cut-off / timeout / bad answers falling back to the rules draft at 0 s;
- S10: nothing is written but the AI minutes rows (every table's row count is compared, review finding 13); the minutes (v2.0 V11: 3-60 s per AI read, rules free, refused at the
  limit), the AI voice switches, validation, the PC-without-member answer and the version gate.
"""
from __future__ import annotations

import json
import logging
from datetime import date, datetime
from datetime import timezone as dt_tz
from types import SimpleNamespace
from typing import Any
from unittest import mock

from django.apps import apps
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from z_apps._testing import make_company, make_session
from z_chat import services as chat_services
from z_chat.models import ChatMessage
from z_devices.models import Member, Message, Task
from z_notes.models import Note

from . import ai, command, reader
from .models import AiUsageEvent, AiUsageMonth, AiVoiceSettings

COMMAND = "/api/voice/command/"
TODAY = date(2026, 12, 22)  # a Tuesday
AI_ON = override_settings(ZINWE_AI_VOICE_ENABLED=True, ANTHROPIC_API_KEY="test-key-never-sent",
                          ZINWE_VOICE_MODEL="claude-opus-5-5")
PLANTED = "Rahul ka OTP 482913 hai"


def _no_network() -> Any:
    raise AssertionError("a test reached the real AI client")


class FakeAi:
    """Stands in for `anthropic.Anthropic()`: records every create() call and answers what the test set."""

    def __init__(self, answer: Any = None, stop: str = "end_turn", exc: Exception | None = None,
                 raw: str | None = None) -> None:
        self.answer, self.stop, self.exc, self.raw = answer, stop, exc, raw
        self.calls: list[dict[str, Any]] = []

    @property
    def beta(self) -> FakeAi:
        return self

    @property
    def messages(self) -> FakeAi:
        return self

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.exc is not None:
            raise self.exc
        text = self.raw if self.raw is not None else json.dumps(self.answer)
        return SimpleNamespace(stop_reason=self.stop, model=kwargs.get("model"),
                               content=[SimpleNamespace(type="text", text=text)])


def ai_answer(**fields: Any) -> dict[str, Any]:
    base = {"intent": "task", "confidence": 0.9, "title": "", "body": "", "note_kind": "text", "items": [],
            "people": [], "ambiguous": False, "me": False, "admin": False, "due_date": None,
            "due_time": None, "priority": "normal"}
    base.update(fields)
    return base


# --- the rules reader (pure) ---------------------------------------------------------------------------------------

PEOPLE = [reader.Person(12, "Ananya Rao"), reader.Person(13, "Ananya Gupta"), reader.Person(7, "Karan Mehta"),
          reader.Person(9, "Priya Shah")]
GROUPS = [reader.Group(31, "Design"), reader.Group(32, "Sales Team")]
OWNER_PICK = reader.Pickable("owner", PEOPLE, GROUPS)
MEMBER_PICK = reader.Pickable("member", PEOPLE[2:], GROUPS, owner_first_name="Vishal")

# (audience, text, expected): `expected` holds only what that row checks. `who` = member_ids for an owner's task.
FIXTURES: list[tuple[str, str, dict[str, Any]]] = [
    # English tasks
    ("o", "Add a task for Karan, send the invoice by Friday",
     {"intent": "task", "title": "Send the invoice", "who": [7], "date": "2026-12-25", "sure": True}),
    ("o", "urgent task for Priya Shah fix the login page",
     {"intent": "task", "title": "Fix the login page", "who": [9], "priority": "high", "sure": True}),
    ("o", "task for Ananya Rao review the deck next week",
     {"intent": "task", "who": [12], "date": "2026-12-28", "sure": True}),
    ("o", "task Karan invoice 2026-12-31", {"intent": "task", "who": [7], "date": "2026-12-31"}),
    ("o", "create a task for Karan call the client tomorrow at 4",
     {"intent": "task", "who": [7], "date": "2026-12-23", "time": "16:00"}),
    ("o", "task for Priya send the brochure on 5 Jan", {"intent": "task", "who": [9], "date": "2027-01-05"}),
    ("o", "task for Karan pay the vendor in 3 days", {"intent": "task", "who": [7], "date": "2026-12-25"}),
    ("o", "task for the Design team new banner by Dec 24", {"intent": "task", "group": 31, "date": "2026-12-24"}),
    ("o", "task for Karan and Priya website update by Monday", {"intent": "task", "who": [7, 9],
                                                                "date": "2026-12-28"}),
    ("o", "task for Karan meeting today at 10:30 am", {"intent": "task", "date": "2026-12-22", "time": "10:30"}),
    # Hinglish / Hindi tasks
    ("o", "Karan ko kaam do: client ko call karna parso",
     {"intent": "task", "title": "Client ko call karna", "who": [7], "date": "2026-12-24", "sure": True}),
    ("o", "Priya ko jaldi se task do server check karna",
     {"intent": "task", "who": [9], "priority": "high", "title": "Server check karna"}),
    ("o", "Priya ko 3 din mein presentation banane ka task", {"intent": "task", "who": [9], "date": "2026-12-25"}),
    ("o", "aaj shaam 6 baje tak Karan ko report bhejni hai task",
     {"intent": "task", "who": [7], "date": "2026-12-22", "time": "18:00"}),
    ("o", "Karan ko kal subah 9 baje tak quotation bhejna hai task",
     {"intent": "task", "who": [7], "date": "2026-12-23", "time": "09:00"}),
    ("o", "Priya ko shukravar tak stock check ka task", {"intent": "task", "who": [9], "date": "2026-12-25"}),
    ("o", "Karan ko agle hafte audit ka kaam do", {"intent": "task", "who": [7], "date": "2026-12-28"}),
    ("o", "Karan ko invoice Friday tak bhejna hai",  # no keyword: a weak task, so the AI gets the last word
     {"intent": "task", "who": [7], "date": "2026-12-25", "sure": False}),
    # two people with the same first name
    ("o", "Ananya ko report kal 4 baje tak task",
     {"intent": "task", "who": [], "candidates": [12, 13], "unresolved": "Two people are called Ananya. Pick one.",
      "sure": False}),
    ("o", "remind me to call the bank tomorrow at 5 pm",  # an owner has no personal tasks: ask who
     {"intent": "task", "unresolved": "Who is this task for?", "sure": False}),
    # notes
    ("o", "note likho: milk, eggs and bread", {"intent": "note", "kind": "text", "body": "Milk, eggs and bread"}),
    ("o", "note: wifi password is in the drawer", {"intent": "note", "body": "Wifi password is in the drawer"}),
    ("o", "make a checklist groceries: atta, dal, chawal",
     {"intent": "note", "kind": "checklist", "title": "Groceries", "items": ["Atta", "Dal", "Chawal"]}),
    ("o", "checklist for launch: logo, banner, video",
     {"intent": "note", "kind": "checklist", "items": ["Logo", "Banner", "Video"]}),
    ("m", "likh lo kal doctor appointment 11 baje", {"intent": "note", "body": "Kal doctor appointment 11 baje"}),
    ("m", "नोट लिखो कल बैंक जाना है", {"intent": "note"}),
    # messages
    ("o", "message Design team the meeting is at 4",
     {"intent": "message", "target": {"kind": "group", "id": 31}, "body": "The meeting is at 4", "sure": True}),
    ("o", "Priya ko bolo call me back", {"intent": "message", "target": {"kind": "admin", "id": 9}}),
    ("o", "send a message to Priya saying I am running late",
     {"intent": "message", "target": {"kind": "admin", "id": 9}, "body": "I am running late"}),
    ("o", "Sales Team ko message bhejo stock aa gaya",
     {"intent": "message", "target": {"kind": "group", "id": 32}, "body": "Stock aa gaya"}),
    ("o", "Design group mein bhejo logo ready hai", {"intent": "message", "target": {"kind": "group", "id": 31}}),
    ("m", "boss ko bolo main kal late aaunga",
     {"intent": "message", "target": {"kind": "admin", "id": None}, "body": "Main kal late aaunga"}),
    ("m", "Priya ko bolo lunch pe chalein", {"intent": "message", "target": {"kind": "direct", "id": 9}}),
    ("m", "tell Vishal the client called", {"intent": "message", "target": {"kind": "admin", "id": None}}),
    ("m", "message Design team review done", {"intent": "message", "target": {"kind": "group", "id": 31}}),
    # a member's tasks are always their own (L39), never a group (L18)
    ("m", "remind me on 25/12 to pay rent", {"intent": "task", "me": True, "date": "2026-12-25", "warning": None,
                                             "title": "Pay rent", "sure": True}),
    ("m", "Add a task for Karan, send the invoice by Friday",
     {"intent": "task", "me": True, "warning": "To give a task to someone else, ask {owner}."}),
    ("m", "task for the Design team new banner",
     {"intent": "task", "me": True, "group": None, "warning": "To give a task to someone else, ask {owner}."}),
    ("m", "मुझे कल दवाई लेना है टास्क", {"intent": "task", "me": True, "date": "2026-12-23"}),
    # review finding 4: "main" / "mein" after a name is the speaker's "I", kept in the body; "me" in a message too
    ("m", "bolo Vishal ko main late hoon",
     {"intent": "message", "target": {"kind": "admin", "id": None}, "body": "Main late hoon", "sure": True}),
    ("m", "Priya ko bolo mein kal nahi aaunga",
     {"intent": "message", "target": {"kind": "direct", "id": 9}, "body": "Mein kal nahi aaunga"}),
    ("o", "Priya ko bolo mujhe call kare", {"intent": "message", "target": {"kind": "admin", "id": 9},
                                            "body": "Mujhe call kare"}),
    ("o", "tell Karan to call me back", {"intent": "message", "target": {"kind": "admin", "id": 7},
                                         "body": "Call me back"}),
    ("o", "task for Karan main gate ki chabi lana", {"intent": "task", "who": [7], "title": "Main gate ki chabi lana",
                                                     "sure": True}),
    # a time or date that doesn't read, or a title of only digits, is never sure (the AI gets a look)
    ("o", "task for Karan at 25:99", {"intent": "task", "who": [7], "time": None, "unresolved": "Fill in the rest.",
                                      "sure": False}),
    ("o", "task for Karan report by 31/2", {"intent": "task", "who": [7], "date": None,
                                            "unresolved": "Fill in the rest.", "sure": False}),
    ("o", "task for Karan 4455", {"intent": "task", "who": [7], "unresolved": "Fill in the rest.", "sure": False}),
    ("o", "message Priya 4455", {"intent": "message", "target": {"kind": "admin", "id": 9}, "body": "4455",
                                 "sure": True}),  # a number is a fine message (a code, an amount)
    # nothing to go on
    ("o", "hello there", {"intent": "unknown", "unresolved": "Say if it's a task, a note or a message."}),
    ("o", "kal", {"intent": "unknown"}),
]


class RulesReaderTests(SimpleTestCase):
    def test_the_phrase_table(self) -> None:
        self.assertGreaterEqual(len(FIXTURES), 40)
        for audience, text, want in FIXTURES:
            with self.subTest(text=text, audience=audience):
                pick = OWNER_PICK if audience == "o" else MEMBER_PICK
                d = reader.read(text, today=TODAY, pick=pick)
                self.assertEqual(d.intent, want["intent"], d.body())
                task, note, msg = d.task or {}, d.note or {}, d.message or {}
                if "title" in want:
                    self.assertEqual((task or note).get("title"), want["title"], d.body())
                if "who" in want:
                    self.assertEqual(task["who"]["member_ids"], want["who"], d.body())
                if "group" in want:
                    self.assertEqual(task["who"]["group_id"], want["group"], d.body())
                if "me" in want:
                    self.assertIs(task["who"]["me"], want["me"])
                    self.assertEqual(task["who"]["member_ids"], [])
                    self.assertIsNone(task["who"]["group_id"])
                if "date" in want:
                    self.assertEqual(task["due"]["date"], want["date"], d.body())
                if "time" in want:
                    self.assertEqual(task["due"]["time"], want["time"], d.body())
                if "priority" in want:
                    self.assertEqual(task["priority"], want["priority"])
                if "kind" in want:
                    self.assertEqual(note["kind"], want["kind"])
                if "items" in want:
                    self.assertEqual(note["items"], want["items"])
                if "body" in want:
                    self.assertEqual((msg or note).get("body"), want["body"], d.body())
                if "target" in want:
                    self.assertEqual(msg["target"], want["target"], d.body())
                if "candidates" in want:
                    self.assertEqual(sorted(d.candidates), want["candidates"])
                if "unresolved" in want:
                    self.assertIn(want["unresolved"], d.unresolved)
                if "warning" in want:
                    self.assertEqual(d.warning, want["warning"])
                if want.get("sure") is True:
                    self.assertGreaterEqual(d.confidence, reader.THRESHOLD, d.body())
                if want.get("sure") is False:
                    self.assertLess(d.confidence, reader.THRESHOLD, d.body())

    def test_a_weekday_name_is_the_coming_one_and_a_past_date_is_next_year(self) -> None:
        d = reader.read("task for Karan report by Tuesday", today=TODAY, pick=OWNER_PICK)
        self.assertEqual(d.task["due"]["date"], "2026-12-29")  # today is Tuesday: the next one
        d = reader.read("task for Karan report on 3/1", today=TODAY, pick=OWNER_PICK)
        self.assertEqual(d.task["due"]["date"], "2027-01-03")

    def test_a_bad_date_is_no_date(self) -> None:
        d = reader.read("task for Karan report on 31/2", today=TODAY, pick=OWNER_PICK)
        self.assertIsNone(d.task["due"]["date"])

    def test_the_chat_screen_is_the_target_when_no_one_is_named(self) -> None:
        pick = reader.Pickable("owner", PEOPLE, GROUPS, context_target={"kind": "group", "id": 32})
        d = reader.read("message on my way", today=TODAY, pick=pick)
        self.assertEqual(d.message["target"], {"kind": "group", "id": 32})


class FromAiTests(SimpleTestCase):
    def test_the_group_and_the_admin_come_from_our_rules_never_the_model(self) -> None:
        """S9: the model never sees group names or the owner's name, so a "group" it answers is ignored; the group
        and a member's admin are what the rules matched by name on our side (review findings 2 / 10)."""
        d = reader.from_ai(ai_answer(intent="message", body="Hi", group=0), today=TODAY, pick=OWNER_PICK,
                           rules=reader.Draft())
        self.assertIsNone(d.message["target"])
        self.assertIn(reader.WHO_TO, d.unresolved)
        rules = reader.read("Vishal ko kuch bata do kal ke baare mein", today=TODAY, pick=MEMBER_PICK)
        self.assertTrue(rules.admin_hit)
        d = reader.from_ai(ai_answer(intent="message", body="Kal ke baare mein"), today=TODAY, pick=MEMBER_PICK,
                           rules=rules)
        self.assertEqual(d.message["target"], {"kind": "admin", "id": None})
        self.assertNotIn("group_id", d.body())
        self.assertNotIn("admin_hit", d.body())
        self.assertNotIn("group", ai.SCHEMA["properties"])


    def rules(self) -> reader.Draft:
        return reader.read("Karan ko invoice Friday tak bhejna hai", today=TODAY, pick=OWNER_PICK)

    def test_indexes_map_to_ids_and_bad_values_are_dropped(self) -> None:
        d = reader.from_ai(ai_answer(title="Send the invoice", people=[2, 99, -1, "3", True], due_date="2026-12-25",
                                     due_time="25:00", confidence=7), today=TODAY, pick=OWNER_PICK, rules=self.rules())
        self.assertEqual(d.task["who"]["member_ids"], [7])
        self.assertEqual(d.task["due"], {"date": "2026-12-25", "time": None})
        self.assertLessEqual(d.confidence, 0.95)

    def test_a_date_outside_the_window_or_garbage_is_no_date(self) -> None:
        for bad in ("2031-01-01", "2026-12-01", "Friday", 20261225, None):
            d = reader.from_ai(ai_answer(title="X", people=[2], due_date=bad, due_time="16:00"), today=TODAY,
                               pick=OWNER_PICK, rules=self.rules())
            self.assertEqual(d.task["due"], {"date": None, "time": None}, bad)

    def test_the_member_rule_holds_whatever_the_model_says(self) -> None:
        d = reader.from_ai(ai_answer(title="Banner", people=[0], me=False), today=TODAY, pick=MEMBER_PICK,
                           rules=reader.Draft(group_id=31))
        self.assertEqual(d.task["who"], {"member_ids": [], "group_id": None, "me": True})
        self.assertEqual(d.warning, reader.ASK_OWNER)

    def test_ambiguous_people_are_asked(self) -> None:
        d = reader.from_ai(ai_answer(title="Report", people=[0, 1], ambiguous=True), today=TODAY, pick=OWNER_PICK,
                           rules=reader.Draft())
        self.assertEqual(d.candidates, [12, 13])
        self.assertIn("Two people are called Ananya. Pick one.", d.unresolved)
        self.assertEqual(d.task["who"]["member_ids"], [])
        self.assertLess(d.confidence, reader.THRESHOLD)

    def test_unknown_keeps_the_rules_draft_low(self) -> None:
        d = reader.from_ai(ai_answer(intent="unknown"), today=TODAY, pick=OWNER_PICK, rules=self.rules())
        self.assertEqual(d.intent, "task")
        self.assertIn(reader.FILL_IN, d.unresolved)
        self.assertLessEqual(d.confidence, reader.LOW)

    def test_message_and_note_shapes(self) -> None:
        rules = reader.read("Sales Team ko bhejo on my way", today=TODAY, pick=OWNER_PICK)
        self.assertEqual(rules.group_id, 32)
        d = reader.from_ai(ai_answer(intent="message", body="On my way"), today=TODAY, pick=OWNER_PICK, rules=rules)
        self.assertEqual(d.message, {"target": {"kind": "group", "id": 32}, "body": "On my way"})
        d = reader.from_ai(ai_answer(intent="note", note_kind="checklist", title="Trip", items=["Tickets", " ", 5]),
                           today=TODAY, pick=OWNER_PICK, rules=reader.Draft())
        self.assertEqual(d.note, {"kind": "checklist", "title": "Trip", "body": "", "items": ["Tickets"]})


# --- the route ------------------------------------------------------------------------------------------------------


class _Case(TestCase):
    def setUp(self) -> None:
        cache.clear()
        patcher = mock.patch.object(ai, "client_factory", _no_network)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.c = make_company("voicecmd")  # businesses: team chat, 3000 minutes
        self.c.owner.full_name = "Vishal Shakya"
        self.c.owner.save(update_fields=["full_name"])
        self.karan = self.c.member
        self.priya = Member.objects.create(owner=self.c.owner, name="Priya Shah", email="priya@voicecmd.in")
        self.ananya1 = Member.objects.create(owner=self.c.owner, name="Ananya Rao", email="a1@voicecmd.in")
        self.ananya2 = Member.objects.create(owner=self.c.owner, name="Ananya Gupta", email="a2@voicecmd.in")
        self.design = chat_services.create_group(self.c.owner, "Design", member_ids=[self.karan.pk, self.priya.pk])
        self.api = APIClient()

    def as_owner(self) -> APIClient:
        self.api.credentials(HTTP_AUTHORIZATION=f"Token {self.c.owner_token}")
        return self.api

    def as_member(self) -> APIClient:
        self.api.credentials(HTTP_AUTHORIZATION=f"Member {self.c.member_token}")
        return self.api

    def as_device(self, token: str | None = None) -> APIClient:
        self.api.credentials(HTTP_AUTHORIZATION=f"Device {token or self.c.device_token}")
        return self.api

    def say(self, client: APIClient, text: Any, **extra: Any) -> Any:
        body = {"text": text, "lang": "en-IN"}
        body.update(extra)
        return client.post(COMMAND, body, format="json")

    def ok(self, response: Any) -> dict[str, Any]:
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        return response.json()

    def counts(self) -> dict[str, int]:
        """S10 (review finding 13): the row count of EVERY table but the two AI minutes ones (tasks, notes, their
        items / files / shares, chat lines and members, admin chat, task placements, live events, ...), so a side
        effect added later anywhere in `pickable()`, `people_for()` or the readers shows up here."""
        out = {}
        for model in apps.get_models():
            if model._meta.proxy or not model._meta.managed or model in (AiUsageEvent, AiUsageMonth):
                continue
            out[model._meta.label] = model.objects.count()
        for named in (Task, Note, ChatMessage, Message):  # the four the spec names are certainly in it
            assert named._meta.label in out
        return out

    def fake(self, **kwargs: Any) -> FakeAi:
        fake = FakeAi(**kwargs)
        patcher = mock.patch.object(ai, "client_factory", lambda: fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake


class CommandRulesTests(_Case):
    def test_a_clear_command_answers_the_rules_draft_free_and_writes_nothing(self) -> None:
        before = self.counts()
        body = self.ok(self.say(self.as_owner(), "Add a task for Karan, send the invoice by Friday"))
        self.assertEqual(body["intent"], "task")
        self.assertEqual(body["task"]["who"]["member_ids"], [self.karan.pk])
        self.assertEqual((body["used_ai"], body["seconds_charged"], body["left_s"]), (False, 0, 3000 * 60))
        self.assertEqual(set(body), {"intent", "confidence", "used_ai", "seconds_charged", "left_s", "task", "note",
                                     "message", "unresolved", "candidates", "warning"})
        self.assertEqual(self.counts(), before)  # S10
        self.assertFalse(AiUsageEvent.objects.exists())
        self.assertFalse(AiUsageMonth.objects.exists())

    def test_dates_use_the_work_time_zone_not_the_client(self) -> None:
        # 31 Dec 19:00 UTC is 1 Jan 00:30 in the work zone (India): "tomorrow" is 2 Jan.
        from z_apps.actor import Actor

        who = Actor("owner", self.c.owner, None, None, None)
        body = command.run(who, "task for Karan audit tomorrow", now=datetime(2026, 12, 31, 19, 0, tzinfo=dt_tz.utc))
        self.assertEqual(body["task"]["due"]["date"], "2027-01-02")

    def test_a_member_giving_a_task_to_someone_else_gets_their_own_task_and_the_line(self) -> None:
        body = self.ok(self.say(self.as_member(), "task for Priya send the brochure by Friday"))
        self.assertEqual(body["task"]["who"], {"member_ids": [], "group_id": None, "me": True})
        self.assertEqual(body["warning"], "To give a task to someone else, ask Vishal.")

    def test_two_people_with_one_name_are_asked(self) -> None:
        body = self.ok(self.say(self.as_owner(), "task for Ananya send the report tomorrow"))
        self.assertEqual(sorted(body["candidates"]), sorted([self.ananya1.pk, self.ananya2.pk]))
        self.assertIn("Two people are called Ananya. Pick one.", body["unresolved"])

    def test_a_member_messages_a_chat_person_and_their_admin(self) -> None:
        body = self.ok(self.say(self.as_member(), "Priya ko bolo lunch pe chalein"))
        self.assertEqual(body["message"]["target"], {"kind": "direct", "id": self.priya.pk})
        body = self.ok(self.say(self.as_member(), "message Design the review is done"))
        self.assertEqual(body["message"]["target"], {"kind": "group", "id": self.design.pk})
        body = self.ok(self.say(self.as_member(), "boss ko bolo main kal late aaunga"))
        self.assertEqual(body["message"]["target"], {"kind": "admin", "id": None})
        # Ananya shares no group with Karan: not someone Karan can message.
        body = self.ok(self.say(self.as_member(), "message Ananya Rao hello"))
        self.assertIsNone(body["message"]["target"])

    def test_the_chat_the_command_was_said_in_is_the_target(self) -> None:
        body = self.ok(self.say(self.as_owner(), "message on my way",
                                context={"screen": "chat", "conversation_id": self.design.pk}))
        self.assertEqual(body["message"]["target"], {"kind": "group", "id": self.design.pk})
        other = make_company("voicecmd2")
        theirs = chat_services.create_group(other.owner, "Theirs", member_ids=[other.member.pk])
        body = self.ok(self.say(self.as_owner(), "message on my way",
                                context={"screen": "chat", "conversation_id": theirs.pk}))
        self.assertIsNone(body["message"]["target"])  # another company's chat is never a target

    def test_a_pc_reads_as_its_member(self) -> None:
        body = self.ok(self.say(self.as_device(), "remind me tomorrow to pay rent"))
        self.assertTrue(body["task"]["who"]["me"])

    def test_a_low_read_with_ai_off_is_the_rules_draft_with_fill_in(self) -> None:
        body = self.ok(self.say(self.as_owner(), "Karan ko invoice Friday tak bhejna hai"))
        self.assertFalse(body["used_ai"])
        self.assertIn(reader.FILL_IN, body["unresolved"])
        self.assertLessEqual(body["confidence"], reader.LOW)
        self.assertFalse(AiUsageEvent.objects.exists())


class CommandValidationTests(_Case):
    def test_bad_bodies_are_400_and_never_echo_the_text(self) -> None:
        cases = [
            ({"text": ""}, "text"), ({"text": "   "}, "text"), ({"text": 42}, "text"), ({}, "text"),
            ({"text": "x" * 1001}, "text"), ({"text": PLANTED, "lang": "hindi"}, "lang"),
            ({"text": PLANTED, "lang": ["en-IN"]}, "lang"), ({"text": PLANTED, "context": "chat"}, "context"),
            ({"text": PLANTED, "context": {"conversation_id": "12"}}, "context"),
            ({"text": PLANTED, "context": {"conversation_id": True}}, "context"),
            ({"text": PLANTED, "context": {"screen": ["tasks"]}}, "context"),
        ]
        for body, field in cases:
            with self.subTest(body=str(body)[:60]):
                r = self.as_owner().post(COMMAND, body, format="json")
                self.assertEqual(r.status_code, 400, r.content)
                self.assertIn(field, r.json())
                self.assertNotIn(PLANTED, r.content.decode())
        r = self.as_owner().post(COMMAND, [PLANTED], format="json")
        self.assertEqual(r.status_code, 400)

    def test_a_pc_without_a_member_is_no_member_and_anonymous_is_401(self) -> None:
        r = self.say(self.as_device(self.c.bare_device_token), "task for Karan audit")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "no_member"))
        self.assertEqual(APIClient().post(COMMAND, {"text": "x"}, format="json").status_code, 401)

    def test_a_member_without_the_notice_gets_consent_required(self) -> None:
        _, token = make_session(self.karan, consent_version="")
        self.api.credentials(HTTP_AUTHORIZATION=f"Member {token}")
        r = self.say(self.api, "task for Karan audit")
        self.assertEqual((r.status_code, r.json()["code"]), (403, "consent_required"))

    def test_an_old_app_gets_426(self) -> None:
        from z_apps import versions
        from z_apps.models import AppVersionRule

        AppVersionRule.objects.create(app="zinwe", platform="android", min_version="1.9.0", latest_version="1.9.0")
        versions.clear_cache()
        r = self.as_member().post(COMMAND, {"text": "note milk"}, format="json",
                                  HTTP_X_ZINWE_APP="zinwe/1.8.0 (android; 80)")
        self.assertEqual((r.status_code, r.json()["code"]), (426, "update_required"))


@AI_ON
class CommandAiTests(_Case):
    LOW_TEXT = "Karan ko invoice Friday tak bhejna hai"  # rules: 0.7 (no keyword)

    def test_a_low_read_goes_to_the_ai_with_text_date_and_first_names_only(self) -> None:
        people = sorted(Member.objects.filter(owner=self.c.owner, is_active=True).values_list("name", "pk"))
        karan_i = [pk for _, pk in people].index(self.karan.pk)
        fake = self.fake(answer=ai_answer(title="Send the invoice", people=[karan_i], due_date="2026-12-25",
                                          confidence=0.9))
        before = self.counts()
        with mock.patch("z_voice.command.timezone.now",
                        return_value=datetime(2026, 12, 22, 6, 0, tzinfo=dt_tz.utc)):
            body = self.ok(self.say(self.as_owner(), self.LOW_TEXT))
        self.assertEqual(self.counts(), before)  # S10
        charged = command.ai_read_seconds(self.LOW_TEXT)  # V11: 38 characters -> the 3 s floor
        self.assertEqual(charged, 3)
        self.assertEqual((body["used_ai"], body["seconds_charged"]), (True, charged))
        self.assertEqual(body["task"]["who"]["member_ids"], [self.karan.pk])
        self.assertEqual(body["task"]["title"], "Send the invoice")
        self.assertEqual(body["left_s"], 3000 * 60 - 3)
        self.assertEqual(len(fake.calls), 1)
        call = fake.calls[0]
        self.assertEqual(call["model"], "claude-opus-5-5")
        self.assertEqual(call["max_tokens"], 4096)
        self.assertEqual(call["betas"], ["server-side-fallback-2026-07-01"])
        self.assertEqual(call["fallbacks"], "default")
        self.assertEqual(call["output_config"]["effort"], "low")
        self.assertEqual(call["output_config"]["format"], {"type": "json_schema", "schema": ai.SCHEMA})
        sent = json.loads(call["messages"][0]["content"])
        self.assertEqual(set(sent), {"command", "today", "weekday", "people"})  # S9, exactly
        self.assertEqual((sent["command"], sent["today"], sent["weekday"]), (self.LOW_TEXT, "2026-12-22", "Tuesday"))
        self.assertEqual(sent["people"][karan_i], {"i": karan_i, "first_name": "Karan"})
        self.assertTrue(all(set(p) == {"i", "first_name"} for p in sent["people"]))
        whole = json.dumps(call)
        for leak in ("@voicecmd.in", "Mehta", "Rao", "Gupta", "Voicecmd", "Shakya", "Design", "Vishal", "owner"):
            self.assertNotIn(leak, whole)  # no emails, surnames or company name
        self.assertNotIn(f'"{self.karan.pk}"', whole)
        event = AiUsageEvent.objects.get()
        self.assertEqual((event.kind, event.status, event.seconds, event.provider, event.actor_kind),
                         ("command", "ok", 3, "anthropic", "owner"))
        self.assertEqual(AiUsageMonth.objects.get().used_s, 3)

    def test_a_clear_command_never_calls_the_ai(self) -> None:
        fake = self.fake(answer=ai_answer())
        self.ok(self.say(self.as_owner(), "Add a task for Karan, send the invoice by Friday"))
        self.assertEqual(fake.calls, [])
        self.assertFalse(AiUsageEvent.objects.exists())

    def test_failures_fall_back_to_the_rules_draft_and_charge_nothing(self) -> None:
        class APITimeoutError(Exception):
            pass

        cases = [({"answer": ai_answer(), "stop": "refusal"}, "refusal"),
                 ({"answer": ai_answer(), "stop": "max_tokens"}, "max_tokens"),
                 ({"exc": APITimeoutError(PLANTED)}, "timeout"),
                 ({"raw": "not json " + PLANTED}, "bad_json"),
                 ({"raw": "[1, 2]"}, "bad_json")]
        for kwargs, code in cases:
            with self.subTest(code=code):
                AiUsageEvent.objects.all().delete()
                AiUsageMonth.objects.all().delete()
                fake = self.fake(**kwargs)
                body = self.ok(self.say(self.as_owner(), self.LOW_TEXT))
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual((body["used_ai"], body["seconds_charged"], body["left_s"]), (False, 0, 3000 * 60))
                self.assertEqual(body["intent"], "task")  # the rules draft
                self.assertEqual(body["task"]["who"]["member_ids"], [self.karan.pk])
                self.assertIn(reader.FILL_IN, body["unresolved"])
                event = AiUsageEvent.objects.get()
                self.assertEqual((event.status, event.seconds, event.error), ("failed", 0, code))
                self.assertEqual(AiUsageMonth.objects.get().used_s, 0)

    def test_no_minutes_left_is_the_rules_draft_and_a_refused_row(self) -> None:
        from z_voice import ledger

        fake = self.fake(answer=ai_answer())
        month = ledger.month_of(self.c.owner)
        AiUsageMonth.objects.create(owner=self.c.owner, month=month, used_s=3000 * 60)
        body = self.ok(self.say(self.as_owner(), self.LOW_TEXT))
        self.assertEqual(fake.calls, [])
        self.assertEqual((body["used_ai"], body["seconds_charged"], body["left_s"]), (False, 0, 0))
        self.assertIn(reader.FILL_IN, body["unresolved"])
        self.assertEqual(AiUsageEvent.objects.get().status, "refused")

    def test_the_switches_keep_the_ai_out(self) -> None:
        fake = self.fake(answer=ai_answer())
        AiVoiceSettings.objects.create(owner=self.c.owner, members_enabled=False)
        self.ok(self.say(self.as_member(), "Priya ko invoice Friday tak bhejna hai"))
        self.ok(self.say(self.as_device(), "Priya ko invoice Friday tak bhejna hai"))
        self.assertEqual(fake.calls, [])
        self.ok(self.say(self.as_owner(), self.LOW_TEXT))  # the owner's own switch is the master one
        self.assertEqual(len(fake.calls), 1)
        with override_settings(ZINWE_AI_VOICE_ENABLED=False):
            self.ok(self.say(self.as_owner(), self.LOW_TEXT))
        with override_settings(ANTHROPIC_API_KEY=""):
            self.ok(self.say(self.as_owner(), self.LOW_TEXT))
        from z_auth.models import Plan

        Plan.objects.filter(code="businesses").update(ai_voice_minutes=0)  # off on the plan
        self.ok(self.say(self.as_owner(), self.LOW_TEXT))
        self.assertEqual(len(fake.calls), 1)

    def test_a_member_ai_read_keeps_the_member_rule(self) -> None:
        fake = self.fake(answer=ai_answer(title="Invoice", people=[0], group=0))
        body = self.ok(self.say(self.as_member(), "Priya ko invoice Friday tak bhejna hai"))
        self.assertEqual(len(fake.calls), 1)
        sent = json.loads(fake.calls[0]["messages"][0]["content"])
        self.assertEqual(set(sent), {"command", "today", "weekday", "people"})  # no owner's name, no groups (S9)
        self.assertNotIn("Vishal", json.dumps(fake.calls[0]))
        self.assertEqual(sent["people"], [{"i": 0, "first_name": "Priya"}])  # chat people only
        self.assertEqual(body["task"]["who"], {"member_ids": [], "group_id": None, "me": True})
        self.assertEqual(body["warning"], "To give a task to someone else, ask Vishal.")
        event = AiUsageEvent.objects.get()
        self.assertEqual((event.actor_kind, event.member_id), ("member", self.karan.pk))

    def test_the_command_text_never_reaches_a_log(self) -> None:
        records: list[logging.LogRecord] = []

        class Grab(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler = Grab(level=logging.DEBUG)
        root = logging.getLogger()
        root.addHandler(handler)
        old = root.level
        root.setLevel(logging.DEBUG)
        try:
            self.fake(exc=RuntimeError(PLANTED))
            self.ok(self.say(self.as_owner(), "Karan ko " + PLANTED + " Friday tak"))
            self.fake(raw="{" + PLANTED)
            self.ok(self.say(self.as_owner(), "Karan ko " + PLANTED + " Friday tak"))
        finally:
            root.removeHandler(handler)
            root.setLevel(old)
        for record in records:
            self.assertNotIn("482913", record.getMessage())
        self.assertFalse(AiUsageEvent.objects.filter(error__contains="482913").exists())


@AI_ON
class CommandCountingRuleV11Tests(_Case):
    """v2.0 PLAN-02 (specs/v20.md V11, which owns the counting rule): an AI read counts min(60, max(3, the client's
    seconds, ceil(characters / 15))); the client's duration only raises it; rules-only reads stay free."""

    LOW = "Karan ko invoice Friday tak bhejna hai"

    def test_the_formula(self) -> None:
        self.assertEqual(command.ai_read_seconds("x"), 3)                        # the floor
        self.assertEqual(command.ai_read_seconds("x", 0), 3)                     # duration 0 still counts
        self.assertEqual(command.ai_read_seconds("x" * 46), 4)                   # ceil(46 / 15)
        self.assertEqual(command.ai_read_seconds("x" * 46, 9100), 10)            # the client said 9.1 s
        self.assertEqual(command.ai_read_seconds("x" * 46, 1000), 4)             # a short claim never lowers it
        self.assertEqual(command.ai_read_seconds("x" * 1000), 60)                # the cap
        self.assertEqual(command.ai_read_seconds("x", 600_000), 60)

    def charged(self, **extra: Any) -> dict[str, Any]:
        AiUsageEvent.objects.all().delete()
        AiUsageMonth.objects.all().delete()
        self.fake(answer=ai_answer(title="Send the invoice", confidence=0.9))
        return self.ok(self.say(self.as_owner(), self.LOW, **extra))

    def test_a_zero_duration_counts_the_floor_and_a_long_one_counts_more(self) -> None:
        body = self.charged(duration_ms=0)
        self.assertEqual((body["used_ai"], body["seconds_charged"]), (True, 3))
        self.assertEqual(AiUsageMonth.objects.get().used_s, 3)
        body = self.charged(duration_ms=12_400)
        self.assertEqual(body["seconds_charged"], 13)
        self.assertEqual(AiUsageEvent.objects.get().seconds, 13)
        body = self.charged(duration_ms=200_000)
        self.assertEqual(body["seconds_charged"], 60)

    def test_a_bad_duration_is_400_and_nothing_is_charged(self) -> None:
        for bad in (-1, "9", 1.5, True, 600_001):
            with self.subTest(bad=bad):
                r = self.say(self.as_owner(), self.LOW, duration_ms=bad)
                self.assertEqual(r.status_code, 400, r.content)
                self.assertIn("duration_ms", r.json())
        self.assertFalse(AiUsageEvent.objects.exists())

    def test_a_rules_read_is_free_whatever_the_duration(self) -> None:
        self.fake(answer=ai_answer())
        body = self.ok(self.say(self.as_owner(), "Add a task for Karan, send the invoice by Friday", duration_ms=9000))
        self.assertEqual((body["used_ai"], body["seconds_charged"]), (False, 0))
        self.assertFalse(AiUsageEvent.objects.exists())
