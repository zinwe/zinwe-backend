"""Shared fixtures for the z_apps tests (not a test module itself)."""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from django.utils import timezone
from rest_framework.authtoken.models import Token

from z_auth._testing import give_plan
from z_auth.models import User
from z_devices.models import Device, Member, hash_device_token

from .models import IDLE_DAYS, MemberAppAccess, MemberSession
from .tokens import hash_member_token, new_member_token


def make_session(member: Member, **fields: Any) -> tuple[MemberSession, str]:
    """A signed-in member session and its raw `zm_` token, which has accepted the current member notice unless the
    caller says otherwise (`consent_version=""`). Real sign-ins go through `z_apps.services.create_session`."""
    from .consent import current_version

    token = new_member_token()
    fields.setdefault("consent_version", current_version())
    fields.setdefault("consent_at", timezone.now() if fields["consent_version"] else None)
    fields.setdefault("app", "zinwe")
    fields.setdefault("platform", "android")
    fields.setdefault("device_name", "Pixel 8")
    fields.setdefault("app_version", "1.7.0")
    fields.setdefault("install_id", secrets.token_hex(8))
    session = MemberSession.objects.create(
        member=member, owner_id=member.owner_id, token_hash=hash_member_token(token), **fields
    )
    return session, token


def make_device(owner: User, member: Member | None, name: str) -> tuple[Device, str]:
    token = secrets.token_urlsafe(32)
    device = Device.objects.create(
        owner=owner, member=member, machine_id=secrets.token_hex(16), hostname=name, token_hash=hash_device_token(token),
    )
    return device, token


@dataclass
class Company:
    """One company with every kind of caller the auth sweep needs (contract member-api T-AUTH)."""

    owner: User
    member: Member
    owner_token: str
    device_token: str               # a PC with the member
    bare_device_token: str          # a PC with no member
    member_token: str               # valid member session
    tokens: dict[str, str] = field(default_factory=dict)  # credential kind -> "Keyword value"


def make_company(tag: str, plan: str = "businesses") -> Company:
    owner = User.objects.create_user(f"owner@{tag}.in", "pw-12345678", full_name=f"Ananya {tag.title()}")
    give_plan(owner, plan)
    member = Member.objects.create(owner=owner, name=f"Karan {tag.title()}", email=f"karan@{tag}.in")
    owner_token = Token.objects.create(user=owner).key
    _, device_token = make_device(owner, member, f"{tag.upper()}-PC-01")
    _, bare_device_token = make_device(owner, None, f"{tag.upper()}-PC-02")
    _, member_token = make_session(member)
    return Company(owner, member, owner_token, device_token, bare_device_token, member_token)


def member_tokens_that_fail(tag: str) -> dict[str, tuple[str, str]]:
    """Member tokens refused by the session check: kind -> (token, expected `code`). Each kind gets its own member
    (or company), so turning one off never changes another."""
    out: dict[str, tuple[str, str]] = {}

    c = make_company(f"{tag}-revoked")
    s, t = make_session(c.member)
    MemberSession.objects.filter(pk=s.pk).update(revoked_at=timezone.now(), revoke_reason="signed_out")
    out["member_revoked"] = (t, "session_revoked")

    c = make_company(f"{tag}-idle")
    old = timezone.now() - timedelta(days=IDLE_DAYS, minutes=1)
    _, t = make_session(c.member, created_at=old, last_used_at=old)
    out["member_idle"] = (t, "session_expired")

    c = make_company(f"{tag}-appoff")
    _, t = make_session(c.member)
    MemberAppAccess.objects.create(member=c.member, enabled=False)
    out["member_app_off"] = (t, "app_access_off")

    c = make_company(f"{tag}-blocked")
    _, t = make_session(c.member)
    User.objects.filter(pk=c.owner.pk).update(is_active=False)
    out["member_owner_inactive"] = (t, "member_inactive")

    c = make_company(f"{tag}-gone")
    _, t = make_session(c.member)
    Member.objects.filter(pk=c.member.pk).update(is_active=False)
    out["member_inactive"] = (t, "member_inactive")
    return out
