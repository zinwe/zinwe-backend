"""
Upload rules (FILE-02, v18 §3.5): where a new file goes, per company.

`mode` (`pc` keep on the PC · `drive` send to Google Drive · `ask` each time) plus up to 10 rows
`{"kinds": [...] (empty = any), "over_mb": int 1-100000 | null, "then": "pc"|"drive"|"ask"}`; the first matching row
wins, else the mode. Defaults: mode `drive`, videos over 100 MB stay on the PC (owner Q5).

`decide()` is the server's answer for one file (clients keep a copy for the ask sheet; the server wins):
1. Drive not connected -> `pc` (reason `no_drive`).
2. DR7, privacy: a direct chat, a `private` personal task, or a new personal task (D3: new ones are private) -> `pc`
   (reasons `direct_chat`, `private_task`); v1.9 (DECISIONS L69(a)): a note the owner can't read (reason
   `private_note`). These never reach Drive, whatever the rules say.
3. The first row whose kinds hold the file's kind (or are empty) and whose `over_mb` is null or below the size
   (`size > over_mb * 1048576`: exactly 100 MB stays on the mode's side) -> its `then`; no match -> `mode`
   (reason `rule_pc` when that is `pc`).
4. A voice note (L34, owner Q23): `ask` -> `drive` (no ask sheet for a voice note).
5. A caller that can't hold the file (a phone, member web, the owner without a browser id): `ask` -> `drive`; `pc` ->
   refused (`store` None: 403 `files_need_pc` with the reason).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.db import transaction

from .models import KINDS, MAX_RULES, MODES, DriveRules, default_rules

MB = 1048576
OVER_MB_MAX = 100000
DEFAULT_MODE = "drive"
TARGET_KINDS = ("group", "direct", "admin", "task", "new_task", "note")  # note: v1.9 BD5b
NEVER_DRIVE = ["direct", "private_task", "private_note"]  # private_note: v1.9 BD5b (L69(a))

# 403 files_need_pc reasons (v18 §3.6) and their words.
REASON_NO_DRIVE = "no_drive"
REASON_RULE_PC = "rule_pc"
REASON_DIRECT = "direct_chat"
REASON_PRIVATE = "private_task"
REASON_PRIVATE_NOTE = "private_note"  # v1.9 BD5b (L69(a))
KIND_WORDS = {"image": "Pictures", "video": "Videos", "audio": "Sound files", "document": "Documents", "file": "Files"}
REASON_TEXT = {
    REASON_NO_DRIVE: "Add files from the Zinwe app on your PC.",
    REASON_RULE_PC: "{kind} over {n} MB are sent from a PC.",
    REASON_DIRECT: "Files in a direct chat are sent from the Zinwe app on your PC.",
    REASON_PRIVATE: "Files on a private task stay on your PC.",
    REASON_PRIVATE_NOTE: "Files on a private note stay on your PC.",
}
CHOICE_REQUIRED = "Choose where this file goes."
TOO_MANY = f"Up to {MAX_RULES} rules."


@dataclass(frozen=True)
class Rules:
    mode: str
    rules: tuple[dict[str, Any], ...]
    version: int

    def json(self) -> dict[str, Any]:
        return {"mode": self.mode, "version": self.version, "rules": [dict(r) for r in self.rules]}


def defaults() -> Rules:
    return Rules(DEFAULT_MODE, tuple(default_rules()), 1)


def rules_for(owner_id: int) -> Rules:
    """The company's rules (the defaults when it never saved any; nothing is written by a read)."""
    row = DriveRules.objects.filter(owner_id=owner_id).first()
    if row is None:
        return defaults()
    return Rules(row.mode if row.mode in MODES else DEFAULT_MODE, tuple(_clean_rows(row.rules)), row.version)


def _clean_rows(rows: Any) -> list[dict[str, Any]]:
    """Stored rows as clean dicts (a damaged row is skipped, never trusted)."""
    out = []
    for row in rows if isinstance(rows, list) else []:
        try:
            out.append(_row(row, 0, {}))
        except _Bad:
            continue
    return out[:MAX_RULES]


# --- validation (PUT /api/drive/rules/) ------------------------------------------------------------------------------


class RulesInvalid(Exception):
    def __init__(self, errors: dict[str, list[str]]) -> None:
        super().__init__("invalid rules")
        self.errors = errors


class _Bad(Exception):
    pass


def _row(row: Any, i: int, errors: dict[str, list[str]]) -> dict[str, Any]:
    where = f"rules[{i}]"
    if not isinstance(row, dict):
        errors[where] = ["Each rule is an object with kinds, over_mb and then."]
        raise _Bad
    kinds = row.get("kinds", [])
    bad = False
    if not isinstance(kinds, list) or any(not isinstance(k, str) or k not in KINDS for k in kinds):
        errors[f"{where}.kinds"] = [f"Kinds are any of: {', '.join(KINDS)} (empty = any file)."]
        bad = True
    over = row.get("over_mb")
    if over is not None and (isinstance(over, bool) or not isinstance(over, int) or not 1 <= over <= OVER_MB_MAX):
        errors[f"{where}.over_mb"] = [f"A size in MB from 1 to {OVER_MB_MAX}, or null for any size."]
        bad = True
    then = row.get("then")
    if then not in MODES:
        errors[f"{where}.then"] = ["Choose pc, drive or ask."]
        bad = True
    if bad:
        raise _Bad
    return {"kinds": list(dict.fromkeys(kinds)), "over_mb": over, "then": then}


def validate(data: Any) -> tuple[str, list[dict[str, Any]]]:
    """`{mode, rules}` -> (mode, clean rows), or `RulesInvalid` with errors per field (`mode`, `rules`,
    `rules[2].then` …)."""
    errors: dict[str, list[str]] = {}
    if not isinstance(data, dict):
        raise RulesInvalid({"non_field_errors": ["Send {mode, rules}."]})
    mode = data.get("mode")
    if mode not in MODES:
        errors["mode"] = ["Choose pc, drive or ask."]
    raw = data.get("rules", [])
    rows: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        errors["rules"] = ["A list of rules."]
    elif len(raw) > MAX_RULES:
        errors["rules"] = [TOO_MANY]
    else:
        for i, row in enumerate(raw):
            try:
                rows.append(_row(row, i, errors))
            except _Bad:
                continue
    if errors:
        raise RulesInvalid(errors)
    return str(mode), rows


def save(owner: Any, by: Any, data: Any) -> Rules:
    """Store the company's rules; `version` +1 and `drive.changed` only when something changed."""
    from . import events

    mode, rows = validate(data)
    with transaction.atomic():
        row, _ = DriveRules.objects.select_for_update().get_or_create(owner=owner)
        if row.mode != mode or _clean_rows(row.rules) != rows:
            row.mode, row.rules, row.version, row.updated_by = mode, rows, row.version + 1, by
            row.save()
            events.drive_changed(owner.pk)
    return rules_for(owner.pk)


# --- decide() --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """Where a file is registered to go. `private` = a `private` personal task (resolved by the caller from the task
    row), or (v1.9) a note the owner can't read; `personal` = a `new_task` the sheet is making as a personal task (D3:
    new personal tasks are private)."""

    kind: str
    id: int | None = None
    personal: bool | None = None
    private: bool = False

    def is_direct(self) -> bool:
        return self.kind == "direct"

    def is_private_task(self) -> bool:
        return (self.kind == "task" and self.private) or (self.kind == "new_task" and bool(self.personal))

    def is_private_note(self) -> bool:
        return self.kind == "note" and self.private


@dataclass(frozen=True)
class Decision:
    """`store`: "pc" | "drive" | "ask", or None = refused for this caller (403 `files_need_pc` + `reason`)."""

    store: str | None
    reason: str = ""
    kind: str = ""
    over_mb: int | None = None

    @property
    def refused(self) -> bool:
        return self.store is None

    def refusal(self) -> dict[str, Any]:
        """The 403 body (v18 §3.6)."""
        text = REASON_TEXT.get(self.reason, REASON_TEXT[REASON_NO_DRIVE])
        if self.reason == REASON_RULE_PC:
            if self.over_mb is None:
                text = "{kind} are sent from a PC."
            text = text.format(kind=KIND_WORDS.get(self.kind, "Files"), n=self.over_mb)
        return {"code": "files_need_pc", "reason": self.reason, "detail": text}


def _first_rule(rules: Rules, kind: str, size: int) -> dict[str, Any] | None:
    for row in rules.rules:
        kinds = row.get("kinds") or []
        over = row.get("over_mb")
        if kinds and kind not in kinds:
            continue
        if over is not None and not size > over * MB:
            continue
        return row
    return None


def decide_with(*, connected: bool, rules: Rules, kind: str, size: int, target: Target | None, can_hold: bool,
                voice_note: bool = False) -> Decision:
    """The pure decision (no database): see the module docstring for the order."""
    if not connected:
        store, reason, row = "pc", REASON_NO_DRIVE, None
    elif target is not None and target.is_direct():
        store, reason, row = "pc", REASON_DIRECT, None
    elif target is not None and target.is_private_task():
        store, reason, row = "pc", REASON_PRIVATE, None
    elif target is not None and target.is_private_note():
        store, reason, row = "pc", REASON_PRIVATE_NOTE, None
    else:
        row = _first_rule(rules, kind, int(size))
        store = row["then"] if row is not None else rules.mode
        reason = REASON_RULE_PC if store == "pc" else ""
    if voice_note and store == "ask":
        store = "drive"
    if not can_hold:
        if store == "ask":
            store = "drive"
        elif store == "pc":
            over = row.get("over_mb") if row is not None else None
            return Decision(None, reason, kind, over)
    return Decision(store, "" if store != "pc" else reason, kind)


def decide(owner: Any, kind: str, size: int, target: Target | None, can_hold: bool, voice_note: bool = False) \
        -> Decision:
    """The decision for one file of this company (reads the connection state and the rules)."""
    from .status import is_connected

    owner_id = getattr(owner, "pk", owner)
    return decide_with(connected=is_connected(owner_id), rules=rules_for(owner_id), kind=kind, size=size,
                       target=target, can_hold=can_hold, voice_note=voice_note)


def apply_choice(decision: Decision, store_choice: str | None) -> str:
    """The store to use: an `ask` answer needs the caller's `store_choice` ("drive" / "pc"), else
    `ChoiceRequired`. Any other answer ignores the choice (the server's answer wins)."""
    if decision.store != "ask":
        return str(decision.store)
    if store_choice not in ("drive", "pc"):
        raise ChoiceRequired()
    return str(store_choice)


class ChoiceRequired(Exception):
    """400 `{"code": "store_choice_required", "choices": ["drive", "pc"], "detail": "Choose where this file goes."}`"""

    def body(self) -> dict[str, Any]:
        return {"code": "store_choice_required", "choices": ["drive", "pc"], "detail": CHOICE_REQUIRED}
