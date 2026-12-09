"""
The session check for each ticket kind (contract `core.md` §4.2, X-01), run by the live process at the handshake, on
every long-poll (cached 60 s) and every 10 minutes for each open socket. Django code, called from the live process's
DB threads.

- `member`: `z_apps.authentication.check_session`, the one shared check, so its order is the binding one
  (core C41 / DECISIONS L52): revoked for a non-state reason -> idle -> owner mismatch / review ended -> company
  blocked or member removed -> app access off -> revoked for a state reason that is over. Then the member notice
  (core §4.5): a session that hasn't accepted the current version is refused `consent_required` (4401: the client's
  next ticket call answers 403 `consent_required` and it shows "We updated our terms").
- `device`: the PC exists, is not revoked, its token hash starts with the 8 hex of the `sid`, its member is the
  ticket's `m` (Django admin can change it without a re-enrol) and its company account is active.
- `owner`: a DRF token of user `o` exists whose SHA-256 starts with the `sid`'s 16 hex, and the user is active.

Then the company's live switch and plan (core §7.1, §4.4 row 15): off -> close 4403.

`check_many` (the 10-minute recheck, core §3.15) reads each kind in one query and the switch once per company.
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from typing import Any

CLOSE_AUTH = 4401
CLOSE_OFF = 4403
CLOSE_UPDATE = 4426


@dataclass(frozen=True)
class Refusal:
    code: int     # close code (4401 / 4403)
    reason: str   # the §4.2 code or the switch reason


def _member_ids(data: dict[str, Any]) -> uuid.UUID | None:
    try:
        return uuid.UUID(hex=str(data["sid"])[1:])
    except (ValueError, KeyError):
        return None


def _member(data: dict[str, Any], session: Any, access_on: bool | None = None) -> Refusal | Any:
    from z_apps.authentication import MemberAuthFailed, check_session
    from z_apps.consent import needs_acceptance

    if session is None or session.member_id != data.get("m") or session.owner_id != data.get("o"):
        return Refusal(CLOSE_AUTH, "session_revoked")
    try:
        check_session(session, access_on=access_on)
    except MemberAuthFailed as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        return Refusal(CLOSE_AUTH, str(detail.get("code") or "session_revoked"))
    if needs_acceptance(session):
        return Refusal(CLOSE_AUTH, "consent_required")
    return session.owner


def _device_key(data: dict[str, Any]) -> tuple[int, str] | None:
    try:
        device_id, prefix = str(data["sid"])[1:].split(".", 1)
        return int(device_id), prefix
    except (ValueError, KeyError):
        return None


def _device(data: dict[str, Any], device: Any) -> Refusal | Any:
    key = _device_key(data)
    if key is None:
        return Refusal(CLOSE_AUTH, "session_revoked")
    prefix = key[1]
    if (device is None or device.is_revoked or len(prefix) != 8 or not (device.token_hash or "").startswith(prefix)
            or device.member_id is None or device.member_id != data.get("m") or device.owner_id != data.get("o")):
        return Refusal(CLOSE_AUTH, "session_revoked")
    if not device.owner.is_active:
        return Refusal(CLOSE_AUTH, "member_inactive")
    return device.owner


def _owner(data: dict[str, Any], user: Any, keys: list[str]) -> Refusal | Any:
    if user is None:
        return Refusal(CLOSE_AUTH, "session_revoked")
    prefix = str(data["sid"])[1:]
    if not any(hashlib.sha256(k.encode()).hexdigest()[:16] == prefix for k in keys):
        return Refusal(CLOSE_AUTH, "session_revoked")
    if not user.is_active:
        return Refusal(CLOSE_AUTH, "member_inactive")
    return user


def check(data: dict[str, Any]) -> Refusal | None:
    """None when the ticket's session is still good and live is on for its company; else why not."""
    return check_many([data])[0]


def check_many(datas: list[dict[str, Any]]) -> list[Refusal | None]:
    """`check` for many tickets: one query per kind (sessions, PCs, owners + their tokens, app access), then the
    company switch and plan once per company (core §3.15)."""
    from django.contrib.auth import get_user_model
    from rest_framework.authtoken.models import Token

    from z_apps.models import MemberAppAccess, MemberSession
    from z_devices.models import Device

    from . import switch

    session_ids = {k for k in (_member_ids(d) for d in datas if d.get("a") == "member") if k is not None}
    sessions = ({s.pk: s for s in MemberSession.objects.select_related("owner", "member").filter(pk__in=session_ids)}
                if session_ids else {})
    access = dict(MemberAppAccess.objects.filter(member_id__in={s.member_id for s in sessions.values()})
                  .values_list("member_id", "enabled")) if sessions else {}
    device_ids = {k[0] for k in (_device_key(d) for d in datas if d.get("a") == "device") if k is not None}
    devices = ({d.pk: d for d in Device.objects.select_related("owner").filter(pk__in=device_ids)}
               if device_ids else {})
    owner_ids = {d.get("o") for d in datas if d.get("a") == "owner" and isinstance(d.get("o"), int)}
    users = {u.pk: u for u in get_user_model().objects.filter(pk__in=owner_ids)} if owner_ids else {}
    keys: dict[int, list[str]] = {}
    for user_id, key in (Token.objects.filter(user_id__in=list(users)).values_list("user_id", "key") if users else []):
        keys.setdefault(user_id, []).append(key)

    states: dict[int, Any] = {}
    out: list[Refusal | None] = []
    for data in datas:
        kind = data.get("a")
        if kind == "member":
            session = sessions.get(_member_ids(data))  # type: ignore[arg-type]
            enabled = access.get(session.member_id) if session is not None else None
            found = _member(data, session, True if enabled is None else bool(enabled))
        elif kind == "device":
            key = _device_key(data)
            found = _device(data, devices.get(key[0]) if key is not None else None)
        elif kind == "owner":
            user = users.get(data.get("o"))  # type: ignore[arg-type]
            found = _owner(data, user, keys.get(user.pk, []) if user is not None else [])
        else:
            found = Refusal(CLOSE_AUTH, "session_revoked")
        if isinstance(found, Refusal):
            out.append(found)
            continue
        state = states.get(found.pk)
        if state is None:
            state = states[found.pk] = switch.state_for(found)
        out.append(None if state.enabled else Refusal(CLOSE_OFF, state.reason))
    return out


def version_refusal(data: dict[str, Any]) -> Refusal | None:
    """4426 `update_required` when the ticket's app version is below the staff minimum (BE-07, core §6)."""
    from z_apps.versions import ticket_refused

    if ticket_refused(str(data.get("app") or ""), str(data.get("v") or ""), str(data.get("p") or "")):
        return Refusal(CLOSE_UPDATE, "update_required")
    return None
