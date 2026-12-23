"""Shared fixtures for the z_drive tests (not a test module itself). Tests never reach Google: `FakeGoogle` stands in
for `z_drive.google.GoogleClient` (same methods), and the token keys are made fresh for each run (no key in the repo)."""
from __future__ import annotations

import base64
import json
import os
import time
from contextlib import contextmanager
from typing import Any, Iterator

from django.test import override_settings

from . import google
from .google import DRIVE_FILE_SCOPE, GoogleError

CLIENT_ID = "test-client.apps.googleusercontent.com"
REDIRECT = "https://portal.test/api/drive/callback/"
PORTAL = "https://portal.test"

_K1 = base64.b64encode(os.urandom(32)).decode()
_K2 = base64.b64encode(os.urandom(32)).decode()
KEYS_ONE = f"k1:{_K1}"
KEYS_ROTATED = f"k2:{_K2},k1:{_K1}"
KEYS_ONLY_NEW = f"k2:{_K2}"

DRIVE_SETTINGS = dict(
    ZINWE_DRIVE_ENABLED=True,
    ZINWE_DRIVE_CLIENT_ID=CLIENT_ID,
    ZINWE_DRIVE_CLIENT_SECRET="test-secret",
    ZINWE_DRIVE_REDIRECT_URI=REDIRECT,
    ZINWE_DRIVE_TOKEN_KEYS=KEYS_ONE,
    ZINWE_PORTAL_URL=PORTAL,
    ZINWE_GOOGLE_PICKER_API_KEY="",
    ZINWE_GOOGLE_APP_ID="",
)


def drive_on(**extra: Any) -> override_settings:
    return override_settings(**{**DRIVE_SETTINGS, **extra})


def id_token(sub: str = "g-sub-1", email: str = "ananya@kitecrest.in", **claims: Any) -> str:
    """A Google-shaped (unsigned) id_token. `claims` override the defaults, sub and email included."""
    body = {"aud": CLIENT_ID, "iss": "https://accounts.google.com", "exp": int(time.time()) + 600,
            "email_verified": True, "sub": sub, "email": email, **claims}
    payload = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJSUzI1NiJ9.{payload}.c2ln"


class FakeGoogle:
    """In-memory Google: OAuth token endpoint, revoke, folders, files.get, about. Every call is recorded in `calls`
    (name, args) with tokens as given, so tests can check what was revoked.

    Like Google, a revoke drops the WHOLE grant of that Google account (every refresh token issued to it so far; a
    later consent issues live tokens again): a refresh with a dropped token answers `invalid_grant`. With
    `unique_refresh` on, every code swap returns a new refresh token (`<refresh_token>-<n>`), as Google does."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.sub, self.email = "g-sub-1", "ananya@kitecrest.in"
        self.scope = f"openid {DRIVE_FILE_SCOPE} https://www.googleapis.com/auth/userinfo.email"
        self.refresh_token: str | None = "1//refresh-abc"
        self.access_counter = 0
        self.code_error: GoogleError | None = None
        self.refresh_errors: list[GoogleError] = []
        self.revoke_error: GoogleError | None = None
        self.about_error: GoogleError | None = None
        self.claims: dict[str, Any] = {}
        self.files: dict[str, dict[str, Any]] = {}
        self.folder_counter = 0
        self.revoked: list[str] = []
        self.unique_refresh = False
        self.swaps = 0
        self.token_sub: dict[str, str] = {}   # refresh token -> the Google account it was issued to
        self.dead: set[str] = set()           # refresh tokens whose grant was revoked
        # Uploads (Z3b): session URL -> what the server asked for; `session_error` fails the next session open.
        self.sessions: dict[str, dict[str, Any]] = {}
        self.session_error: GoogleError | None = None
        self.session_counter = 0
        self.upload_counter = 0
        self.get_error: GoogleError | None = None
        self.trashed: list[str] = []

    def _access(self) -> str:
        self.access_counter += 1
        return f"ya29.access-{self.access_counter}"

    def exchange_code(self, code: str, verifier: str) -> dict[str, Any]:
        self.calls.append(("exchange_code", (code, verifier)))
        if self.code_error is not None:
            raise self.code_error
        body: dict[str, Any] = {"access_token": self._access(), "expires_in": 3599, "scope": self.scope,
                                "token_type": "Bearer",
                                "id_token": id_token(**{"sub": self.sub, "email": self.email, **self.claims})}
        if self.refresh_token:
            self.swaps += 1
            token = f"{self.refresh_token}-{self.swaps}" if self.unique_refresh else self.refresh_token
            self.token_sub[token] = self.sub
            self.dead.discard(token)  # a new consent: a live grant again
            body["refresh_token"] = token
        return body

    def refresh(self, refresh_token: str) -> dict[str, Any]:
        self.calls.append(("refresh", (refresh_token,)))
        if self.refresh_errors:
            raise self.refresh_errors.pop(0)
        if refresh_token in self.dead:
            raise GoogleError("invalid_grant", 400)
        return {"access_token": self._access(), "expires_in": 3599, "scope": self.scope}

    def revoke(self, token: str) -> None:
        self.calls.append(("revoke", (token,)))
        if self.revoke_error is not None:
            raise self.revoke_error
        self.revoked.append(token)
        sub = self.token_sub.get(token)
        self.dead |= {t for t, s in self.token_sub.items() if s == sub} if sub is not None else {token}

    def live(self, refresh_token: str) -> bool:
        """Would Google still refresh with this token?"""
        return refresh_token not in self.dead

    def create_folder(self, access: str, name: str, parent_id: str, app_properties: dict[str, str]) -> str:
        self.calls.append(("create_folder", (access, name, parent_id, dict(app_properties))))
        self.folder_counter += 1
        folder_id = f"folder-{self.sub}-{self.folder_counter:04d}"
        self.files[folder_id] = {"id": folder_id, "name": name, "trashed": False,
                                 "mimeType": google.FOLDER_MIME, "parents": [parent_id] if parent_id else [],
                                 "appProperties": dict(app_properties), "owner_sub": self.sub}
        return folder_id

    def get_file(self, access: str, file_id: str, fields: str = "") -> dict[str, Any]:
        self.calls.append(("get_file", (access, file_id)))
        if self.get_error is not None:
            error, self.get_error = self.get_error, None
            raise error
        found = self.files.get(file_id)
        if found is None or found.get("owner_sub") != self.sub:
            raise GoogleError("not_found", 404)
        return {k: v for k, v in found.items() if k != "owner_sub"}

    def about(self, access: str) -> dict[str, Any]:
        self.calls.append(("about", (access,)))
        if self.about_error is not None:
            error, self.about_error = self.about_error, None
            raise error
        return {"storageQuota": {"limit": "16106127360", "usage": "1000"}}

    # --- uploads (v18 §3.6) -------------------------------------------------------------------------------------

    def open_upload_session(self, access: str, metadata: dict[str, Any], size: int, mime: str,
                            origin: str = "") -> str:
        self.calls.append(("open_upload_session", (access, dict(metadata), size, mime, origin)))
        if self.session_error is not None:
            error, self.session_error = self.session_error, None
            raise error
        for parent in metadata.get("parents") or []:
            found = self.files.get(parent)
            if found is None or found.get("trashed") or found.get("owner_sub") != self.sub:
                raise GoogleError("not_found", 404)
        self.session_counter += 1
        url = (f"https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable"
               f"&upload_id=ADPycdFAKE{self.session_counter:04d}")
        self.sessions[url] = {"metadata": dict(metadata), "size": size, "mime": mime, "origin": origin,
                              "sub": self.sub}
        return url

    def complete_upload(self, session_url: str, *, size: int | None = None, sha256: str = "",
                        **override: Any) -> str:
        """What the uploader's last PUT does at Google: the file now exists in Drive. Returns its Drive id."""
        meta = self.sessions[session_url]
        self.upload_counter += 1
        file_id = f"1DriveFile{self.upload_counter:06d}abc"
        self.files[file_id] = {
            "id": file_id, "name": meta["metadata"].get("name", ""), "trashed": False, "mimeType": meta["mime"],
            "parents": list(meta["metadata"].get("parents") or []),
            "appProperties": dict(meta["metadata"].get("appProperties") or {}),
            "size": str(meta["size"] if size is None else size), "md5Checksum": "0" * 32,
            "owner_sub": meta["sub"], **({"sha256Checksum": sha256} if sha256 else {}), **override,
        }
        return file_id

    def trash_file(self, access: str, file_id: str) -> None:
        self.calls.append(("trash_file", (access, file_id)))
        found = self.files.get(file_id)
        if found is None or found.get("owner_sub") != self.sub:
            raise GoogleError("not_found", 404)
        found["trashed"] = True
        self.trashed.append(file_id)

    def find_upload(self, access: str, chat_file_id: str) -> dict[str, Any] | None:
        self.calls.append(("find_upload", (access, chat_file_id)))
        for found in self.files.values():
            if (found.get("owner_sub") == self.sub and not found.get("trashed")
                    and (found.get("appProperties") or {}).get("zinwe_file") == str(chat_file_id)):
                return {k: v for k, v in found.items() if k != "owner_sub"}
        return None

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


@contextmanager
def fake_google() -> Iterator[FakeGoogle]:
    fake = FakeGoogle()
    old = google.use_client(fake)
    try:
        yield fake
    finally:
        google.use_client(old)


# --- a test case with Drive on, Google faked and live on -----------------------------------------------------------

from urllib.parse import parse_qs, urlsplit  # noqa: E402

from django.test import TestCase  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402


class DriveCase(TestCase):
    """Drive on (fresh test keys), Google faked (`self.g`), live on for every company; company `self.c` (owner, one
    member with a PC and a phone session) and `self.other` (a second company)."""

    def setUp(self) -> None:
        from django.core.cache import cache

        from z_apps._testing import make_company
        from z_live import switch

        from . import crypto

        cache.clear()
        switch.clear_cache()
        crypto._cache.update(raw=None, keys=None)
        self._settings = override_settings(**DRIVE_SETTINGS, ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
        self._settings.enable()
        self.addCleanup(self._settings.disable)
        self._fake = fake_google()
        self.g = self._fake.__enter__()
        self.addCleanup(self._fake.__exit__, None, None, None)
        self.c = make_company("acme")
        self.other = make_company("other")
        self.owner = self.c.owner

    def api(self, token: str | None = None, kind: str = "Token") -> APIClient:
        client = APIClient()
        if token:
            client.credentials(HTTP_AUTHORIZATION=f"{kind} {token}")
        return client

    def owner_api(self) -> APIClient:
        return self.api(self.c.owner_token)

    # --- the three OAuth steps ------------------------------------------------------------------------------------

    def start(self, client: APIClient | None = None) -> dict[str, list[str]]:
        r = (client or self.owner_api()).post("/api/drive/connect/")
        assert r.status_code == 200, r.content
        return parse_qs(urlsplit(r.json()["auth_url"]).query)

    def callback(self, state: str, **params: str) -> dict[str, list[str]]:
        r = APIClient().get("/api/drive/callback/", {"state": state, "code": "4/0Abc-code", **params})
        assert r.status_code == 302, r.content
        return parse_qs(urlsplit(r["Location"]).query)

    def pending(self, client: APIClient | None = None) -> str:
        query = self.callback(self.start(client)["state"][0])
        assert "pending" in query, query
        return query["pending"][0]

    def finish(self, pending: str, client: APIClient | None = None) -> Any:
        return (client or self.owner_api()).post("/api/drive/connect/finish/", {"pending": pending}, format="json")

    def connect(self) -> dict[str, Any]:
        r = self.finish(self.pending())
        assert r.status_code == 200, r.content
        return r.json()
