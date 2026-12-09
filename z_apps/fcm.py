"""
The Firebase Cloud Messaging sender behind one small interface (BE-04, contract `core.md` §5.4).

`sender()` answers the sender to use, or None when phone push is off:
- `ZINWE_FCM_SENDER = "stub"` -> `STUB`, an in-memory sender that records each message (tests, local runs);
- `ZINWE_FCM_PROJECT_ID` + `ZINWE_FCM_SERVICE_ACCOUNT_FILE` set -> `HttpV1Sender` (the owner's Firebase project, per
  flavour; the deploy uploads the service account file, it is never in a repo and never read by an agent);
- otherwise None: `PushSettings.enabled` is false and nothing is sent (same "off until set" rule as web push).

`HttpV1Sender` posts `{"message": ...}` to `https://fcm.googleapis.com/v1/projects/<id>/messages:send` with an OAuth2
bearer from the service account (`google-auth`, imported only when the sender is first used). It is written to the
HTTP v1 spec but has not met a real Firebase project yet: that waits for the owner's credentials. Logs carry the
status and FCM's error code only, never the token or the text.
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Protocol

from django.conf import settings

logger = logging.getLogger("zinwe.apps.push")

FCM_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
TIMEOUT_SECONDS = 5
# FCM's answers that mean "this token is dead: delete the row" (core §5.4).
GONE_CODES = {"UNREGISTERED", "INVALID_ARGUMENT"}


@dataclass(frozen=True)
class SendResult:
    ok: bool
    gone: bool = False          # the token is dead: delete the PushDevice row
    status: int | None = None   # HTTP status (None when no answer)
    error: str = ""             # FCM error code or exception name, for the log


class Sender(Protocol):
    name: str

    def send(self, message: dict[str, Any]) -> SendResult: ...


@dataclass
class StubSender:
    """Records every message; `fail_next` lets a test answer the next sends with given results."""

    name: str = "stub"
    sent: list[dict[str, Any]] = field(default_factory=list)
    fail_next: list[SendResult] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def send(self, message: dict[str, Any]) -> SendResult:
        with self._lock:
            self.sent.append(message)
            if self.fail_next:
                return self.fail_next.pop(0)
        return SendResult(True, status=200)

    def clear(self) -> None:
        with self._lock:
            self.sent.clear()
            self.fail_next.clear()


STUB = StubSender()


class HttpV1Sender:
    """FCM HTTP v1 (core §5.4). One OAuth2 credential per process, refreshed by google-auth when it expires."""

    name = "fcm"

    def __init__(self, project_id: str, service_account_file: str) -> None:
        self.project_id = project_id
        self.service_account_file = service_account_file
        self._credentials: Any = None
        self._lock = threading.Lock()

    def _token(self) -> str:
        from google.auth.transport.requests import Request  # type: ignore[import-not-found]
        from google.oauth2 import service_account  # type: ignore[import-not-found]

        with self._lock:
            if self._credentials is None:
                self._credentials = service_account.Credentials.from_service_account_file(
                    self.service_account_file, scopes=[SCOPE])
            if not self._credentials.valid:
                self._credentials.refresh(Request())
            return str(self._credentials.token)

    def send(self, message: dict[str, Any]) -> SendResult:
        import requests

        try:
            token = self._token()
            response = requests.post(
                FCM_URL.format(project=self.project_id), json={"message": message}, timeout=TIMEOUT_SECONDS,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8"},
            )
        except Exception as exc:  # noqa: BLE001 -- no retry (core §5.4); logged by the caller
            return SendResult(False, error=type(exc).__name__)
        if 200 <= response.status_code < 300:
            return SendResult(True, status=response.status_code)
        return SendResult(False, gone=_gone(response), status=response.status_code, error=_error_code(response))


def _error_code(response: Any) -> str:
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        return ""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return ""
    for detail in error.get("details") or []:
        if isinstance(detail, dict) and detail.get("errorCode"):
            return str(detail["errorCode"])
    return str(error.get("status") or "")


def _gone(response: Any) -> bool:
    code = _error_code(response)
    return response.status_code == 404 or code in GONE_CODES


_http_sender: dict[tuple[str, str], HttpV1Sender] = {}


def sender() -> Sender | None:
    """The sender to use now, or None when phone push is off (core §5.1 `enabled: false`)."""
    choice = (getattr(settings, "ZINWE_FCM_SENDER", "") or "").strip().lower()
    if choice == "stub":
        return STUB
    project = (getattr(settings, "ZINWE_FCM_PROJECT_ID", "") or "").strip()
    path = (getattr(settings, "ZINWE_FCM_SERVICE_ACCOUNT_FILE", "") or "").strip()
    if choice == "off" or not (project and path):
        return None
    key = (project, path)
    if key not in _http_sender:
        _http_sender[key] = HttpV1Sender(project, path)
    return _http_sender[key]


def enabled() -> bool:
    return sender() is not None
