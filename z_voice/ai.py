"""
v1.9 VOICE-03 (specs/v19.md §8.3, V12, Q19): the AI reader for `POST /api/voice/command/`, used only when the rules
reader (`reader.py`) stays below its threshold, AI voice is on and minutes are left.

What goes to the model (S9): the command's text, today's date and weekday in the company's work time zone, and the
people and groups the caller may pick as opaque indexes (`[{"i": 0, "first_name": "Ananya"}]`,
`[{"i": 0, "name": "Design"}]`). Never an id, an email, a phone number or any other field. The model answers indexes;
`reader.from_ai` maps them back to ids on our side and applies the member rule again.

The call: Anthropic Messages API through the `anthropic` SDK with `ANTHROPIC_API_KEY` from the environment
(`config/settings.py`), model `ZINWE_VOICE_MODEL` (default `claude-opus-5-5`), structured outputs
(`output_config.format` = SCHEMA) at `effort: "low"`, server-side refusal fallback on (`fallbacks: "default"`, beta
`server-side-fallback-2026-07-01`), `max_tokens` 4096 (thinking counts toward it), SDK timeout 15 s, `max_retries` 1.
`stop_reason` is checked before the content is read: `refusal` or `max_tokens` is a failure, as is any exception or
an answer that doesn't parse. A failure is an `AiFailed` with a short code (never the model's text), and the view
answers the rules draft ("Fill in the rest"), charging nothing.

Tests never reach the network: they swap `client_factory` for a fake (see `z_voice/test_command.py`).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable

from django.conf import settings
from django.views.decorators.debug import sensitive_variables

from .reader import Pickable

BETA = "server-side-fallback-2026-07-01"
MAX_TOKENS = 4096
TIMEOUT_S = 15.0
MAX_RETRIES = 1
PROVIDER = "anthropic"

SYSTEM = (
    "You turn one short spoken command from a team work app into a draft. The command may be English, Hindi written "
    "in Latin letters, Hinglish or Hindi in Devanagari. Decide whether it asks for a task, a note or a chat message; "
    "if it is none of these, answer intent \"unknown\".\n"
    "- people and groups are the only ones the speaker may pick. Answer their index numbers (\"i\"), never names. If "
    "a name in the command matches more than one person, list every matching index in people and set "
    "ambiguous to true. If the command names someone who is not in the list, leave them out.\n"
    "- me is true when the speaker means themselves (\"me\", \"mujhe\", \"khud\", \"remind me\").\n"
    "- admin is true when a message is for the speaker's boss or admin.\n"
    "- Dates: today's date and weekday are given. Answer due_date as YYYY-MM-DD (a weekday name means the next one "
    "after today; \"kal\" means tomorrow, \"parso\" the day after) or null; due_time as HH:MM in 24 hours or null.\n"
    "- title: the task's short title in the speaker's own words, without the names, dates and command words. "
    "body: a message's or a note's text. items: a checklist's lines. Keep the speaker's language.\n"
    "- priority is high only when the command says urgent, important, jaldi, zaroori or similar.\n"
    "- confidence: 0 to 1, how sure you are of the whole draft."
)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["task", "note", "message", "unknown"]},
        "confidence": {"type": "number"},
        "title": {"type": "string"},
        "body": {"type": "string"},
        "note_kind": {"type": "string", "enum": ["text", "checklist"]},
        "items": {"type": "array", "items": {"type": "string"}},
        "people": {"type": "array", "items": {"type": "integer"}},
        "ambiguous": {"type": "boolean"},
        "group": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
        "me": {"type": "boolean"},
        "admin": {"type": "boolean"},
        "due_date": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "due_time": {"anyOf": [{"type": "string"}, {"type": "null"}]},
        "priority": {"type": "string", "enum": ["normal", "high"]},
    },
    "required": ["intent", "confidence", "title", "body", "note_kind", "items", "people", "ambiguous", "group", "me",
                 "admin", "due_date", "due_time", "priority"],
    "additionalProperties": False,
}


class AiFailed(Exception):
    """The AI couldn't read the command: `code` is a short machine word for the usage row (never model text)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code[:24]


def _default_client() -> Any:
    import anthropic

    return anthropic.Anthropic(api_key=settings.ANTHROPIC_API_KEY, timeout=TIMEOUT_S, max_retries=MAX_RETRIES)


# Swapped by the tests for a fake; nothing else sets it.
client_factory: Callable[[], Any] = _default_client


def configured() -> bool:
    """A key is set on this server (the model name always has its default)."""
    return bool(getattr(settings, "ANTHROPIC_API_KEY", ""))


def model() -> str:
    return getattr(settings, "ZINWE_VOICE_MODEL", "") or "claude-opus-5-5"


WEEKDAY = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def prompt(text: str, today: date, pick: Pickable) -> dict[str, Any]:
    """The whole user message, and nothing more (S9): text, date, weekday, first names and group names by index.
    A member's task is always their own (L39): `reader.from_ai` applies that rule to whatever the model answers."""
    body: dict[str, Any] = {
        "command": text,
        "today": today.isoformat(),
        "weekday": WEEKDAY[today.weekday()],
        "speaker": "the company owner" if pick.audience == "owner" else "a team member",
        "people": [{"i": i, "first_name": p.first} for i, p in enumerate(pick.people)],
        "groups": [{"i": i, "name": g.name} for i, g in enumerate(pick.groups)],
    }
    if pick.audience == "member":
        body["admin_first_name"] = pick.owner_first_name
    return body


@dataclass(frozen=True)
class AiAnswer:
    data: dict[str, Any]
    model: str


@sensitive_variables("text", "message", "response", "raw")
def read(text: str, today: date, pick: Pickable) -> AiAnswer:
    """One model call; AiFailed on any failure (refusal, cut off, timeout, network, bad JSON)."""
    message = prompt(text, today, pick)
    try:
        client = client_factory()
        response = client.beta.messages.create(
            model=model(),
            max_tokens=MAX_TOKENS,
            betas=[BETA],
            fallbacks="default",
            output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
            system=SYSTEM,
            messages=[{"role": "user", "content": json.dumps(message, ensure_ascii=False)}],
        )
    except Exception as exc:  # noqa: BLE001 -- the caller answers the rules draft
        raise AiFailed(_error_code(exc)) from None
    stop = getattr(response, "stop_reason", None)
    if stop == "refusal":
        raise AiFailed("refusal")
    if stop == "max_tokens":
        raise AiFailed("max_tokens")
    try:
        raw = "".join(getattr(b, "text", "") for b in (response.content or []) if getattr(b, "type", "") == "text")
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise AiFailed("bad_json") from None
    if not isinstance(data, dict):
        raise AiFailed("bad_json")
    return AiAnswer(data, str(getattr(response, "model", "") or model()))


def _error_code(exc: Exception) -> str:
    """A short word for the staff health card: the SDK's error class, never its message."""
    name = type(exc).__name__
    words = {"APITimeoutError": "timeout", "APIConnectionError": "connection", "RateLimitError": "rate_limited",
             "AuthenticationError": "auth", "PermissionDeniedError": "auth", "InternalServerError": "server",
             "OverloadedError": "overloaded", "BadRequestError": "bad_request"}
    return words.get(name, name.lower()[:24])
