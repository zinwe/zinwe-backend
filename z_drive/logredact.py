"""
The logging redaction of v18 §3.4: Google tokens, OAuth codes and upload session ids never reach a log.

These patterns are replaced with `[redacted]` (the key in front of a value is kept, so the line still reads):
- access tokens `ya29.…`, refresh tokens `1//…`;
- `upload_id=…` (a Drive resumable session URL is a bearer credential);
- `?code=…` / `&code=…` (the OAuth code in the callback URL, e.g. uvicorn's access log line);
- `"access_token": "…"`, `"refresh_token": "…"`, `"id_token": "…"` (a Google JSON body);
- `?pending=…` / `&pending=…` (the parked grant id of the finish screen; not in the spec list, same reason).

A record is never dropped: only the matching text changes. Strings inside `args` are redacted one by one, so a
formatter that reads the args tuple (uvicorn's access formatter) keeps working. Exception text is formatted and
redacted at once (a Google error can quote a URL).

`install()` (from `ZDriveConfig.ready`) wraps the log record factory, so every logger and every handler is covered,
also the ones configured after Django starts, and puts `RedactFilter` on the root logger (`settings.LOGGING` names it
there too, and on the console and error handlers).
"""
from __future__ import annotations

import logging
import re
from typing import Any

REDACTED = "[redacted]"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"ya29\.[\w.-]+"), REDACTED),
    (re.compile(r"1//[\w.-]+"), REDACTED),
    (re.compile(r"(upload_id=)[^&\s\"]+"), r"\g<1>" + REDACTED),
    (re.compile(r"([?&]code=)[^&\s\"]+"), r"\g<1>" + REDACTED),
    (re.compile(r"(\"(?:access|refresh|id)_token\"\s*:\s*\")[^\"]+(\")"), r"\g<1>" + REDACTED + r"\g<2>"),
    (re.compile(r"([?&]pending=)[^&\s\"]+"), r"\g<1>" + REDACTED),
)


def redact(text: str) -> str:
    """`text` with every secret pattern replaced (unchanged when nothing matches)."""
    if not text:
        return text
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, (bytes, bytearray)):
        try:
            text = bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            return value
        cleaned = redact(text)
        return value if cleaned == text else cleaned.encode("utf-8")
    return value


def redact_record(record: logging.LogRecord) -> logging.LogRecord:
    """Redact one record in place (message, args, exception and stack text). Never raises, never drops it."""
    try:
        if getattr(record, "_zinwe_redacted", False):
            return record
        if isinstance(record.msg, str):
            record.msg = redact(record.msg)
        args = record.args
        if isinstance(args, tuple):
            record.args = tuple(_redact_value(a) for a in args)
        elif isinstance(args, dict):
            record.args = {k: _redact_value(v) for k, v in args.items()}
        if record.exc_info and not record.exc_text:
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        record._zinwe_redacted = True  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 -- logging must never break because of the redaction
        pass
    return record


class RedactFilter(logging.Filter):
    """The root logger's filter (v18 §3.4). Changes the record, never refuses it."""

    def filter(self, record: logging.LogRecord) -> bool:
        redact_record(record)
        return True


_installed = {"factory": False}


def install() -> None:
    """Redact every record as it is made, and put the filter on the root logger. Safe to call more than once."""
    root = logging.getLogger()
    if not any(isinstance(f, RedactFilter) for f in root.filters):
        root.addFilter(RedactFilter())
    if _installed["factory"]:
        return
    previous = logging.getLogRecordFactory()

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        return redact_record(previous(*args, **kwargs))

    factory._zinwe_redact = True  # type: ignore[attr-defined]
    if not getattr(previous, "_zinwe_redact", False):
        logging.setLogRecordFactory(factory)
    _installed["factory"] = True
