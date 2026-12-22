"""
Which speech provider runs (specs/v19.md §8.2, §13): `ZINWE_STT_PROVIDER` = `google` | `fake` | `off` (default `off`).

- `google`: `GoogleTranscriber`, only when project, model and the credentials file path are all set (`configured`);
  otherwise off.
- `fake`: `fake.FAKE`, only where `ZINWE_STT_FAKE_ALLOWED` is on (DEBUG or the test run); set by mistake on dev or prod
  it is ignored and logged once, so the API never answers made-up text to real people.
- anything else: off (`get()` answers None; the transcribe route answers 403 `ai_voice_off`).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

from django.conf import settings

from .base import TOO_LONG, ProviderError, Transcriber, Transcript

logger = logging.getLogger("zinwe.voice")

__all__ = ["TOO_LONG", "ProviderError", "Transcriber", "Transcript", "Status", "get", "status"]

_google: dict[tuple[str, str, str, str], Transcriber] = {}
_fake_warned: list[bool] = []


@dataclass(frozen=True)
class Status:
    """For the staff health card (§11): names and booleans only, never a key or a file's content."""

    provider: str      # "google" | "fake" | "off"
    configured: bool   # the provider can be called (google: project + credentials file path set)
    model_set: bool    # google: ZINWE_STT_GOOGLE_MODEL set (fake: always true)


def _choice() -> str:
    return (getattr(settings, "ZINWE_STT_PROVIDER", "") or "off").strip().lower()


def _google_settings() -> tuple[str, str, str, str]:
    return (
        (getattr(settings, "ZINWE_STT_GOOGLE_PROJECT", "") or "").strip(),
        (getattr(settings, "ZINWE_STT_GOOGLE_LOCATION", "") or "global").strip(),
        (getattr(settings, "ZINWE_STT_GOOGLE_MODEL", "") or "").strip(),
        (getattr(settings, "ZINWE_STT_GOOGLE_CREDENTIALS_FILE", "") or "").strip(),
    )


def status() -> Status:
    choice = _choice()
    if choice == "google":
        project, _location, model, creds = _google_settings()
        return Status("google", bool(project and creds), bool(model))
    if choice == "fake" and getattr(settings, "ZINWE_STT_FAKE_ALLOWED", False):
        return Status("fake", True, True)
    return Status("off", False, False)


def get() -> Transcriber | None:
    """The provider to call now, or None when cloud voice to text is off."""
    choice = _choice()
    if choice == "fake":
        if getattr(settings, "ZINWE_STT_FAKE_ALLOWED", False):
            from .fake import FAKE

            return FAKE
        if not _fake_warned:
            _fake_warned.append(True)
            logger.warning("ZINWE_STT_PROVIDER=fake ignored: only for DEBUG or the test run; cloud voice is off")
        return None
    if choice == "google":
        key = _google_settings()
        project, location, model, creds = key
        if not (project and model and creds):
            return None
        if key not in _google:
            from .google import GoogleTranscriber

            _google[key] = GoogleTranscriber(project, location, model, creds)
        return _google[key]
    return None
