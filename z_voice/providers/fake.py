"""
A fake speech provider for tests and local runs (specs/v19.md §8.2, §13 `ZINWE_STT_PROVIDER=fake`). It never calls
anyone. Honoured only where `ZINWE_STT_FAKE_ALLOWED` is on (DEBUG or the test run), like the FCM stub.

It keeps no audio: only the number of calls and the size and type of the last clip, so tests can prove the bytes
reached it unchanged in length. `answer_next` / `fail_next` script the next calls.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

from .base import ProviderError, Transcript

DEFAULT_TEXT = "Ananya ko invoice Friday tak bhejna hai"


@dataclass
class FakeTranscriber:
    name: str = "fake"
    calls: int = 0
    last_size: int = 0
    last_mime: str = ""
    last_langs: list[str] = field(default_factory=list)
    answer_next: list[Transcript] = field(default_factory=list)
    fail_next: list[str] = field(default_factory=list)  # ProviderError codes
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def transcribe(self, audio: bytes, mime: str, langs: list[str]) -> Transcript:
        with self._lock:
            self.calls += 1
            self.last_size, self.last_mime, self.last_langs = len(audio), mime, list(langs)
            if self.fail_next:
                raise ProviderError(self.fail_next.pop(0))
            if self.answer_next:
                return self.answer_next.pop(0)
        return Transcript(DEFAULT_TEXT, None, langs[0] if langs else "")

    def reset(self) -> None:
        with self._lock:
            self.calls, self.last_size, self.last_mime = 0, 0, ""
            self.last_langs = []
            self.answer_next.clear()
            self.fail_next.clear()


FAKE = FakeTranscriber()
