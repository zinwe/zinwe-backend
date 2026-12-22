"""
Every Google call of the Drive feature (v18 §5: plain HTTPS, no Google client library).

`client()` returns the client in use: `GoogleClient` (real, every request through the one `_http` seam, like
`z_auth/social.py`) or, in tests, `z_drive._testing.FakeGoogle` (same methods; tests never reach Google). Only fixed
Google URLs are built; a Drive id is checked against `DRIVE_ID` before it goes into a URL.

Nothing here logs a token, a code or a response body. A `GoogleError` carries a short safe `code`:
- `invalid_grant`: the token endpoint refused the refresh token or code (revoked by the owner, password reset,
  7-day test-mode expiry);
- `unauthorized` (401), `forbidden` (403, with `reason`), `not_found` (404);
- `unreachable` (timeout, network, 5xx): try again later;
- `google_error`: anything else.
"""
from __future__ import annotations

import base64
import json
import math
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from django.conf import settings

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
FILES_URL = "https://www.googleapis.com/drive/v3/files"
UPLOAD_URL = "https://www.googleapis.com/upload/drive/v3/files"
# What `done` reads back from Google (v18 §3.6): only fields of OUR file, never anything else in the Drive.
FILE_FIELDS = "id,size,md5Checksum,sha256Checksum,parents,appProperties,trashed"
ABOUT_URL = "https://www.googleapis.com/drive/v3/about"

DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
# DR1: these and nothing else. Never drive, drive.readonly or drive.metadata*.
SCOPES = ("openid", "email", DRIVE_FILE_SCOPE)
GOOGLE_ISSUERS = frozenset({"accounts.google.com", "https://accounts.google.com"})
FOLDER_MIME = "application/vnd.google-apps.folder"
DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{10,128}$")


class GoogleError(Exception):
    def __init__(self, code: str, status: int = 0, reason: str = "") -> None:
        super().__init__(f"google: {code} ({status})")
        self.code = code
        self.status = status
        self.reason = reason


@dataclass
class HttpResult:
    status: int
    body: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)  # lower-case names (the upload session's `location`)


def _timeout() -> float:
    return float(getattr(settings, "ZINWE_DRIVE_HTTP_TIMEOUT", 10))


def _http(method: str, url: str, *, form: dict[str, str] | None = None, json_body: dict[str, Any] | None = None,
          bearer: str = "", headers: dict[str, str] | None = None) -> HttpResult:
    """One HTTPS request to Google -> (status, JSON body). Raises `GoogleError("unreachable")` on a network failure or
    timeout; any HTTP status (incl. 4xx/5xx) is returned, never raised."""
    data: bytes | None = None
    request_headers = {"Accept": "application/json"}
    if form is not None:
        data = urllib.parse.urlencode(form).encode()
        request_headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif json_body is not None:
        data = json.dumps(json_body).encode()
        request_headers["Content-Type"] = "application/json; charset=UTF-8"
    if bearer:
        request_headers["Authorization"] = f"Bearer {bearer}"
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=data, method=method, headers=request_headers)
    try:
        with urllib.request.urlopen(request, timeout=_timeout()) as response:  # noqa: S310 -- fixed Google URLs only
            raw = response.read()
            status = response.status
            answer_headers = {k.lower(): v for k, v in response.headers.items()}
    except urllib.error.HTTPError as exc:
        status = exc.code
        answer_headers = {}
        try:
            raw = exc.read()
        except Exception:  # noqa: BLE001
            raw = b""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise GoogleError("unreachable") from exc
    try:
        body = json.loads(raw.decode("utf-8") or "{}") if raw else {}
    except (ValueError, UnicodeDecodeError):
        body = {}
    return HttpResult(status, body if isinstance(body, dict) else {}, answer_headers)


def _error_for(result: HttpResult) -> GoogleError:
    """A safe error for a non-2xx answer."""
    status = result.status
    body = result.body
    if status >= 500:
        return GoogleError("unreachable", status)
    error = body.get("error")
    if isinstance(error, str) and error == "invalid_grant":
        return GoogleError("invalid_grant", status)
    if status == 401:
        return GoogleError("unauthorized", status)
    if status == 404:
        return GoogleError("not_found", status)
    if status == 403:
        reason = ""
        if isinstance(error, dict):
            for item in error.get("errors") or []:
                if isinstance(item, dict) and isinstance(item.get("reason"), str):
                    reason = item["reason"][:60]
                    break
        return GoogleError("forbidden", status, reason)
    if status == 429:
        return GoogleError("unreachable", status)
    return GoogleError("google_error", status)


def jwt_claims(token: str) -> dict[str, Any]:
    """The claims of an ID token read from Google's token endpoint over TLS (OIDC Core §3.1.3.7, as social.py)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError):
        return {}
    return claims if isinstance(claims, dict) else {}


def id_token_ok(claims: dict[str, Any], client_id: str) -> bool:
    """aud = our client id, iss = Google, exp in the future, a verified email and a subject. Never raises: an odd
    claim (a non-numeric `exp`) is a refusal, so the callback answers `drive_error=google_error`, not a 500."""
    try:
        exp = float(claims.get("exp") or 0)
    except (TypeError, ValueError, OverflowError):
        return False
    if not math.isfinite(exp):
        return False
    return (
        bool(client_id)
        and claims.get("aud") == client_id
        and claims.get("iss") in GOOGLE_ISSUERS
        and exp > time.time()
        and claims.get("email_verified") in (True, "true", "True")
        and bool(str(claims.get("sub") or ""))
        and bool(str(claims.get("email") or ""))
    )


def granted_scopes(value: Any) -> set[str]:
    return set(str(value or "").split())


class GoogleClient:
    """The real client. Every method raises `GoogleError` on failure."""

    # --- OAuth ---------------------------------------------------------------------------------------------------

    def exchange_code(self, code: str, verifier: str) -> dict[str, Any]:
        """Swap the code (+ PKCE verifier, the fixed redirect URI and our secret) -> Google's token JSON."""
        result = _http("POST", TOKEN_URL, form={
            "code": code,
            "client_id": settings.ZINWE_DRIVE_CLIENT_ID,
            "client_secret": settings.ZINWE_DRIVE_CLIENT_SECRET,
            "redirect_uri": settings.ZINWE_DRIVE_REDIRECT_URI,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        })
        if result.status != 200:
            raise _error_for(result)
        return result.body

    def refresh(self, refresh_token: str) -> dict[str, Any]:
        result = _http("POST", TOKEN_URL, form={
            "client_id": settings.ZINWE_DRIVE_CLIENT_ID,
            "client_secret": settings.ZINWE_DRIVE_CLIENT_SECRET,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        })
        if result.status != 200 or not result.body.get("access_token"):
            raise _error_for(result) if result.status != 200 else GoogleError("google_error", result.status)
        return result.body

    def revoke(self, token: str) -> None:
        result = _http("POST", REVOKE_URL, form={"token": token})
        if result.status != 200:
            raise _error_for(result)

    # --- Drive ---------------------------------------------------------------------------------------------------

    def create_folder(self, access: str, name: str, parent_id: str, app_properties: dict[str, str]) -> str:
        metadata: dict[str, Any] = {"name": name, "mimeType": FOLDER_MIME, "appProperties": app_properties}
        if parent_id:
            if not DRIVE_ID.match(parent_id):
                raise GoogleError("google_error")
            metadata["parents"] = [parent_id]
        result = _http("POST", FILES_URL + "?fields=id", json_body=metadata, bearer=access)
        folder_id = str(result.body.get("id") or "")
        if result.status != 200 or not DRIVE_ID.match(folder_id):
            raise _error_for(result) if result.status != 200 else GoogleError("google_error", result.status)
        return folder_id

    def get_file(self, access: str, file_id: str, fields: str = "id,trashed,mimeType,parents,appProperties") \
            -> dict[str, Any]:
        if not DRIVE_ID.match(file_id or ""):
            raise GoogleError("not_found", 404)
        query = urllib.parse.urlencode({"fields": fields})
        result = _http("GET", f"{FILES_URL}/{file_id}?{query}", bearer=access)
        if result.status != 200:
            raise _error_for(result)
        return result.body

    def about(self, access: str) -> dict[str, Any]:
        result = _http("GET", ABOUT_URL + "?fields=storageQuota", bearer=access)
        if result.status != 200:
            raise _error_for(result)
        return result.body

    # --- uploads (v18 §3.6, Z3b) ---------------------------------------------------------------------------------

    def open_upload_session(self, access: str, metadata: dict[str, Any], size: int, mime: str,
                            origin: str = "") -> str:
        """Open a resumable upload session -> its URL (Google's `Location`). The uploader PUTs the bytes there; our
        server never carries them and never stores or logs this URL. `origin` (only from ZINWE_DRIVE_UPLOAD_ORIGINS)
        lets Google accept that page's cross-origin PUTs."""
        for parent in metadata.get("parents") or []:
            if not DRIVE_ID.match(str(parent)):
                raise GoogleError("google_error")
        headers = {"X-Upload-Content-Length": str(int(size)),
                   "X-Upload-Content-Type": mime or "application/octet-stream"}
        if origin:
            headers["Origin"] = origin
        query = urllib.parse.urlencode({"uploadType": "resumable", "fields": FILE_FIELDS})
        result = _http("POST", f"{UPLOAD_URL}?{query}", json_body=metadata, bearer=access, headers=headers)
        location = result.headers.get("location", "")
        if result.status != 200 or not location.startswith(UPLOAD_URL + "?"):
            raise _error_for(result) if result.status != 200 else GoogleError("google_error", result.status)
        return location

    def trash_file(self, access: str, file_id: str) -> None:
        """`files.update {trashed: true}` (Google keeps it in the bin 30 days). Never a delete, never a share."""
        if not DRIVE_ID.match(file_id or ""):
            raise GoogleError("not_found", 404)
        result = _http("PATCH", f"{FILES_URL}/{file_id}?fields=id,trashed", json_body={"trashed": True},
                       bearer=access)
        if result.status != 200:
            raise _error_for(result)

    def find_upload(self, access: str, chat_file_id: str) -> dict[str, Any] | None:
        """The Drive file our server opened a session for (`appProperties.zinwe_file`), or None. Used by the hourly
        reconcile job for an upload whose `done` never came. Under drive.file this only ever sees our own files."""
        safe = str(chat_file_id)
        if not re.fullmatch(r"[0-9a-f-]{36}", safe):
            return None
        query = urllib.parse.urlencode({
            "q": f"appProperties has {{ key='zinwe_file' and value='{safe}' }} and trashed = false",
            "fields": f"files({FILE_FIELDS})", "pageSize": "5", "spaces": "drive",
        })
        result = _http("GET", f"{FILES_URL}?{query}", bearer=access)
        if result.status != 200:
            raise _error_for(result)
        found = [f for f in result.body.get("files") or [] if isinstance(f, dict)]
        return found[0] if found else None


_client: dict[str, Any] = {"current": None}


def client() -> Any:
    """The client in use (the real one unless a test swapped it: `z_drive._testing.fake_google`)."""
    if _client["current"] is None:
        _client["current"] = GoogleClient()
    return _client["current"]


def use_client(new: Any) -> Any:
    """Swap the client (tests). Returns the one it replaced."""
    old = _client["current"]
    _client["current"] = new
    return old
