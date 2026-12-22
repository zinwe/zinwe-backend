"""
Who is looking at a note (specs/v19.md §2): the owner, or a member (through their PC's `Device` token or a member
session). Built from a request through `z_apps.actor.actor` (one explicit arm per token kind, member-api §2.2), or
from a live subject (`o<id>` / `m<id>`, core §3.2) when an event is rendered for one recipient.

`route` is the FileJSON route of that viewer (member-api §2.4): `owner`, `device` (the Windows app) or `member`
(member session, and every live `m…` row). `app` / `platform` come from the member session, else from `X-Zinwe-App`
(used for the extension and Android rules of §4.7; never for access).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from rest_framework.exceptions import PermissionDenied


@dataclass(frozen=True)
class Viewer:
    kind: str                 # "owner" | "member"
    owner: Any                # the company account
    member: Any = None        # the member (kind "member")
    route: str = "owner"      # FileJSON route: owner | device | member
    app: str = ""             # e.g. "extension", "zinwe", "zinwe_business", "web", "windows"
    platform: str = ""        # e.g. "android", "chrome", "web", "windows"
    device_name: str = ""     # the member session's or PC's name (reveal log); never an IP

    @property
    def owner_id(self) -> int:
        return self.owner.pk

    @property
    def member_id(self) -> int | None:
        return self.member.pk if self.member is not None else None

    @property
    def subject(self) -> str:
        return f"o{self.owner_id}" if self.kind == "owner" else f"m{self.member_id}"

    @property
    def is_owner(self) -> bool:
        return self.kind == "owner"

    @property
    def is_extension(self) -> bool:
        return self.app == "extension"

    @property
    def is_android(self) -> bool:
        return self.platform == "android"


def _header(request: Any) -> tuple[str, str]:
    from z_apps import versions

    meta = getattr(request, "META", None) or {}
    parsed = versions.parse_header(meta.get("HTTP_X_ZINWE_APP"))
    if parsed is None:
        return "", ""
    return (parsed.app or "").lower(), (parsed.platform or "").lower()


def from_request(request: Any) -> Viewer:
    """The viewer of a DRF request. A PC without a member, or any other caller, is refused (403)."""
    from z_apps.actor import actor

    who = actor(request)
    head_app, head_platform = _header(request)
    if who.kind == "owner":
        return Viewer("owner", who.owner, None, "owner", head_app, head_platform, "")
    if who.kind == "device":
        if who.member is None:
            raise PermissionDenied("This PC isn't linked to a member.")
        name = (getattr(who.device, "hostname", "") or "")[:80]
        return Viewer("member", who.owner, who.member, "device", head_app or "windows", head_platform or "windows",
                      name)
    if who.kind == "member" and who.member is not None:
        session = who.session
        app = (getattr(session, "app", "") or "").lower() or head_app
        platform = (getattr(session, "platform", "") or "").lower()
        # Either one saying android is enough for the unlock rule (§4.7), so keep the header's when it says so.
        if head_platform == "android":
            platform = "android"
        if head_app == "extension":
            app = "extension"
        name = (getattr(session, "device_name", "") or "")[:80]
        return Viewer("member", who.owner, who.member, "member", app, platform or head_platform, name)
    raise PermissionDenied("Unknown caller.")


def from_subject(subject: str, owner: Any, members: dict[int, Any] | None = None) -> Viewer | None:
    """The viewer a live row is rendered for (`m…` rows use the member route, X-12)."""
    from z_devices.models import Member

    if subject == f"o{owner.pk}":
        return Viewer("owner", owner)
    if subject.startswith("m") and subject[1:].isdigit():
        member_id = int(subject[1:])
        member = (members or {}).get(member_id) or Member.objects.filter(pk=member_id).first()
        if member is None:
            return None
        return Viewer("member", owner, member, "member")
    return None
