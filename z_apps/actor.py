"""
Who is calling (contract `member-api.md` §2.2, the actor rule).

`actor(request)` returns exactly one of `owner`, `device`, `member` and raises on anything else. A view that takes
more than one token kind branches only on `actor(request).kind`, with one explicit arm per kind it serves and
`else: raise PermissionDenied`. Never "not a device, so the owner" again (the old `_TaskView` fall-through).

This module and `z_devices/authentication.py` are the only places that look at `request.auth`'s type.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from rest_framework.exceptions import PermissionDenied

if TYPE_CHECKING:
    from z_auth.models import User
    from z_devices.models import Device, Member

    from .models import MemberSession


@dataclass(frozen=True)
class Actor:
    kind: Literal["owner", "device", "member"]
    owner: "User"                       # the company account (for a member or a PC: the member's owner)
    member: "Member | None"             # device: the PC's member (may be None); member: always set
    device: "Device | None"             # only for kind == "device"
    session: "MemberSession | None"     # only for kind == "member"

    @property
    def member_id(self) -> int | None:
        return self.member.pk if self.member is not None else None


def actor(request: Any) -> Actor:
    """The caller of `request` (a DRF Request). Raises `PermissionDenied` for an unknown or anonymous caller."""
    from django.contrib.auth import get_user_model
    from rest_framework.authtoken.models import Token

    from z_devices.models import Device

    from .authentication import MemberPrincipal
    from .models import MemberSession

    auth, user = getattr(request, "auth", None), getattr(request, "user", None)
    if isinstance(auth, MemberSession):
        if not isinstance(user, MemberPrincipal):
            raise PermissionDenied("Unknown caller.")
        return Actor("member", auth.owner, auth.member, None, auth)
    if isinstance(auth, Device):
        return Actor("device", auth.owner, auth.member, auth, None)
    if (isinstance(user, get_user_model()) and user.is_authenticated
            and (auth is None or isinstance(auth, Token))):
        return Actor("owner", user, None, None, None)
    raise PermissionDenied("Unknown caller.")


def viewer_member_id(request: Any) -> int | None:
    """For serializers: the member whose view this is (PC or member session), or None for the owner / no request."""
    if request is None:
        return None
    return actor(request).member_id
