"""
Google Cloud Speech-to-Text v2 over REST (specs/v19.md §8.2, V10): `recognizers/_:recognize` with an OAuth2 bearer
from a service account (`google-auth`, already in requirements for FCM). Written to the v2 REST reference; it has not
met a real Google Cloud project yet: that waits for the owner's project, the Speech role and the 20-clip test.

Configuration comes from env names only (config/settings.py; the deploy's `stt` step uploads the JSON file into
`shared/`, never a repo, never read by an agent):
- `ZINWE_STT_GOOGLE_PROJECT`, `ZINWE_STT_GOOGLE_LOCATION` ("global" or a region such as "asia-south1"),
  `ZINWE_STT_GOOGLE_MODEL` (set after the 20-clip test, e.g. a Chirp model), `ZINWE_STT_GOOGLE_CREDENTIALS_FILE`.

Data handling (§8.6): the request carries the audio and the language codes only; no request logging is asked for
(v2 logs request data only when a project opts in). Errors keep the HTTP status and Google's `status` word, never
the body (it can hold the transcript).
"""
from __future__ import annotations

import base64
import re
import threading
from typing import Any

from .base import TOO_LONG, ProviderError, Transcript

SCOPE = "https://www.googleapis.com/auth/cloud-platform"
TIMEOUT_SECONDS = 15
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)s$")
# Google's INVALID_ARGUMENT words for audio over the sync recognize limit ("Audio can be of a maximum of 60 seconds.",
# "Sync input too long", "... exceeds ... duration"). Matched in memory only; the message itself is never kept.
_TOO_LONG_WORDS = re.compile(r"too long|maximum of \d+ seconds|longer than|exceed\w*\b.*\b(duration|length|seconds)"
                             r"|(duration|length)\b.*\bexceed", re.IGNORECASE)


def endpoint(project: str, location: str) -> str:
    """The v2 recognize URL: the global host for "global", the regional host otherwise."""
    host = "speech.googleapis.com" if location == "global" else f"{location}-speech.googleapis.com"
    return f"https://{host}/v2/projects/{project}/locations/{location}/recognizers/_:recognize"


def request_body(audio: bytes, langs: list[str], model: str) -> dict[str, Any]:
    return {
        "config": {
            "autoDecodingConfig": {},  # WebM / Ogg Opus: Google reads the container's own header
            "languageCodes": list(langs),
            "model": model,
            "features": {"enableAutomaticPunctuation": True},
        },
        "content": base64.b64encode(audio).decode("ascii"),
    }


def _seconds(value: Any) -> float | None:
    """A protobuf Duration in JSON ("8.400s") as seconds, None when absent or unreadable."""
    match = _DURATION.match(str(value or ""))
    return float(match.group(1)) if match else None


def parse_answer(body: Any) -> Transcript:
    """The recognize answer: every result's best alternative joined, the first language heard, the billed time."""
    if not isinstance(body, dict):
        raise ProviderError("bad_answer")
    texts: list[str] = []
    lang = ""
    for result in body.get("results") or []:
        if not isinstance(result, dict):
            continue
        alternatives = result.get("alternatives") or []
        if alternatives and isinstance(alternatives[0], dict):
            words = str(alternatives[0].get("transcript") or "").strip()
            if words:
                texts.append(words)
        if not lang and result.get("languageCode"):
            lang = str(result["languageCode"])
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    return Transcript(" ".join(texts), _seconds(metadata.get("totalBilledDuration")), _lang_case(lang))


def _lang_case(code: str) -> str:
    """Google answers "hi-in"; the API speaks "hi-IN"."""
    parts = code.split("-")
    if len(parts) == 2:
        return f"{parts[0].lower()}-{parts[1].upper()}"
    return code


class GoogleTranscriber:
    name = "google"

    def __init__(self, project: str, location: str, model: str, credentials_file: str) -> None:
        self.project, self.location, self.model = project, location or "global", model
        self.credentials_file = credentials_file
        self._credentials: Any = None
        self._lock = threading.Lock()

    def _token(self) -> str:
        from google.auth.transport.requests import Request  # type: ignore[import-not-found]
        from google.oauth2 import service_account  # type: ignore[import-not-found]

        with self._lock:
            if self._credentials is None:
                self._credentials = service_account.Credentials.from_service_account_file(
                    self.credentials_file, scopes=[SCOPE])
            if not self._credentials.valid:
                self._credentials.refresh(Request())
            return str(self._credentials.token)

    def transcribe(self, audio: bytes, mime: str, langs: list[str]) -> Transcript:
        import requests

        try:
            token = self._token()
        except Exception:  # noqa: BLE001 -- a missing / bad key file: a code, never the file's content
            raise ProviderError("auth") from None
        try:
            response = requests.post(
                endpoint(self.project, self.location), json=request_body(audio, langs, self.model),
                timeout=TIMEOUT_SECONDS,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"},
            )
        except requests.Timeout:
            raise ProviderError("deadline") from None
        except Exception as exc:  # noqa: BLE001
            raise ProviderError(type(exc).__name__.lower()) from None
        if not 200 <= response.status_code < 300:
            raise ProviderError(_error_code(response))
        try:
            body = response.json()
        except Exception:  # noqa: BLE001
            raise ProviderError("bad_answer") from None
        return parse_answer(body)


def _error_code(response: Any) -> str:
    """`http_<status>`, or Google's status word ("resource_exhausted") when the error body has one; `too_long` when an
    INVALID_ARGUMENT says the audio is over the sync limit (wave 9 finding 6)."""
    try:
        error = response.json().get("error")
        word = str(error.get("status") or "") if isinstance(error, dict) else ""
        message = str(error.get("message") or "") if isinstance(error, dict) else ""
    except Exception:  # noqa: BLE001
        word, message = "", ""
    if word.upper() == "INVALID_ARGUMENT" and _TOO_LONG_WORDS.search(message):
        return TOO_LONG
    return word.lower()[:24] if word else f"http_{response.status_code}"
