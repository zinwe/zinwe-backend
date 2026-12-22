"""
v1.9 VOICE-03 (specs/v19.md §8.3): the rules reader for `POST /api/voice/command/`.

Turns one short command (English, Hindi in Latin letters, Hinglish, a few Devanagari words) into a draft the client
opens in the add-task sheet, the note sheet or the composer. Pure: no database, no clock, no network. The view hands
it the text, today's date in the company's work time zone and the people the caller may pick (`Pickable`); it answers
a `Draft`. Rules reaching `confidence >= THRESHOLD` answer for free; below that the view may ask the AI reader
(`z_voice/ai.py`) and turn its answer into a Draft here (`from_ai`).

What the rules know:
- intent keywords: task (task, todo, kaam, assign, remind me), note (note, likh..., checklist, list), message
  (message, msg, tell, text, bolo, bata..., bhejo, kaho, ping); the earliest keyword in the text wins;
- names: the caller's pickable people (full name first, then first name; two people with the same first name are
  "unresolved" with their ids as `candidates`), groups by name, "me" / "mujhe" / "khud", and for a member the
  admin ("admin", "boss", "sir", the owner's first name);
- dates: today / aaj, tomorrow / kal, day after tomorrow / parso, weekdays (English and Hindi), "next week" /
  "agle hafte", "in 3 days" / "3 din mein", 25/12, 25 Dec, Dec 25, 2026-12-25;
- times: "at 4", "4 pm", "4:30", "4 baje", "shaam 5 baje" (1 to 7 without am/pm = afternoon, the work day);
- priority: urgent / asap / important / jaldi / zaroori -> high.

The member rule (L39, tasks §2 Q2): a member's task is always their own (`who.me = true`); naming someone else adds
the warning "To give a task to someone else, ask {owner}." and never a `group_id` (L18).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

THRESHOLD = 0.75
TEXT_MAX = 1000
TITLE_MAX = 200     # z_devices.task_service.TITLE_MAX, z_notes.services.TITLE_MAX
NOTE_BODY_MAX = 20_000
ITEMS_MAX = 200
ITEM_MAX = 500
MESSAGE_MAX = 4000  # z_chat.services.BODY_MAX
LOW = 0.4           # the confidence of a rules draft the AI couldn't finish ("Fill in the rest")

FILL_IN = "Fill in the rest."
WHO_FOR = "Who is this task for?"
WHO_TO = "Who should get this message?"
ONE_TARGET = "Pick one person or a group."
SAY_WHAT = "Say if it's a task, a note or a message."
ASK_OWNER = "To give a task to someone else, ask {owner}."

_I = re.IGNORECASE
_W = r"(?<![\w])"  # word start that also works next to Devanagari
_E = r"(?![\w])"


def _rx(body: str) -> re.Pattern[str]:
    return re.compile(_W + "(?:" + body + ")" + _E, _I)


# --- intent keywords -------------------------------------------------------------------------------------------------
# Each pattern covers the command words around the keyword too, so removing the match leaves the content.
TASK_KW = _rx(
    r"(?:(?:please|pls|kindly)\s+)?(?:(?:add|create|make|set|give|new|naya|ek)\s+)?(?:(?:a|an|the|new|ek|naya)\s+)?"
    r"(?:tasks?|to-?dos?)(?:\s+(?:to|for|ki|ka|do|de\s+do|dena|karo))?"
    r"|remind\s+me(?:\s+to)?|assign(?:\s+(?:a\s+)?task)?(?:\s+to)?|kaam(?:\s+(?:do|de\s+do|dena|diya|karo|hai))?"
    r"|काम(?:\s+दो)?|टास्क"
)
NOTE_KW = _rx(
    r"(?:(?:please|pls|kindly)\s+)?(?:(?:add|create|make|take|write|new|naya|ek)\s+)?(?:(?:a|an|the|new|ek|naya)\s+)?"
    r"(?:notes?|checklist)(?:\s+(?:karo|kar\s+lo|kar\s+do|bana\s+do|banao|likho|lo))?(?:\s+(?:of|for|about|ki|ka))?"
    r"|likh(?:o|na|\s+lo|\s+do|\s+lena|\s+ke\s+rakh\w*)?|नोट|लिख\w*"
    r"|list"
)
MSG_KW = _rx(
    r"(?:(?:please|pls|kindly)\s+)?(?:send\s+(?:a\s+)?)?(?:message|msg)(?:\s+(?:to|for|bhejo|bhej\s+do|karo|kar\s+do))?"
    r"|tell|text|ping|bolo|bol\s+do|bata\s+do|batao|bata\s+dena|bhejo|bhej\s+do|kaho|keh\s+do|kehna"
    r"|बोलो|बोल\s+दो|भेजो|भेज\s+दो|बताओ|बता\s+दो|मैसेज"
)
INTENTS = (("task", TASK_KW), ("note", NOTE_KW), ("message", MSG_KW))
CHECKLIST = _rx(r"checklist|list")

PRIORITY = _rx(r"urgent(?:ly)?|asap|important|high\s+priority|jaldi(?:\s+se)?|zaroori|jaroori|jaruri|turant"
               r"|ज़रूरी|जरूरी|जल्दी")

# A name binds as the target with these around it ("for Ananya", "Ananya ko", "Ananya ke liye", "to Ananya").
BEFORE = r"(?:(?:for|to|assign\s+to|with|message|tell|ping|text)\s+)?"
# After a person only the case words: "mein" / "main" / "me" after a name is the pronoun "I" or "me" ("Vishal ko main
# late hoon" keeps "main"; review finding 4). Groups also take "group", "team" and "in" ("Design group mein").
AFTER = r"(?:\s+(?:ko|ke\s+liye|ki|ka|ke|se|को|के\s+लिए))*"
GROUP_AFTER = r"(?:\s+(?:ko|ke\s+liye|ki|ka|ke|se|को|के\s+लिए|group|grp|team|wale|waale|mein|me|main|में))*"

# Words trimmed from the ends of a title or a body (never from its middle).
LEAD_ONLY = {"tak", "that", "ki", "saying", "about", "for", "to", "ko", "ke", "liye", "and", "aur", "by", "on", "at"}
TAIL_ONLY = {"hai", "hain", "karo", "kar", "do", "de", "dena", "tak", "se", "pehle", "by", "on", "at", "for", "to",
             "ki", "ko", "ke", "liye", "and", "aur", "please", "pls"}

# --- dates and times -------------------------------------------------------------------------------------------------
WEEKDAYS: dict[str, int] = {}
for _i, _names in enumerate((
    ("monday", "mon", "somvar", "somvaar", "somwar", "सोमवार"),
    ("tuesday", "tue", "tues", "mangalvar", "mangalwar", "mangal", "मंगलवार"),
    ("wednesday", "wed", "budhvar", "budhwar", "budh", "बुधवार"),
    ("thursday", "thu", "thur", "thurs", "guruvar", "guruwar", "brihaspativar", "गुरुवार"),
    ("friday", "fri", "shukravar", "shukrawar", "shukra", "शुक्रवार"),
    ("saturday", "sat", "shanivar", "shaniwar", "shani", "शनिवार"),
    ("sunday", "sun", "ravivar", "raviwar", "itvar", "itwar", "रविवार"),
)):
    for _n in _names:
        WEEKDAYS[_n] = _i
MONTHS: dict[str, int] = {}
for _i, _names in enumerate((
    ("january", "jan"), ("february", "feb"), ("march", "mar"), ("april", "apr"), ("may",), ("june", "jun"),
    ("july", "jul"), ("august", "aug"), ("september", "sep", "sept"), ("october", "oct"), ("november", "nov"),
    ("december", "dec"),
), start=1):
    for _n in _names:
        MONTHS[_n] = _i

_PRE = r"(?:(?:by|on|before|till|until|due|for|from|this|coming|next|agle|is)\s+)*"
_POST = r"(?:\s+(?:tak|ko|se\s+pehle|pehle|tak\s+mein|wale\s+din))?"
_WD = "|".join(sorted((re.escape(k) for k in WEEKDAYS), key=len, reverse=True))
_MON = "|".join(sorted(MONTHS, key=len, reverse=True))
DATE_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(_W + r"(\d{4})-(\d{1,2})-(\d{1,2})" + _E), "iso"),
    (re.compile(_W + _PRE + r"(\d{1,2})[/.](\d{1,2})(?:[/.](\d{2,4}))?" + _POST + _E, _I), "dmy"),
    (re.compile(_W + _PRE + r"(?:the\s+)?(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(" + _MON + r")\.?(?:\s+(\d{4}))?"
                + _POST + _E, _I), "d_mon"),
    (re.compile(_W + _PRE + r"(" + _MON + r")\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?" + _POST + _E, _I),
     "mon_d"),
    (re.compile(_W + _PRE + r"(?:in\s+(\d{1,2})\s+days?|(\d{1,2})\s+din\s+(?:mein|me|main|baad))" + _E, _I), "in_days"),
    (re.compile(_W + _PRE + r"(?:day\s+after\s+tomorrow|parso|parson|parsoon|परसों)" + _POST + _E, _I), "+2"),
    (re.compile(_W + _PRE + r"(?:tomorrow|tmrw|tmr|kal|कल)" + _POST + _E, _I), "+1"),
    (re.compile(_W + _PRE + r"(?:today|tonight|aaj|aj|abhi|आज)" + _POST + _E, _I), "+0"),
    (re.compile(_W + _PRE + r"(?:next\s+week|agle\s+(?:hafte|week|saptah)|अगले\s+हफ्ते)" + _POST + _E, _I), "week"),
    (re.compile(_W + _PRE + r"(" + _WD + r")" + _POST + _E, _I), "weekday"),
]
_PART = r"(?:(subah|savere|morning|dopahar|dopehar|afternoon|shaam|sham|evening|raat|night)\s+(?:ko\s+)?)?"
TIME_RULES: list[re.Pattern[str]] = [
    re.compile(_W + r"(?:at\s+|@\s*|by\s+)?" + _PART + r"(\d{1,2})(?::|\.)(\d{2})\s*(am|pm|a\.m\.|p\.m\.)?"
               r"(?:\s+(?:baje|बजे))?" + _E, _I),
    re.compile(_W + r"(?:at\s+|@\s*|by\s+)?" + _PART + r"(\d{1,2})()\s*(am|pm|a\.m\.|p\.m\.)" + _E, _I),
    re.compile(_W + _PART + r"(\d{1,2})()()\s*(?:baje|बजे)" + _E, _I),
    re.compile(_W + r"(?:at|@)\s*" + _PART + r"(\d{1,2})()()" + _E, _I),
]


@dataclass(frozen=True)
class Person:
    id: int
    name: str

    @property
    def first(self) -> str:
        return first_name(self.name)


@dataclass(frozen=True)
class Group:
    id: int
    name: str


@dataclass
class Pickable:
    """Who the caller may pick (§8.3): owner = the company's active members and its groups; member = their chat people
    (member-api C10) and their groups for messages, only "me" for tasks."""

    audience: str                       # "owner" | "member"
    people: list[Person] = field(default_factory=list)
    groups: list[Group] = field(default_factory=list)
    owner_first_name: str = ""          # a member's admin, matched as the `admin` target
    context_target: dict[str, Any] | None = None  # the composer the command was said in, if any


@dataclass
class Draft:
    intent: str = "unknown"
    confidence: float = 0.0
    task: dict[str, Any] | None = None
    note: dict[str, Any] | None = None
    message: dict[str, Any] | None = None
    unresolved: list[str] = field(default_factory=list)
    candidates: list[int] = field(default_factory=list)
    warning: str | None = None
    # What the rules matched on our side, kept for `from_ai` (never in the 200 body): the model is never sent group
    # names or the owner's name (S9), so a group or the admin found here carries over into the AI's draft.
    group_id: int | None = None
    admin_hit: bool = False

    def body(self) -> dict[str, Any]:
        return {"intent": self.intent, "confidence": round(self.confidence, 2), "task": self.task, "note": self.note,
                "message": self.message, "unresolved": self.unresolved, "candidates": self.candidates,
                "warning": self.warning}


def first_name(name: str) -> str:
    parts = (name or "").split()
    return parts[0] if parts else ""


def clean_text(raw: Any) -> str:
    text = re.sub(r"\s+", " ", str(raw or "")).strip()
    return "".join(ch for ch in text if ch.isprintable())[:TEXT_MAX]


# --- spans -----------------------------------------------------------------------------------------------------------


class _Text:
    """The command with spans cut out (dates, names, keywords) as the reader understands them."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.cut = [False] * len(text)
        self.bad = False  # a date or time was said but didn't read ("25:99", "31/2"): the draft can't be sure

    def free(self, start: int, end: int) -> bool:
        return not any(self.cut[start:end])

    def remove(self, start: int, end: int) -> None:
        for i in range(start, end):
            self.cut[i] = True

    def find(self, pattern: re.Pattern[str]) -> re.Match[str] | None:
        """The first match lying wholly in text not cut yet. Every start position is tried (not `finditer`'s
        non-overlapping walk): "for Karan" with "for" already cut as a keyword must still find "Karan"."""
        pos = 0
        while pos <= len(self.text):
            m = pattern.search(self.text, pos)
            if m is None:
                return None
            if m.end() > m.start() and self.free(m.start(), m.end()):
                return m
            pos = m.start() + 1
        return None

    def rest(self) -> str:
        out = "".join(" " if c else ch for ch, c in zip(self.text, self.cut))
        return re.sub(r"\s+", " ", out).strip()


def _trim(text: str) -> str:
    """Drop the command's own glue from both ends: punctuation, "that" / "ki", "for", "hai" ..."""
    words = re.split(r"\s+", re.sub(r"\s*([,;:]|-{1,2}|–)\s*", r" \1 ", text).strip())
    words = [w for w in words if w]
    def edge(w: str, lead: bool) -> bool:
        lw = w.lower().strip(".,;:!?-–\"'")
        if not lw:
            return True
        return lw in (LEAD_ONLY | {"please", "pls", "plz", "kindly", "add", "create", "make", "set", "new", "a", "an",
                                    "ek", "naya", "nayi", "called", "named", "saying"} if lead else TAIL_ONLY)
    while words and edge(words[0], True):
        words.pop(0)
    while words and edge(words[-1], False):
        words.pop()
    out = " ".join(words)
    out = re.sub(r"\s+([,;:.!?])", r"\1", out).strip(" ,;:-–")
    return out


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


# --- dates -----------------------------------------------------------------------------------------------------------


def _safe(y: int, m: int, d: int) -> date | None:
    try:
        return date(y, m, d)
    except ValueError:
        return None


def _upcoming(today: date, month: int, day: int, year: int | None) -> date | None:
    if year is not None:
        if year < 100:
            year += 2000
        return _safe(year, month, day)
    found = _safe(today.year, month, day)
    if found is not None and found < today:
        found = _safe(today.year + 1, month, day)
    return found


def find_date(t: _Text, today: date) -> date | None:
    """The first date the command names, cut out of `t`; None when it names none."""
    best: tuple[int, re.Match[str], str] | None = None
    for pattern, kind in DATE_RULES:
        m = t.find(pattern)
        if m is not None and (best is None or m.start() < best[0]):
            best = (m.start(), m, kind)
    if best is None:
        return None
    _, m, kind = best
    found: date | None = None
    if kind == "iso":
        found = _safe(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    elif kind == "dmy":
        found = _upcoming(today, int(m.group(2)), int(m.group(1)), int(m.group(3)) if m.group(3) else None)
    elif kind == "d_mon":
        found = _upcoming(today, MONTHS[m.group(2).lower()], int(m.group(1)), int(m.group(3)) if m.group(3) else None)
    elif kind == "mon_d":
        found = _upcoming(today, MONTHS[m.group(1).lower()], int(m.group(2)), int(m.group(3)) if m.group(3) else None)
    elif kind == "in_days":
        found = today + timedelta(days=int(m.group(1) or m.group(2)))
    elif kind in ("+0", "+1", "+2"):
        found = today + timedelta(days=int(kind[1]))
    elif kind == "week":
        found = today + timedelta(days=7 - today.weekday())  # next Monday
    elif kind == "weekday":
        ahead = (WEEKDAYS[m.group(1).lower()] - today.weekday()) % 7
        found = today + timedelta(days=ahead or 7)  # a weekday's name is the coming one; today is "today"
    if found is None:
        t.bad = True
        return None
    t.remove(m.start(), m.end())
    return found


def find_time(t: _Text) -> str | None:
    best: tuple[int, re.Match[str]] | None = None
    for pattern in TIME_RULES:
        m = t.find(pattern)
        if m is not None and (best is None or m.start() < best[0]):
            best = (m.start(), m)
    if best is None:
        return None
    m = best[1]
    part = (m.group(1) or "").lower()
    hour, minute = int(m.group(2)), int(m.group(3) or 0)
    ampm = (m.group(4) or "").lower().replace(".", "")
    if hour > 23 or minute > 59:
        t.bad = True
        return None
    if ampm == "pm" or part in ("dopahar", "dopehar", "afternoon", "shaam", "sham", "evening", "raat", "night"):
        if hour < 12:
            hour += 12
    elif ampm == "am" or part in ("subah", "savere", "morning"):
        if hour == 12:
            hour = 0
    elif 1 <= hour <= 7:
        hour += 12  # "at 4" in a work day is the afternoon
    if hour > 23:
        t.bad = True
        return None
    t.remove(m.start(), m.end())
    return f"{hour:02d}:{minute:02d}"


# --- names -----------------------------------------------------------------------------------------------------------


@dataclass
class _Hit:
    start: int
    end: int
    people: list[Person]
    exact: bool  # the full name (or the only person with that first name)


def _name_hits(t: _Text, people: list[Person]) -> list[_Hit]:
    """Every pickable name in the text (full names before first names), cut out with the words that bind it."""
    hits: list[_Hit] = []
    by_first: dict[str, list[Person]] = {}
    for p in people:
        if p.first:
            by_first.setdefault(p.first.lower(), []).append(p)
    fulls = sorted((p for p in people if len(p.name.split()) > 1), key=lambda p: len(p.name), reverse=True)
    for p in fulls:
        pattern = re.compile(_W + BEFORE + re.escape(p.name) + AFTER + _E, _I)
        while (m := t.find(pattern)) is not None:
            hits.append(_Hit(m.start(), m.end(), [p], True))
            t.remove(m.start(), m.end())
    for first, same in sorted(by_first.items(), key=lambda kv: len(kv[0]), reverse=True):
        pattern = re.compile(_W + BEFORE + re.escape(first) + AFTER + _E, _I)
        while (m := t.find(pattern)) is not None:
            hits.append(_Hit(m.start(), m.end(), same, len(same) == 1))
            t.remove(m.start(), m.end())
    hits.sort(key=lambda h: h.start)
    return hits


def _group_hits(t: _Text, groups: list[Group]) -> list[tuple[int, Group]]:
    out: list[tuple[int, Group]] = []
    for g in sorted(groups, key=lambda g: len(g.name), reverse=True):
        name = g.name.strip()
        if len(name) < 3:
            continue
        pattern = re.compile(_W + BEFORE + r"(?:the\s+)?" + re.escape(name) + GROUP_AFTER + _E, _I)
        m = t.find(pattern)
        if m is not None:
            out.append((m.start(), g))
            t.remove(m.start(), m.end())
    out.sort(key=lambda x: x[0])
    return out


def _count(n: int) -> str:
    return {2: "Two", 3: "Three", 4: "Four", 5: "Five"}.get(n, str(n))


# --- the reader ------------------------------------------------------------------------------------------------------


def read(raw: str, *, today: date, pick: Pickable) -> Draft:
    text = clean_text(raw)
    t = _Text(text)
    draft = Draft()
    if not text:
        draft.unresolved.append(SAY_WHAT)
        return draft

    first: tuple[int, str, re.Match[str]] | None = None
    for intent, pattern in INTENTS:
        m = pattern.search(text)
        if m is not None and (first is None or m.start() < first[0]):
            first = (m.start(), intent, m)
    explicit = first is not None
    if first is not None:
        _, draft.intent, kw = first
    else:
        kw = None

    if draft.intent == "note":
        return _note(text, t, kw, draft)

    if kw is not None:
        t.remove(kw.start(), kw.end())

    # The message body keeps its own dates and times ("the meeting is at 4"): only tasks read them.
    due_date = due_time = None
    high = False
    if draft.intent != "message":
        due_date = find_date(t, today)
        due_time = find_time(t)
        pm = t.find(PRIORITY)
        if pm is not None:
            high = True
            t.remove(pm.start(), pm.end())

    groups = _group_hits(t, pick.groups)
    hits = _name_hits(t, pick.people)
    me = None
    # "me" decides a task's person only: in a message it is the body's own word ("Priya ko bolo mujhe call kare").
    if draft.intent != "message" and (
            m := t.find(_rx(BEFORE + r"(?:me|myself|mujhe|mere\s+liye|khud|apne\s+liye|मुझे|मेरे\s+लिए)" + AFTER))):
        me = m
        t.remove(m.start(), m.end())
    admin = None
    if pick.audience == "member":
        names = [r"admin|boss|owner|manager|sir|madam|ma'am|maam"]
        if pick.owner_first_name and pick.owner_first_name.lower() not in {p.first.lower() for p in pick.people}:
            names.append(re.escape(pick.owner_first_name))
        if (m := t.find(_rx(BEFORE + r"(?:" + "|".join(names) + r")" + AFTER))):
            admin = m
            t.remove(m.start(), m.end())

    if draft.intent == "unknown":
        # No keyword: a deadline with a person reads like a task ("Ananya ko invoice Friday tak bhejna hai"), but
        # only weakly, so the AI (when on) gets the last word.
        if due_date is not None and (hits or groups):
            draft.intent = "task"
        else:
            draft.confidence = 0.2
            draft.unresolved.append(SAY_WHAT)
            return draft

    draft.group_id = groups[0][1].id if groups else None
    draft.admin_hit = admin is not None
    content = _trim(t.rest())
    score = 0.5 if explicit else 0.25
    # A task whose title is only digits or punctuation ("25: 99"), or whose date or time didn't read, is not a sure
    # draft: "Fill in the rest", below the threshold, so the AI (when on) gets a look (review finding 4).
    weak = draft.intent == "task" and (t.bad or bool(content and not re.search(r"[^\W\d_]", content)))
    if content and not weak:
        score += 0.25
    if weak:
        draft.unresolved.append(FILL_IN)

    ambiguous = [h for h in hits if not h.exact]
    for h in ambiguous:
        draft.unresolved.append(f"{_count(len(h.people))} people are called {h.people[0].first}. Pick one.")
        draft.candidates.extend(p.id for p in h.people if p.id not in draft.candidates)
    exact_ids = list(dict.fromkeys(h.people[0].id for h in hits if h.exact))

    if draft.intent == "task":
        task = {"title": _cap(content)[:TITLE_MAX],
                "who": {"member_ids": [], "group_id": None, "me": False},
                "due": {"date": due_date.isoformat() if due_date else None, "time": due_time},
                "priority": "high" if high else "normal", "note": ""}
        resolved = False
        if pick.audience == "member":
            task["who"]["me"] = True
            resolved = True
            if hits or groups or admin is not None:
                draft.warning = ASK_OWNER
            draft.unresolved = [u for u in draft.unresolved if "people are called" not in u]
            draft.candidates = []
        else:
            task["who"]["member_ids"] = exact_ids
            task["who"]["group_id"] = groups[0][1].id if groups else None
            resolved = bool(exact_ids or groups) and not ambiguous
            if not (exact_ids or groups or ambiguous):
                draft.unresolved.append(WHO_FOR)
        draft.task = task
    else:  # message
        target = None
        if pick.audience == "owner":
            people_ids = exact_ids
            if groups and not people_ids and not ambiguous:
                target = {"kind": "group", "id": groups[0][1].id}
            elif len(people_ids) == 1 and not groups and not ambiguous:
                target = {"kind": "admin", "id": people_ids[0]}
        else:
            if admin is not None and not hits and not groups:
                target = {"kind": "admin", "id": None}
            elif groups and not hits and admin is None:
                target = {"kind": "group", "id": groups[0][1].id}
            elif len(exact_ids) == 1 and not groups and not ambiguous and admin is None:
                target = {"kind": "direct", "id": exact_ids[0]}
        if target is None and not (hits or groups or admin or me) and pick.context_target is not None:
            target = dict(pick.context_target)
        resolved = target is not None
        if target is None and not ambiguous:
            draft.unresolved.append(ONE_TARGET if (len(exact_ids) + len(groups) + (admin is not None)) > 1 else WHO_TO)
        draft.message = {"target": target, "body": _cap(content)[:MESSAGE_MAX]}
    if resolved:
        score += 0.15
    if not draft.unresolved:
        score += 0.05
    else:
        score = min(score, 0.6)
    draft.confidence = round(min(score, 0.95), 2)
    return draft


def _note(text: str, t: _Text, kw: re.Match[str] | None, draft: Draft) -> Draft:
    checklist = CHECKLIST.search(text) is not None
    title, items, body = "", [], ""
    if kw is not None:
        t.remove(kw.start(), kw.end())
    if checklist and ":" in text:
        head, _, tail = text.partition(":")
        head_t = _Text(head)
        hk = NOTE_KW.search(head)
        lead = _trim(head)
        if hk is not None and hk.start() == 0:
            head_t.remove(hk.start(), hk.end())
            lead = _trim(head_t.rest())
        title = _cap(lead)[:200]
        items = _items(tail)
    else:
        rest = _trim(t.rest())
        if checklist and (rest.count(",") >= 1 or re.search(r"\s(?:and|aur)\s", rest)):
            items = _items(rest)
        else:
            checklist = False
            body = _cap(rest)[:NOTE_BODY_MAX]
    draft.note = {"kind": "checklist" if checklist else "text", "title": title,
                  "body": body, "items": items}
    has = bool(items or body)
    draft.confidence = 0.95 if has else 0.5
    if not has:
        draft.unresolved.append(FILL_IN)
    return draft


def _items(text: str) -> list[str]:
    parts = re.split(r"\s*(?:,|;|\n|\band\b|\baur\b)\s*", text, flags=_I)
    out = [_cap(_trim(p))[:ITEM_MAX] for p in parts]
    return [p for p in out if p][:ITEMS_MAX]


# --- merging the AI's answer -----------------------------------------------------------------------------------------


def low(draft: Draft) -> Draft:
    """The rules draft when the AI couldn't help: low confidence and "Fill in the rest" (§8.3: never a blocking
    error)."""
    draft.confidence = min(draft.confidence, LOW)
    if FILL_IN not in draft.unresolved:
        draft.unresolved.append(FILL_IN)
    return draft


# --- the AI's answer -------------------------------------------------------------------------------------------------

_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _ai_str(value: Any, limit: int) -> str:
    return clean_text(value)[:limit] if isinstance(value, str) else ""


def _ai_index(value: Any, size: int) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < size:
        return value
    return None


def _ai_date(value: Any, today: date) -> str | None:
    """A YYYY-MM-DD inside a sane window (yesterday .. 2 years ahead), else None: the sheet asks."""
    if not isinstance(value, str):
        return None
    try:
        found = date.fromisoformat(value.strip()[:10])
    except ValueError:
        return None
    if not today - timedelta(days=1) <= found <= today + timedelta(days=731):
        return None
    return found.isoformat()


def _ai_time(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    m = _HHMM.match(value.strip())
    return f"{int(m.group(1)):02d}:{m.group(2)}" if m else None


def from_ai(data: dict[str, Any], *, today: date, pick: Pickable, rules: Draft) -> Draft:
    """
    The AI reader's structured answer (`ai.SCHEMA`) as a Draft, checked on our side like any client input: indexes
    outside the list are dropped, dates and times must parse, text is cut to the same limits as the rules draft, and
    the member rule (L39, L18) is applied again whatever the model said. An answer of "unknown" keeps the rules draft
    (low, "Fill in the rest") when the rules had found an intent.

    Groups and the admin (S9: the model sees only first names by index): the group is the one the rules matched by
    name on our side (`rules.group_id`), never one the model names; a member's admin is the model's `admin` flag
    ("boss", "sir") or the rules' own match of the owner's first name (`rules.admin_hit`).
    """
    intent = data.get("intent") if isinstance(data.get("intent"), str) else "unknown"
    if intent not in ("task", "note", "message"):
        if rules.intent != "unknown":
            return low(rules)
        out = Draft(confidence=0.2)
        out.unresolved.append(SAY_WHAT)
        return out
    raw_conf = data.get("confidence")
    conf = float(raw_conf) if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool) else 0.5
    conf = max(0.0, min(conf, 0.95))
    draft = Draft(intent=intent)
    people_raw = data.get("people") if isinstance(data.get("people"), list) else []
    picked = [pick.people[i] for i in dict.fromkeys(_ai_index(x, len(pick.people)) for x in people_raw)
              if i is not None]
    group = next((g for g in pick.groups if g.id == rules.group_id), None) if rules.group_id is not None else None
    ambiguous = bool(data.get("ambiguous") is True and len(picked) > 1)
    admin = (data.get("admin") is True or rules.admin_hit) and pick.audience == "member"
    if ambiguous:
        firsts = {p.first for p in picked}
        name = picked[0].first if len(firsts) == 1 else "that name"
        draft.unresolved.append(f"{_count(len(picked))} people are called {name}. Pick one.")
        draft.candidates = [p.id for p in picked]

    if intent == "note":
        items = data.get("items") if isinstance(data.get("items"), list) else []
        items = [s for s in (_cap(_ai_str(x, ITEM_MAX)) for x in items) if s][:ITEMS_MAX]
        checklist = data.get("note_kind") == "checklist" and bool(items)
        body = _cap(_ai_str(data.get("body"), NOTE_BODY_MAX))
        draft.note = {"kind": "checklist" if checklist else "text", "title": _cap(_ai_str(data.get("title"), TITLE_MAX)),
                      "body": "" if checklist else body, "items": items if checklist else []}
        draft.unresolved, draft.candidates = [], []
        if not (draft.note["items"] or draft.note["body"]):
            draft.unresolved.append(FILL_IN)
    elif intent == "task":
        due = _ai_date(data.get("due_date"), today)
        task: dict[str, Any] = {
            "title": _cap(_ai_str(data.get("title"), TITLE_MAX)),
            "who": {"member_ids": [], "group_id": None, "me": False},
            "due": {"date": due, "time": _ai_time(data.get("due_time")) if due else None},
            "priority": "high" if data.get("priority") == "high" else "normal", "note": "",
        }
        if pick.audience == "member":
            task["who"]["me"] = True
            if picked or group is not None or admin:
                draft.warning = ASK_OWNER
            draft.unresolved, draft.candidates = [], []
        elif not ambiguous:
            task["who"]["member_ids"] = [p.id for p in picked]
            task["who"]["group_id"] = group.id if group is not None else None
            if not picked and group is None:
                draft.unresolved.append(WHO_FOR)
        if not task["title"]:
            draft.unresolved.append(FILL_IN)
        draft.task = task
    else:
        target = None
        if not ambiguous:
            if pick.audience == "owner":
                if group is not None and not picked:
                    target = {"kind": "group", "id": group.id}
                elif len(picked) == 1 and group is None:
                    target = {"kind": "admin", "id": picked[0].id}
            elif admin and not picked and group is None:
                target = {"kind": "admin", "id": None}
            elif group is not None and not picked and not admin:
                target = {"kind": "group", "id": group.id}
            elif len(picked) == 1 and group is None and not admin:
                target = {"kind": "direct", "id": picked[0].id}
            if target is None and not (picked or group or admin) and pick.context_target is not None:
                target = dict(pick.context_target)
            if target is None:
                many = len(picked) + (group is not None) + bool(admin) > 1
                draft.unresolved.append(ONE_TARGET if many else WHO_TO)
        draft.message = {"target": target, "body": _cap(_ai_str(data.get("body"), MESSAGE_MAX))}
        if not draft.message["body"]:
            draft.unresolved.append(FILL_IN)
    draft.confidence = round(min(conf, 0.6) if draft.unresolved else conf, 2)
    return draft
