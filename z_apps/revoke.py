"""
Every revoke path in one module (contract `core.md` §4.4, F-04).

Each function runs **inside the caller's transaction**: it marks the rows, deletes push rows where §4.4 says so, and
writes the live control row (core §3.7: `session.revoked`, `member.closed`, `company.closed`), which closes the open
sockets about 1 s after commit. Revokes of PCs that used a queryset `.update()` go through `devices()`, never a bare
`.update()`, because no model hook sees a queryset update.

The live channel (`z_live`, K3) and phone push (`PushDevice`, K7) land after this module. Until then the control
calls and the push clean-up are no-ops that switch on by themselves once those exist (`_control`, `_delete_push`),
so no revoke path has to be revisited. The session ids (`sid`) are computed here already, in the ticket's forms
(core §3.2): owner `t` + 16 hex of SHA-256(token key), PC `d<id>.<8 hex of token_hash>`, member `s<session uuid>`.
"""
from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from typing import Any

from django.apps import apps
from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from .models import MemberSession

logger = logging.getLogger("zinwe.revoke")


# --- session ids (core §3.2) --------------------------------------------------------------------------------------


def owner_sid(token_key: str) -> str:
    return "t" + hashlib.sha256(token_key.encode()).hexdigest()[:16]


def device_sid(device_id: int, token_hash: str) -> str:
    return f"d{device_id}.{(token_hash or '')[:8]}"


def member_sid(session_id: Any) -> str:
    return f"s{getattr(session_id, 'hex', session_id)}"


# --- seams for the live channel (K3) and phone push (K7) ----------------------------------------------------------


def _control(helper: str, *args: Any) -> None:
    """Call `z_live.events.<helper>(*args)` inside the caller's transaction, once z_live exists (K3)."""
    try:
        from z_live import events  # type: ignore[import-not-found]
    except ImportError:
        return
    getattr(events, helper)(*args)


def _delete_push(**filters: Any) -> int:
    """Delete phone push rows (`z_apps.PushDevice`, K7) matching `filters`; 0 until that model exists."""
    try:
        model = apps.get_model("z_apps", "PushDevice")
    except LookupError:
        return 0
    deleted, _ = model.objects.filter(**filters).delete()
    return deleted


# --- the member row lock -----------------------------------------------------------------------------------------


def lock_member(member_id: int) -> Any:
    """
    `SELECT … FOR UPDATE` on one `Member` row (inside the caller's transaction), or None when it is gone. Sign-in
    (`services.create_session`) and every path that ends a member's app access (`services.set_app_access`, `member()`)
    take it, so a sign-in in flight either commits first and is revoked, or waits and sees the new state. Only the
    member row is locked (no join), so the company row is never held.
    """
    Member = apps.get_model("z_devices", "Member")
    return Member.objects.select_for_update().filter(pk=member_id).first()


# --- member sessions ----------------------------------------------------------------------------------------------


def member_sessions(queryset: QuerySet, reason: str) -> int:
    """
    Revoke the live sessions in `queryset` (paths 1–4, 13 in §4.4): `revoked_at` + `revoke_reason`, their push rows
    deleted, one `session.revoked` control per member with all their `sid`s. Already-revoked rows are left as they
    were. Returns how many were revoked.
    """
    with transaction.atomic():
        rows = list(queryset.filter(revoked_at__isnull=True).values_list("pk", "owner_id", "member_id"))
        if not rows:
            return 0
        ids = [pk for pk, _, _ in rows]
        MemberSession.objects.filter(pk__in=ids, revoked_at__isnull=True).update(
            revoked_at=timezone.now(), revoke_reason=reason
        )
        _delete_push(session_id__in=ids)
        by_member: dict[tuple[int, int], list[str]] = defaultdict(list)
        for pk, owner_id, member_id in rows:
            by_member[(owner_id, member_id)].append(member_sid(pk))
        for (owner_id, member_id), sids in by_member.items():
            _control("session_revoked", owner_id, f"m{member_id}", sids, reason)
    return len(rows)


# --- PCs ----------------------------------------------------------------------------------------------------------


def devices(queryset: QuerySet, reason: str) -> int:
    """
    Revoke the PCs in `queryset` that are still live (paths 5, 6 in §4.4): `is_revoked = True` and a `session.revoked`
    control for each PC's `sid` on its member's subject. A PC without a member never holds a socket (its ticket answers
    `no_member`), so it needs no control. Returns how many were revoked.
    """
    with transaction.atomic():
        rows = list(queryset.filter(is_revoked=False).values_list("pk", "owner_id", "member_id", "token_hash"))
        if not rows:
            return 0
        Device = apps.get_model("z_devices", "Device")
        Device.objects.filter(pk__in=[r[0] for r in rows], is_revoked=False).update(is_revoked=True)
        by_member: dict[tuple[int, int], list[str]] = defaultdict(list)
        for pk, owner_id, member_id, token_hash in rows:
            if member_id is not None:
                by_member[(owner_id, member_id)].append(device_sid(pk, token_hash))
        for (owner_id, member_id), sids in by_member.items():
            _control("session_revoked", owner_id, f"m{member_id}", sids, reason)
    return len(rows)


def device_reenrolled(device: Any, old_token_hash: str, *, old_member_id: int | None = None,
                      reason: str = "reenrolled") -> None:
    """
    A PC re-enrols (path 7) or staff changes its member in Django admin (path 7b): the old socket (`sid` built from the
    old token hash, on the old member's subject) is closed. The new ticket then streams the new member only.
    `old_member_id` defaults to the device's member (path 7 calls this before the update).
    """
    member_id = old_member_id if old_member_id is not None else getattr(device, "member_id", None)
    if member_id is None or not old_token_hash:
        return
    _control("session_revoked", device.owner_id, f"m{member_id}", [device_sid(device.pk, old_token_hash)], reason)


def device_links(queryset: QuerySet, reason: str) -> int:
    """
    Unlink the PCs in `queryset` from their member (core C41 / DECISIONS L53: staff moved the member to another
    company, so their PCs, enrolled in the old company, must stop acting for them). Each PC keeps its enrolment as a PC
    without a member (its next live ticket answers `no_member`); its open socket, on the member's subject, is closed
    like a re-enrol (path 7b). Returns how many PCs were unlinked.
    """
    with transaction.atomic():
        rows = list(queryset.filter(member__isnull=False).values_list("pk", "owner_id", "member_id", "token_hash"))
        if not rows:
            return 0
        Device = apps.get_model("z_devices", "Device")
        Device.objects.filter(pk__in=[r[0] for r in rows]).update(member=None)
        by_member: dict[tuple[int, int], list[str]] = defaultdict(list)
        for pk, owner_id, member_id, token_hash in rows:
            by_member[(owner_id, member_id)].append(device_sid(pk, token_hash))
        for (owner_id, member_id), sids in by_member.items():
            _control("session_revoked", owner_id, f"m{member_id}", sids, reason)
    return len(rows)


# --- a member as a whole ------------------------------------------------------------------------------------------


def member(member: Any, reason: str) -> dict[str, int]:
    """
    A member's access ends as a whole (path 5, deactivated): every session revoked, every PC revoked, every push row
    deleted, and `member.closed` closes every socket whose ticket `m` is this member (PC and phones).
    """
    with transaction.atomic():
        lock_member(member.pk)  # no sign-in commits past this revoke (`services.create_session`)
        sessions = member_sessions(MemberSession.objects.filter(member=member), reason)
        pcs = devices(member.devices.all(), reason)
        _delete_push(member_id=member.pk)
        _control("member_closed", member, reason)
    return {"sessions": sessions, "devices": pcs}


# --- owner tokens and companies -----------------------------------------------------------------------------------


def owner_tokens(user: Any, reason: str, tokens: QuerySet | None = None, *, delete_push: bool = True) -> int:
    """
    Delete owner API tokens (paths 8–11): `tokens` (default: all of the user's). The `sid`s are computed **before** the
    delete, then one `session.revoked` control on `o<id>`. The owner's phone push rows (Business app, v2.0) go too,
    a staff block included (path 11, core C44 / DECISIONS L68); `delete_push=False` keeps them (no caller does now).
    """
    from rest_framework.authtoken.models import Token

    with transaction.atomic():
        queryset = tokens if tokens is not None else Token.objects.filter(user=user)
        keys = list(queryset.values_list("key", flat=True))
        Token.objects.filter(key__in=keys).delete()
        if delete_push:
            _delete_push(user_id=user.pk)
        if keys:
            _control("session_revoked", user.pk, f"o{user.pk}", [owner_sid(k) for k in keys], reason)
    return len(keys)


def company(owner: Any, reason: str) -> None:
    """
    Every socket of one company (owner, PCs, phones) closes: staff blocked the account (path 11) or is deleting it
    (path 12; z_live then sends the control as a NOTIFY payload only, because the delete cascades over its rows).
    Member sessions are not revoked on a block: the session check refuses them while the owner is inactive, and an
    unblock brings them back.
    """
    _control("company_closed", owner.pk, reason)
