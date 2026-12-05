"""
The session check for each ticket kind (contract `core.md` §4.2, X-01), run by the live process at the handshake, on
every long-poll (cached 60 s) and every 10 minutes for each open socket. Django code, called from the live process's
DB threads.

- `member`: `z_apps.authentication.check_session`, the one shared check, so its order is the binding one
  (core C41 / DECISIONS L52): revoked for a non-state reason -> idle -> owner mismatch / review ended -> company
  blocked or member removed -> app access off -> revoked for a state reason that is over.
- `device`: the PC exists, is not revoked, its token hash starts with the 8 hex of the `sid`, its member is the
  ticket's `m` (Django admin can change it without a re-enrol) and its company account is active.
- `owner`: a DRF token of user `o` exists whose SHA-256 starts with the `sid`'s 16 hex, and the user is active.

Then the company's live switch and plan (core §7.1, §4.4 row 15): off -> close 4403.
"""
from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from typing import Any

CLOSE_AUTH = 4401
CLOSE_OFF = 4403


@dataclass(frozen=True)
class Refusal:
    code: int     # close code (4401 / 4403)
    reason: str   # the §4.2 code or the switch reason


def _member(data: dict[str, Any]) -> Refusal | Any:
    from z_apps.authentication import MemberAuthFailed, check_session
    from z_apps.models import MemberSession

    try:
        pk = uuid.UUID(hex=data["sid"][1:])
    except (ValueError, KeyError):
        return Refusal(CLOSE_AUTH, "session_revoked")
    session = MemberSession.objects.select_related("owner", "member").filter(pk=pk).first()
    if session is None or session.member_id != data.get("m") or session.owner_id != data.get("o"):
        return Refusal(CLOSE_AUTH, "session_revoked")
    try:
        check_session(session)
    except MemberAuthFailed as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        return Refusal(CLOSE_AUTH, str(detail.get("code") or "session_revoked"))
    return session.owner


def _device(data: dict[str, Any]) -> Refusal | Any:
    from z_devices.models import Device

    sid = data["sid"]
    try:
        device_id, prefix = sid[1:].split(".", 1)
        device = Device.objects.select_related("owner").filter(pk=int(device_id)).first()
    except ValueError:
        return Refusal(CLOSE_AUTH, "session_revoked")
    if (device is None or device.is_revoked or len(prefix) != 8 or not (device.token_hash or "").startswith(prefix)
            or device.member_id is None or device.member_id != data.get("m") or device.owner_id != data.get("o")):
        return Refusal(CLOSE_AUTH, "session_revoked")
    if not device.owner.is_active:
        return Refusal(CLOSE_AUTH, "member_inactive")
    return device.owner


def _owner(data: dict[str, Any]) -> Refusal | Any:
    from django.contrib.auth import get_user_model
    from rest_framework.authtoken.models import Token

    user = get_user_model().objects.filter(pk=data.get("o")).first()
    if user is None:
        return Refusal(CLOSE_AUTH, "session_revoked")
    prefix = data["sid"][1:]
    keys = Token.objects.filter(user_id=user.pk).values_list("key", flat=True)
    if not any(hashlib.sha256(k.encode()).hexdigest()[:16] == prefix for k in keys):
        return Refusal(CLOSE_AUTH, "session_revoked")
    if not user.is_active:
        return Refusal(CLOSE_AUTH, "member_inactive")
    return user


def check(data: dict[str, Any]) -> Refusal | None:
    """None when the ticket's session is still good and live is on for its company; else why not."""
    from . import switch

    kind = data.get("a")
    found = _member(data) if kind == "member" else _device(data) if kind == "device" else _owner(data) \
        if kind == "owner" else Refusal(CLOSE_AUTH, "session_revoked")
    if isinstance(found, Refusal):
        return found
    state = switch.state_for(found)
    if not state.enabled:
        return Refusal(CLOSE_OFF, state.reason)
    return None
