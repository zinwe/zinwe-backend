"""
The speech provider interface (specs/v19.md §8.2, V10): one call, audio in, text out. The roadmap's 20-clip test can
switch the provider behind it without touching the view or the ledger.

Rules for every provider (S9): the audio is only passed on, never written, logged or kept; the transcript goes back
to the caller only; errors carry a short code, never the provider's body (which can hold the transcript).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Transcript:
    text: str
    # What the provider billed or heard, in seconds (None = it didn't say; the ledger then charges the client's
    # `X-Zinwe-Duration-Ms`).
    seconds: float | None
    # The language it heard ("hi-IN"), or "" when it didn't say.
    lang: str = ""


# The one provider error that is the caller's, not the provider's: the clip is longer than the provider takes in one
# call although the client's header said less (wave 9 finding 6). The view answers 413 `too_long`, nothing charged.
TOO_LONG = "too_long"


class ProviderError(Exception):
    """The provider failed (network, timeout, quota, a 5xx, a bad answer). 503 `ai_busy`; nothing is charged."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = (code or "error")[:24]


class Transcriber(Protocol):
    name: str

    def transcribe(self, audio: bytes, mime: str, langs: list[str]) -> Transcript: ...
