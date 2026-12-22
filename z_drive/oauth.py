"""
Connect Google Drive (FILE-01, v18 §3.3, DR1/DR2; item Z2a). Server-side code flow with PKCE (S256), a single-use
`state`, and a FINISH step the owner taps.

1. `start(owner)`: a `DriveGrant` with the SHA-256 of a random `state` (32 bytes) and the encrypted PKCE verifier ->
   Google's consent URL (scopes `openid email drive.file` only, `include_granted_scopes=false`, offline + consent).
2. `callback(params)` (Google redirects the browser here; no cookie is read, the `state` is the proof): consume the
   state with a conditional UPDATE (single use, 10 min), swap the code, check the grant (drive.file granted, a refresh
   token, the ID token's aud / iss / exp / verified email), park it encrypted under a random pending id (hashed,
   10 min) -> the redirect to the Storage page's finish screen. Any failure -> `?drive_error=<code>`; a grant we refuse
   is revoked at Google.
3. `finish(owner, pending)`: only the owner who STARTED the flow can finish it (else 403 `not_your_pending` and the
   parked grant is revoked at once, unless its Google account is connected; see below). This stops the "attacker
   starts a connect in their own account and sends the Google link to a victim" attack: the victim's browser holds
   the pending id but not the attacker's token.
4. `disconnect(owner)`: under the row lock, read and wipe both token blobs (keep the Google account id, the folder
   ids and the rules), commit, then revoke the token read under the lock at Google (a failure is logged; the
   disconnect stands).

Google's revoke drops the WHOLE user+client grant, not one token. So a token is never revoked while its Google
account still backs a live link (`tokens.revoke_unless_in_use`): a same-account reconnect, an abandoned or refused
grant of an account that is connected, or a disconnect while another company uses the same Google account only wipe
the token on our side.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import secrets
from datetime import timedelta
from typing import Any, Mapping
from urllib.parse import quote, urlencode

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from . import crypto, events, folders
from .config import PENDING_EXPIRED, NOT_YOUR_PENDING, DriveRefused, portal_url, require_enabled, drive_enabled
from .google import AUTH_URL, DRIVE_FILE_SCOPE, SCOPES, GoogleError, client, granted_scopes, id_token_ok, jwt_claims
from .models import DriveConnection, DriveGrant, DriveRules
from .tokens import revoke_unless_in_use, wipe_grant

logger = logging.getLogger("zinwe.drive")

STATE_TTL = timedelta(minutes=10)
PENDING_TTL = timedelta(minutes=10)
STORAGE_PATH = "/app/storage"
CALLBACK_ERRORS = ("denied", "expired", "scope_missing", "no_refresh", "google_error", "off")


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


# --- 1 · start --------------------------------------------------------------------------------------------------------


def start(owner: Any) -> dict[str, Any]:
    require_enabled()
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)  # 86 chars of [A-Za-z0-9_-] (RFC 7636: 43-128)
    with transaction.atomic():
        grant = DriveGrant.objects.create(owner=owner, state_hash=_hash(state))
        grant.verifier_enc = crypto.encrypt(verifier, crypto.grant_aad(grant.pk, "verifier"))
        grant.save(update_fields=["verifier_enc"])
    conn = DriveConnection.objects.filter(owner=owner).first()
    hint = (conn.google_email if conn is not None and conn.google_email else owner.email) or ""
    params = {
        "client_id": settings.ZINWE_DRIVE_CLIENT_ID,
        "redirect_uri": settings.ZINWE_DRIVE_REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "false",
        "login_hint": hint,
        "state": state,
        "code_challenge": _challenge(verifier),
        "code_challenge_method": "S256",
    }
    return {"auth_url": f"{AUTH_URL}?{urlencode(params, quote_via=quote)}", "expires_in": int(STATE_TTL.total_seconds())}


# --- 2 · callback ---------------------------------------------------------------------------------------------------


def error_url(code: str) -> str:
    return portal_url(f"{STORAGE_PATH}?{urlencode({'drive_error': code})}")


def finish_url(pending: str) -> str:
    return portal_url(f"{STORAGE_PATH}?{urlencode({'drive': 'finish', 'pending': pending})}")


def _refuse_tokens(tokens: Mapping[str, Any], sub: str, why: str) -> None:
    """A grant we won't keep: revoke what Google gave (the refresh token revokes the whole grant), unless that
    Google account is still connected (then revoking would kill the live connection too: we only drop it)."""
    token = str(tokens.get("refresh_token") or tokens.get("access_token") or "")
    revoke_unless_in_use(token, sub, why)


def callback(params: Mapping[str, str]) -> str:
    """Google's redirect -> where the browser goes next (always the Storage page; never a `next` parameter)."""
    if not drive_enabled():
        return error_url("off")
    state = str(params.get("state") or "")
    if not state or len(state) > 200:
        return error_url("expired")
    now = timezone.now()
    grant = DriveGrant.objects.filter(state_hash=_hash(state)).first()
    if grant is None or grant.state_used_at is not None or grant.created_at < now - STATE_TTL:
        return error_url("expired")
    # Single use, also under a race: only one request flips state_used_at.
    if DriveGrant.objects.filter(pk=grant.pk, state_used_at__isnull=True).update(state_used_at=now) != 1:
        return error_url("expired")
    error = str(params.get("error") or "")
    if error:
        return error_url("denied" if error == "access_denied" else "google_error")
    code = str(params.get("code") or "")
    if not code or len(code) > 2000:
        return error_url("google_error")
    try:
        verifier = crypto.decrypt(grant.verifier_enc, crypto.grant_aad(grant.pk, "verifier"))
    except crypto.CryptoError:
        return error_url("google_error")
    try:
        tokens = client().exchange_code(code, verifier)
    except GoogleError as exc:
        logger.warning("drive: code swap failed (%s, status %s)", exc.code, exc.status)
        return error_url("google_error")
    claims = jwt_claims(str(tokens.get("id_token") or ""))
    sub = str(claims.get("sub") or "")[:64]  # read from Google over TLS; only used to spare a connected account
    if DRIVE_FILE_SCOPE not in granted_scopes(tokens.get("scope")):
        _refuse_tokens(tokens, sub, "scope_missing")
        return error_url("scope_missing")
    if not id_token_ok(claims, settings.ZINWE_DRIVE_CLIENT_ID):
        _refuse_tokens(tokens, sub, "bad id token")
        return error_url("google_error")
    refresh, access = str(tokens.get("refresh_token") or ""), str(tokens.get("access_token") or "")
    if not refresh:
        _refuse_tokens(tokens, sub, "no_refresh")
        return error_url("no_refresh")
    pending = secrets.token_urlsafe(32)
    with transaction.atomic():
        grant = DriveGrant.objects.select_for_update().get(pk=grant.pk)
        grant.pending_hash = _hash(pending)
        grant.pending_refresh_enc = crypto.encrypt(refresh, crypto.grant_aad(grant.pk, "pending_refresh"))
        grant.pending_access_enc = (crypto.encrypt(access, crypto.grant_aad(grant.pk, "pending_access"))
                                    if access else None)
        grant.pending_access_expires_at = now + timedelta(seconds=max(60, int(tokens.get("expires_in") or 3600)))
        grant.pending_sub = str(claims.get("sub"))[:64]
        grant.pending_email = str(claims.get("email"))[:254]
        grant.pending_scopes = " ".join(sorted(granted_scopes(tokens.get("scope"))))[:300]
        grant.pending_expires_at = now + PENDING_TTL
        grant.verifier_enc = b""  # used once; never needed again
        grant.save()
    return finish_url(pending)


# --- 3 · finish -----------------------------------------------------------------------------------------------------


def _pending_expired() -> DriveRefused:
    return DriveRefused(400, "pending_expired", PENDING_EXPIRED)


def peek(owner: Any, pending: Any) -> dict[str, Any]:
    """core C48(a): `POST /api/drive/connect/peek/ {pending}` -> `{google_email}` of a parked grant THIS owner started,
    still finishable, so the finish screen can say "Connect {google_email} to {company}?". Consumes nothing (no write,
    no revoke). Anything else (unknown, expired, finished, or another owner's flow) -> 404 `not_your_pending`, the
    same answer for every case so nothing about another account leaks."""
    require_enabled()
    refused = DriveRefused(404, "not_your_pending", NOT_YOUR_PENDING)
    if not isinstance(pending, str) or not pending or len(pending) > 200:
        raise refused
    grant = DriveGrant.objects.filter(pending_hash=_hash(pending)).first()
    if (grant is None or grant.owner_id != owner.pk or grant.finished_at is not None
            or grant.pending_refresh_enc is None or grant.pending_expires_at is None
            or grant.pending_expires_at < timezone.now() or not grant.pending_email):
        raise refused
    return {"google_email": grant.pending_email}


def finish(owner: Any, pending: Any) -> dict[str, Any]:
    """The owner tapped Connect on the finish screen -> DriveStatus."""
    from .status import status_json

    require_enabled()
    if not isinstance(pending, str) or not pending or len(pending) > 200:
        raise _pending_expired()
    now = timezone.now()
    refuse: DriveRefused | None = None
    revoke_token, revoke_sub, revoke_grant = "", "", None
    taken: dict[str, Any] = {}
    with transaction.atomic():
        grant = DriveGrant.objects.select_for_update().filter(pending_hash=_hash(pending)).first()
        if grant is None:
            raise _pending_expired()
        parked = grant.finished_at is None and grant.pending_refresh_enc is not None
        revoke_sub, revoke_grant = grant.pending_sub, grant.pk
        if grant.owner_id != owner.pk:
            # Someone else's flow: never bind it here; the parked grant is revoked at once.
            if parked:
                try:
                    revoke_token = crypto.decrypt(grant.pending_refresh_enc,
                                                  crypto.grant_aad(grant.pk, "pending_refresh"))
                except crypto.CryptoError:
                    revoke_token = ""
                wipe_grant(grant)
                grant.pending_hash = None
                grant.save()
            refuse = DriveRefused(403, "not_your_pending", NOT_YOUR_PENDING)
        elif not parked or grant.pending_expires_at is None or grant.pending_expires_at < now:
            if parked:  # expired: revoke now rather than at the next job
                try:
                    revoke_token = crypto.decrypt(grant.pending_refresh_enc,
                                                  crypto.grant_aad(grant.pk, "pending_refresh"))
                except crypto.CryptoError:
                    revoke_token = ""
                wipe_grant(grant)
                grant.save()
            refuse = _pending_expired()
        else:
            try:
                taken = {
                    "refresh": crypto.decrypt(grant.pending_refresh_enc, crypto.grant_aad(grant.pk, "pending_refresh")),
                    "access": (crypto.decrypt(grant.pending_access_enc, crypto.grant_aad(grant.pk, "pending_access"))
                               if grant.pending_access_enc else ""),
                    "access_expires_at": grant.pending_access_expires_at,
                    "sub": grant.pending_sub, "email": grant.pending_email, "scopes": grant.pending_scopes,
                }
            except crypto.CryptoError:
                taken = {}
            grant.finished_at = now
            wipe_grant(grant)
            grant.save()
            if not taken:
                refuse = _pending_expired()
            else:
                _connect(owner, taken, now)
    if revoke_token:
        revoke_unless_in_use(revoke_token, revoke_sub, "finish refused", except_grant=revoke_grant)
    if refuse is not None:
        raise refuse
    _make_folders(owner.pk)
    return status_json(owner)


def _connect(owner: Any, taken: dict[str, Any], now: Any) -> None:
    """Inside finish's transaction: write the connection, the default rules, `drive.changed`, analytics."""
    from z_analytics.services import track

    # Lock the owner's user row first: two finishes of the same company (two tabs) then run one after the other, so
    # the second sees the first one's connection instead of inserting a second row (IntegrityError -> 500).
    type(owner).objects.select_for_update().filter(pk=owner.pk).first()
    conn = DriveConnection.objects.select_for_update().filter(owner=owner).first()
    if conn is None:
        conn = DriveConnection(owner=owner)
    old_token, old_sub = "", conn.google_sub
    if conn.refresh_token_enc:  # a live connection being replaced: its token is revoked after commit
        try:
            old_token = crypto.decrypt(conn.refresh_token_enc, crypto.conn_aad(owner.pk, "refresh_token"))
        except crypto.CryptoError:
            old_token = ""
    same_account = bool(conn.google_sub) and conn.google_sub == taken["sub"]
    if conn.google_sub and not same_account:
        # Another Google account: the old one's files can't be opened until it connects again (Lead default).
        conn.previous_sub, conn.previous_email = conn.google_sub, conn.google_email
        folders.forget(conn)
    elif same_account and conn.previous_sub == taken["sub"]:
        conn.previous_sub, conn.previous_email = "", ""
    conn.state = DriveConnection.State.CONNECTED
    conn.google_sub, conn.google_email, conn.scopes = taken["sub"], taken["email"], taken["scopes"]
    conn.refresh_token_enc = crypto.encrypt(taken["refresh"], crypto.conn_aad(owner.pk, "refresh_token"))
    if taken["access"]:
        conn.access_token_enc = crypto.encrypt(taken["access"], crypto.conn_aad(owner.pk, "access_token"))
        conn.access_expires_at = taken["access_expires_at"]
    else:
        conn.access_token_enc, conn.access_expires_at = None, None
    conn.key_id = crypto.writer_key_id()
    conn.connected_at, conn.connected_by = now, owner
    conn.last_ok_at = now
    conn.last_error_code, conn.last_error_at = "", None
    conn.broken_mailed_at = None
    conn.disconnected_at = None
    conn.save()
    DriveRules.objects.get_or_create(owner=owner)
    events.drive_changed(owner.pk)
    owner_id = owner.pk
    transaction.on_commit(lambda: track("drive_connected", {"same_account": same_account}, ref=owner))
    if old_token and old_token != taken["refresh"] and not same_account:
        # Another Google account replaced this one: its grant is revoked after commit, unless that account is still
        # connected elsewhere. The SAME account is never revoked here: Google would drop the new token with it.
        transaction.on_commit(lambda: revoke_unless_in_use(old_token, old_sub, "replaced connection"))
    logger.info("drive: owner %s connected Google Drive", owner_id)


def _make_folders(owner_id: int) -> None:
    """Make or reuse the folders (Google calls, outside the finish transaction). A failure leaves the connection in
    place with `last_error_code`; the first upload makes the folders again (v18 §3.2)."""
    from .tokens import access_token

    try:
        access = access_token(owner_id)
        conn = DriveConnection.objects.get(owner_id=owner_id)
        folders.ensure(conn, access)
        DriveConnection.objects.filter(owner_id=owner_id).update(
            root_folder_id=conn.root_folder_id, chat_folder_id=conn.chat_folder_id, task_folder_id=conn.task_folder_id,
            updated_at=timezone.now())
    except (DriveRefused, GoogleError) as exc:
        code = getattr(exc, "code", "google_error")
        logger.warning("drive: folders for owner %s not made (%s)", owner_id, code)
        DriveConnection.objects.filter(owner_id=owner_id, state=DriveConnection.State.CONNECTED).update(
            last_error_code="folders_failed", last_error_at=timezone.now())


# --- 4 · disconnect -------------------------------------------------------------------------------------------------


def disconnect(owner: Any) -> dict[str, Any]:
    from .status import status_json

    require_enabled()
    token, sub = "", ""
    with transaction.atomic():
        # Read and wipe under the row lock: a finish that commits meanwhile can't leave a token we wiped unrevoked.
        conn = DriveConnection.objects.select_for_update().filter(owner=owner).first()
        if conn is None or conn.state == DriveConnection.State.DISCONNECTED:
            return status_json(owner)
        sub = conn.google_sub
        if conn.refresh_token_enc:
            try:
                token = crypto.decrypt(conn.refresh_token_enc, crypto.conn_aad(owner.pk, "refresh_token"))
            except crypto.CryptoError:
                logger.warning("drive: disconnect: the refresh token of owner %s can't be read", owner.pk)
        conn.state = DriveConnection.State.DISCONNECTED
        conn.refresh_token_enc = b""
        conn.access_token_enc, conn.access_expires_at = None, None
        conn.disconnected_at = timezone.now()
        conn.save()
        events.drive_changed(owner.pk)
    # After the commit: the token read under the lock is revoked at Google (v18 §3.3; a failure is logged and the
    # disconnect stands), unless another company still uses the same Google account.
    revoke_unless_in_use(token, sub, "disconnect", except_owner=owner.pk)
    return status_json(owner)
