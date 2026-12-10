"""
Token life (FILE-01, v18 §3.4, §3.15; item Z2b).

- `access_token(owner_id)`: the cached access token, refreshed when under 5 minutes are left. The refresh runs inside
  `transaction.atomic()` with `select_for_update()` on the connection row, so two API workers never refresh at once
  (the second waits, then reads the fresh token). The Google call has the 10 s timeout.
- A refresh answered `invalid_grant` (the owner removed Zinwe at Google, a password reset, the 7-day test-mode
  expiry) -> `broken` + `drive.changed` + ONE email per break ("Google Drive got disconnected from Zinwe…", no file
  names). Other Google errors (5xx, timeout) are retried once with a short back-off; the state stays `connected` and
  `last_error_*` is set.
- Revoke paths: disconnect (oauth.py), account delete (`revoke_account`, called by `delete_customer` BEFORE the
  cascade removes the rows), unfinished grants (`clean_grants`, hourly).
- `probe_idle`: connected rows not used for 7 days get one cheap `about.get`; `invalid_grant` -> broken.

A token is never logged, never put in an event, an email or an answer.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import crypto
from .config import BROKEN, GOOGLE_DOWN, NOT_CONNECTED, DriveRefused, drive_enabled, require_enabled
from .google import GoogleError, client
from .models import DriveConnection, DriveGrant

logger = logging.getLogger("zinwe.drive")

REFRESH_MARGIN = timedelta(minutes=5)
RETRY_BACKOFF_S = 0.5
PROBE_AFTER = timedelta(days=7)
GRANT_KEEP = timedelta(days=1)
BROKEN_TEMPLATE = "drive_broken"


def not_connected() -> DriveRefused:
    return DriveRefused(409, "drive_not_connected", NOT_CONNECTED)


def broken() -> DriveRefused:
    return DriveRefused(409, "drive_broken", BROKEN)


def google_down() -> DriveRefused:
    return DriveRefused(503, "drive_unreachable", GOOGLE_DOWN)


def revoke_quietly(token: str, why: str) -> bool:
    """Revoke a token at Google; a failure is logged (never the token) and swallowed."""
    if not token:
        return False
    try:
        client().revoke(token)
        return True
    except GoogleError as exc:
        logger.warning("drive: revoke at Google failed (%s, %s, status %s)", why, exc.code, exc.status)
        return False


def _send_broken_email(owner_id: int) -> None:
    from django.contrib.auth import get_user_model

    from z_notification.services import notify

    from .config import portal_url

    owner = get_user_model().objects.filter(pk=owner_id).first()
    if owner is None or not owner.email:
        return
    first = (owner.full_name or "").split(" ")[0] or "there"
    notify("email", owner.email, BROKEN_TEMPLATE,
           {"first_name": first, "storage_url": portal_url("/app/storage")}, ref=owner)


def mark_broken(conn: DriveConnection, code: str) -> None:
    """Inside the caller's transaction, on a locked row: `broken`, `drive.changed`, and the one email of this break."""
    from . import events

    now = timezone.now()
    conn.state = DriveConnection.State.BROKEN
    conn.last_error_code, conn.last_error_at = code[:40], now
    conn.access_token_enc, conn.access_expires_at = None, None
    mail = conn.broken_mailed_at is None
    if mail:
        conn.broken_mailed_at = now
    conn.save()
    events.drive_changed(conn.owner_id)
    if mail:
        owner_id = conn.owner_id
        transaction.on_commit(lambda: _send_broken_email(owner_id))


def _refresh(refresh: str) -> dict[str, Any]:
    """One refresh, retried once after a short back-off when Google is down (never for invalid_grant)."""
    try:
        return client().refresh(refresh)
    except GoogleError as exc:
        if exc.code != "unreachable":
            raise
    time.sleep(RETRY_BACKOFF_S)
    return client().refresh(refresh)


def access_token(owner_id: int, force_refresh: bool = False) -> str:
    """A live access token for the company's Drive. Raises `DriveRefused`: 503 `drive_off`, 409
    `drive_not_connected`, 409 `drive_broken`, 503 `drive_unreachable` (Google down; try later)."""
    require_enabled()
    outcome = ""
    with transaction.atomic():
        conn = DriveConnection.objects.select_for_update().filter(owner_id=owner_id).first()
        if conn is None or conn.state == DriveConnection.State.DISCONNECTED:
            raise not_connected()
        if conn.state == DriveConnection.State.BROKEN:
            raise broken()
        now = timezone.now()
        if (not force_refresh and conn.access_token_enc and conn.access_expires_at is not None
                and conn.access_expires_at - now > REFRESH_MARGIN):
            try:
                return crypto.decrypt(conn.access_token_enc, crypto.conn_aad(owner_id, "access_token"))
            except crypto.CryptoError:
                pass  # refresh below
        try:
            refresh = crypto.decrypt(conn.refresh_token_enc, crypto.conn_aad(owner_id, "refresh_token"))
        except crypto.CryptoError:
            # The key that wrote it is gone (or the blob is damaged): only a new connect can fix it.
            mark_broken(conn, "token_unreadable")
            outcome = "broken"
        else:
            try:
                body = _refresh(refresh)
            except GoogleError as exc:
                if exc.code == "invalid_grant":
                    mark_broken(conn, "invalid_grant")
                    outcome = "broken"
                else:
                    conn.last_error_code = "google_unreachable" if exc.code == "unreachable" else "google_error"
                    conn.last_error_at = now
                    conn.save(update_fields=["last_error_code", "last_error_at", "updated_at"])
                    outcome = "down"
            else:
                access = str(body.get("access_token") or "")
                expires_in = int(body.get("expires_in") or 3600)
                conn.access_token_enc = crypto.encrypt(access, crypto.conn_aad(owner_id, "access_token"))
                conn.access_expires_at = now + timedelta(seconds=max(60, expires_in))
                new_refresh = str(body.get("refresh_token") or "")
                if new_refresh and new_refresh != refresh:
                    conn.refresh_token_enc = crypto.encrypt(new_refresh, crypto.conn_aad(owner_id, "refresh_token"))
                conn.key_id = crypto.writer_key_id()
                conn.last_ok_at = now
                conn.last_error_code, conn.last_error_at = "", None
                conn.save()
                return access
    if outcome == "broken":
        raise broken()
    raise google_down()


def note_ok(owner_id: int) -> None:
    DriveConnection.objects.filter(owner_id=owner_id).update(last_ok_at=timezone.now())


# --- revoke on account delete ----------------------------------------------------------------------------------------


def revoke_account(owner: Any) -> int:
    """Before an account is deleted (z_adminapi `delete_customer`, before `user.delete()`): revoke the company's
    refresh token and every parked grant at Google. Failures are logged and the delete goes on. Returns how many
    tokens Google accepted. Drive files stay in the customer's Drive."""
    revoked = 0
    try:
        conn = DriveConnection.objects.filter(owner_id=owner.pk).first()
        if conn is not None and conn.refresh_token_enc:
            try:
                token = crypto.decrypt(conn.refresh_token_enc, crypto.conn_aad(owner.pk, "refresh_token"))
            except crypto.CryptoError:
                logger.warning("drive: account delete: the refresh token of owner %s can't be read", owner.pk)
            else:
                revoked += revoke_quietly(token, "account delete")
        for grant in DriveGrant.objects.filter(owner_id=owner.pk, finished_at__isnull=True,
                                               pending_refresh_enc__isnull=False):
            revoked += _revoke_grant(grant, "account delete")
    except Exception:  # noqa: BLE001 -- a revoke problem never stops the delete
        logger.exception("drive: account delete revoke failed for owner %s", owner.pk)
    return revoked


def _revoke_grant(grant: DriveGrant, why: str) -> int:
    if not grant.pending_refresh_enc:
        return 0
    try:
        token = crypto.decrypt(grant.pending_refresh_enc, crypto.grant_aad(grant.pk, "pending_refresh"))
    except crypto.CryptoError:
        logger.warning("drive: %s: a parked grant of owner %s can't be read", why, grant.owner_id)
        return 0
    return int(revoke_quietly(token, why))


def wipe_grant(grant: DriveGrant) -> None:
    grant.pending_refresh_enc = None
    grant.pending_access_enc = None
    grant.verifier_enc = b""


# --- jobs (run_jobs, hourly) -----------------------------------------------------------------------------------------


@dataclass
class GrantCleanResult:
    revoked: int = 0
    wiped: int = 0
    deleted: int = 0

    def summary(self) -> str:
        return f"{self.wiped} unfinished grant(s) revoked and wiped ({self.revoked} at Google), {self.deleted} deleted"


def clean_grants(now: Any = None) -> GrantCleanResult:
    """Parked grants never finished in their 10 minutes: revoke at Google, wipe. Rows older than a day: delete."""
    now = now or timezone.now()
    result = GrantCleanResult()
    stale = DriveGrant.objects.filter(finished_at__isnull=True, pending_refresh_enc__isnull=False).filter(
        Q(pending_expires_at__lt=now) | Q(created_at__lt=now - GRANT_KEEP))
    for pk in list(stale.values_list("pk", flat=True)):
        with transaction.atomic():
            grant = DriveGrant.objects.select_for_update().filter(pk=pk, finished_at__isnull=True).first()
            if grant is None or not grant.pending_refresh_enc:
                continue
            result.revoked += _revoke_grant(grant, "unfinished grant")
            wipe_grant(grant)
            grant.pending_hash = None
            grant.save(update_fields=["pending_refresh_enc", "pending_access_enc", "verifier_enc", "pending_hash"])
            result.wiped += 1
    result.deleted, _ = DriveGrant.objects.filter(created_at__lt=now - GRANT_KEEP).filter(
        Q(pending_refresh_enc__isnull=True) | Q(finished_at__isnull=False)).delete()
    return result


@dataclass
class ProbeResult:
    ok: int = 0
    broken: int = 0
    failed: int = 0
    off: bool = False

    def summary(self) -> str:
        if self.off:
            return "Drive is off on this server"
        return f"{self.ok} idle connection(s) fine, {self.broken} now broken, {self.failed} Google didn't answer"


def probe_idle(now: Any = None) -> ProbeResult:
    """Connected rows not used for 7 days: one `about.get` each (a refresh first when the token is old)."""
    now = now or timezone.now()
    result = ProbeResult()
    if not drive_enabled():
        result.off = True
        return result
    idle = DriveConnection.objects.filter(state=DriveConnection.State.CONNECTED).filter(
        Q(last_ok_at__lt=now - PROBE_AFTER) | Q(last_ok_at__isnull=True))
    for owner_id in list(idle.values_list("owner_id", flat=True)):
        try:
            access = access_token(owner_id)
            try:
                client().about(access)
            except GoogleError as exc:
                if exc.code != "unauthorized":
                    raise
                client().about(access_token(owner_id, force_refresh=True))
            note_ok(owner_id)
            result.ok += 1
        except DriveRefused as exc:
            if exc.code == "drive_broken":
                result.broken += 1
            else:
                result.failed += 1
        except GoogleError:
            result.failed += 1
    return result


@dataclass
class JobsResult:
    grants: GrantCleanResult
    probe: ProbeResult

    def summary(self) -> str:
        return f"grants: {self.grants.summary()}; probe: {self.probe.summary()}"


def run_jobs() -> JobsResult:
    """The hourly Drive jobs of this item (v18 §3.15): grant clean-up + revoke, the idle health probe."""
    return JobsResult(clean_grants(), probe_idle())
