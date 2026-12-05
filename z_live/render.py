"""
Render an event payload for one subject with the same function REST uses for that viewer (core §3.7).

REST serializers find their viewer through `request` (`z_apps.actor.actor`, `build_absolute_uri`). An event has no
request, so `viewer_request(subject)` builds a stand-in: for `o<id>` the owner, for `m<id>` a member session that is
never saved (so the member REST shape is used: file routes `route="member"`, `mine` from the member's side, X-12).
`build_absolute_uri` returns the path itself: URLs inside event data are root-relative (core §3.6).
"""
from __future__ import annotations

from typing import Any


class ViewerRequest:
    """Just enough of a DRF request for the serializers: `user`, `auth`, `build_absolute_uri`, `query_params`."""

    def __init__(self, user: Any, auth: Any) -> None:
        self.user = user
        self.auth = auth
        self.query_params: dict[str, str] = {}
        self.GET: dict[str, str] = {}
        self.META: dict[str, str] = {}
        self.headers: dict[str, str] = {}

    def build_absolute_uri(self, location: str | None = None) -> str:
        return location or "/"


def owner_subject(owner_id: int) -> str:
    return f"o{owner_id}"


def member_subject(member_id: int) -> str:
    return f"m{member_id}"


def parse_subject(subject: str) -> tuple[str, int] | None:
    """("o", 12) / ("m", 34), or None for anything else."""
    if len(subject) < 2 or subject[0] not in "om" or not subject[1:].isdigit():
        return None
    return subject[0], int(subject[1:])


def owner_request(owner: Any) -> ViewerRequest:
    return ViewerRequest(owner, None)


def member_request(member: Any) -> ViewerRequest:
    """The member REST view (member-api §2.4): an unsaved `MemberSession` + `MemberPrincipal`."""
    from z_apps.authentication import MemberPrincipal
    from z_apps.models import MemberSession

    session = MemberSession(member=member, owner_id=member.owner_id)
    session.owner = member.owner
    return ViewerRequest(MemberPrincipal(session), session)
