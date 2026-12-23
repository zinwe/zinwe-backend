"""
BE-03 auth sweep (contract `core.md` §10.1 "Auth sweep", `member-api.md` §6 T-AUTH).

Walks every URL pattern of the real URLconf and calls every DRF view, for every method it defines, with each kind of
caller: none, owner `Token`, owner session cookie only, staff `Token`, `Device` with a member, `Device` without one,
`Member` valid, revoked, idle > 60 days, app access off, owner inactive, member removed, and a member of another
company.

How a call is judged: the view's own authentication + permission step runs (`perform_authentication` +
`check_permissions`, no handler). A refused caller is then sent through the full view to read the real status code,
which must be 401 or 403. Handlers never run for a caller the view refuses, so the sweep has no side effects.

`ROUTE_KINDS` mirrors `member-api.md` §3: every route that takes a `Member` token, with its auth code (M, M0, T·D·M,
T·M) and the public `Pub` routes under `/api/member/`. K1 opened no member route; each lane that opens
one (K2 sign-in S1–S9, D3 `/api/tasks/` T1–T5, K3 live X3, K7 push X1–X2, K8 version X5, …) adds its rows here in the
same PR. A view that takes `MemberTokenAuthentication` but is missing from `ROUTE_KINDS` fails the sweep (no silent
openings).

Rules for a member route (M, M0, T·D·M, T·M), each one failing the sweep when broken:
- a route with path ids has a `ROUTE_IDS` row, and company B's member gets 404 on company A's ids for **every** method
  (writes run inside a rolled-back savepoint, so a leaky handler can't change the fixtures);
- its permissions include `IsMemberApp` or `IsMemberActor` (member-api §2.1);
- no `SessionAuthentication` (cookies are never a member credential, member-api §2.1), here or anywhere under the
  member prefixes;
- a member call is throttled only by `MemberScopedThrottle`: DRF's `ScopedRateThrottle` / `UserRateThrottle` key on
  `request.user.pk`, which is None for every `MemberPrincipal`, so all members of all companies would share one bucket;
- on `T·D·M` a PC without a member is refused, except on the live ticket and config (`NO_MEMBER_ANSWER`), where it is
  let in only to hear `{"enabled": false, "reason": "no_member"}` and never gets a ticket (core §3.2); on `T·M` every
  PC token is refused;
- a member session that hasn't accepted the current member notice gets 403 `consent_required`, except on the routes
  core §4.5 keeps open (`CONSENT_EXEMPT`).

K2 (DECISIONS L25) adds the other kinds of member-api T-AUTH, as path lists checked against the real views:
- `DEVICE_ONLY` (only a PC token works: owner `Token`, owner cookie and staff `Token` are refused) and
  `DEVICE_OR_OWNER` (the legacy mixed task / to-do / leave views: PC or owner). Any other `/api/devices/*` route is
  owner-only: a PC token is refused there. A view that takes `DeviceTokenAuthentication` but is in neither list, or a
  listed path whose view doesn't take it, fails the sweep;
- staff routes (`STAFF_PREFIXES` + `STAFF_PATHS`): only a staff `Token` gets in; an ordinary owner (token or cookie),
  a PC and a member are refused. A view with `IsAdminUser` outside the staff list, or a staff-listed view without it,
  fails the sweep.

v1.8 (spec v18 §3.13, the "T" column) adds token-only owner routes (`TOKEN_ONLY_PREFIXES`: `/api/drive/`,
`/api/storage/`, `/api/owner/`): only the owner's `Token` gets in. No `SessionAuthentication` (a cookie is never enough),
`IsOwner` in the permissions, and an owner cookie, a staff `Token`, a PC and a member are refused. `PUBLIC_PATHS` under
those prefixes (the Google OAuth callback) take no authentication class at all, so no cookie is ever read there.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Callable
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.db import transaction
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver
from django.urls.converters import IntConverter, UUIDConverter
from rest_framework import exceptions
from rest_framework.authentication import SessionAuthentication
from rest_framework.authtoken.models import Token
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from z_auth.models import User
from z_devices.authentication import IsOwner
from z_devices.models import Device, Member

from . import _probe
from ._testing import Company, make_company, make_session, member_tokens_that_fail
from .authentication import IsMemberActor, IsMemberApp, MemberPrincipal, MemberScopedThrottle, MemberTokenAuthentication
from .models import MemberSession

# member-api §3, route by route (path as Django prints the pattern) -> auth code (member-api §2.1).
ROUTE_KINDS: dict[str, str] = {
    # K2: sign-in and sessions (member-api S1–S9). Later lanes add theirs in the same PR, e.g.
    # "api/live/ticket/": "T·D·M" (K3), "api/push/device/": "T·M" (K7).
    "api/member/auth/code/": "Pub",
    "api/member/auth/verify/": "Pub",
    "api/member/auth/select/": "Pub",
    "api/member/auth/logout/": "M0",
    "api/member/me/": "M",
    "api/member/sessions/": "M",
    "api/member/sessions/sign-out-all/": "M",
    "api/member/sessions/<uuid:session_id>/": "M",
    "api/member/consent/": "M",
    # K3: the live ticket and its cheap config check (member-api X3; Token without session cookies, core §3.1).
    "api/live/ticket/": "T·D·M",
    "api/live/config/": "T·D·M",
    # be-tasks D3 (member-api T1, T2, T3 without place, T5): the one task API.
    "api/tasks/": "T·D·M",
    "api/tasks/<int:task_id>/": "T·D·M",
    "api/tasks/<int:task_id>/action/": "T·D·M",
    "api/tasks/<int:task_id>/chat/": "T·D·M",
    "api/tasks/<int:task_id>/chat/read/": "T·D·M",
    # K7: phone push (member-api X1–X2): a member session or the owner's Token, never a PC.
    "api/push/device/": "T·M",
    "api/push/settings/": "T·M",
    # K8: the public app version check (member-api X5): no credential at all.
    "api/app/version/": "Pub",
    # be-tasks D5/D6 (member-api T3 place, T4 attachments).
    "api/tasks/<int:task_id>/place/": "T·D·M",
    "api/tasks/<int:task_id>/attachments/": "T·D·M",
    "api/tasks/<int:task_id>/attachments/<uuid:file_id>/": "T·D·M",
    # D9 (core C43): the chat link preview: owner Token, a PC with a member, a member session.
    "api/chat/preview/": "T·D·M",
    # v1.8 BE-06 (member-api H1, specs/v18.md §3.13): the member's Home summary, a member session only.
    "api/member/today/": "M",
    # v1.9 BE-08 (specs/v19.md §3.4, §4.5; member-api N1): notes and Secret cards, owner Token, a PC with a member, a
    # member session.
    "api/notes/": "T·D·M",
    "api/notes/<int:note_id>/": "T·D·M",
    "api/notes/<int:note_id>/items/<int:item_id>/": "T·D·M",
    "api/notes/<int:note_id>/state/": "T·D·M",
    "api/notes/<int:note_id>/secret/": "T·D·M",
    "api/notes/<int:note_id>/secret/reveal/": "T·D·M",
    "api/notes/<int:note_id>/secret/log/": "T·D·M",
    # v1.9 BE-09 (specs/v19.md §8.2, §8.5, §18 member-api rows): cloud voice to text and the minutes card. The owner's
    # `api/voice/settings/` takes the owner's Token only (no Member, no Device): it is no ROUTE_KINDS row.
    "api/voice/transcribe/": "T·D·M",
    "api/voice/usage/": "T·D·M",
    # v1.9 BD4 / BD5a (specs/v19.md §3.4, §5, §6): a note's drawing and its files, same callers as the note itself.
    "api/notes/<int:note_id>/ink/": "T·D·M",
    "api/notes/<int:note_id>/ink/thumb/": "T·D·M",
    "api/notes/<int:note_id>/files/": "T·D·M",
    "api/notes/<int:note_id>/files/<uuid:file_id>/": "T·D·M",
    # v1.9 BD8 (specs/v19.md §8.3): the voice command reader (writes nothing but the minutes row).
    "api/voice/command/": "T·D·M",
    # v1.9 BD9 (specs/v19.md §12, L79): the unread badge for the extension and the phones, owner Token or a member
    # session, never a PC (the Windows app has its own counts).
    "api/unread/": "T·M",
    # v1.8 (DECISIONS L76(1), member-api F1–F8, spec v18 §3.5–§3.7): the member's own file routes, Drive included.
    "api/member/chat/files/": "M",
    "api/member/chat/files/shared/": "M",
    "api/member/chat/files/<uuid:file_id>/": "M",
    "api/member/chat/files/<uuid:file_id>/stop/": "M",
    "api/member/chat/files/<uuid:file_id>/ticket/": "M",
    "api/member/chat/files/<uuid:file_id>/thumb/": "M",
    "api/member/chat/files/<uuid:file_id>/drive/session/": "M",
    "api/member/chat/files/<uuid:file_id>/drive/done/": "M",
    "api/member/chat/files/<uuid:file_id>/drive/failed/": "M",
    # v1.8 CHAT-05 (member-api A6 F9, spec v18 §3.8): Drive file search.
    "api/member/chat/files/search/": "M",
    # v2.0 (specs/v20.md V5, V6, V7; member-api W1, W2, P4, P5, C11): a member session only.
    "api/member/work/today/": "M",
    "api/member/work/ask/": "M",
    "api/member/me/hours/": "M",
    "api/member/feedback/": "M",
    "api/member/chat/<int:conversation_id>/report/": "M",
}
# core §3.2: on these T·D·M routes a PC without a member is answered 200 `{"enabled": false, "reason": "no_member"}`
# (it keeps polling) instead of 401/403, and never gets a ticket.
NO_MEMBER_ANSWER: set[str] = {"api/live/ticket/", "api/live/config/"}


def _task_of(company: Company) -> dict[str, Any]:
    """A task company A's owner gave company A's member (company B's member must get 404 on it, every method)."""
    from z_devices.models import Task

    task = Task.objects.filter(owner=company.owner, member=company.member, kind="assigned").first()
    if task is None:
        from z_devices.task_service import Actor, create

        task, _ = create(Actor.for_owner(company.owner), title="Sweep task", who={"member_ids": [company.member.pk]})
    return {"task_id": task.pk}


def _note_of(company: Company) -> dict[str, Any]:
    """A checklist company A's owner shared with the whole team (company B's member must get 404 on it)."""
    from z_notes.models import Note, NoteItem

    note = Note.objects.filter(owner=company.owner, title="Sweep note").first()
    if note is None:
        note = Note.objects.create(owner=company.owner, kind="checklist", title="Sweep note", share_mode="team",
                                   created_by_kind="owner", created_via="dashboard")
        NoteItem.objects.create(note=note, text="Sweep item")
    return {"note_id": note.pk, "item_id": note.items.first().pk}


def _note_id_of(company: Company) -> dict[str, Any]:
    return {"note_id": _note_of(company)["note_id"]}


def _file_of(company: Company) -> dict[str, Any]:
    """A file company A's member registered (company B's member must get 404 on it, every method)."""
    from z_chat import files
    from z_chat.models import ChatFile

    f = ChatFile.objects.filter(owner=company.owner, by_member=company.member).first()
    if f is None:
        data = {"name": "sweep.pdf", "mime": "application/pdf", "size": 10, "local_ref": "sweep"}
        f = files.register(company.owner.pk, company.member.pk, "d1", 25, data)
    return {"file_id": f.pk}


def _group_of(company: Company) -> dict[str, Any]:
    """A group of company A with company A's member in it (company B's member must get 404 on it)."""
    from z_chat import services as chat
    from z_chat.models import Conversation

    conv = Conversation.objects.filter(owner=company.owner, name="Sweep group").first()
    if conv is None:
        conv = chat.create_group(company.owner, "Sweep group", "", [company.member.pk])
    return {"conversation_id": conv.pk}


# Path kwargs for a member route with ids: filled from company A, so company B's member must get 404 (T-AUTH).
ROUTE_IDS: dict[str, Callable[[Company], dict[str, Any]]] = {
    "api/member/sessions/<uuid:session_id>/": lambda c: {
        "session_id": MemberSession.objects.filter(member=c.member).order_by("created_at").first().pk
    },
    "api/tasks/<int:task_id>/": _task_of,
    "api/tasks/<int:task_id>/action/": _task_of,
    "api/tasks/<int:task_id>/chat/": _task_of,
    "api/tasks/<int:task_id>/chat/read/": _task_of,
    "api/tasks/<int:task_id>/place/": _task_of,
    "api/tasks/<int:task_id>/attachments/": _task_of,
    "api/tasks/<int:task_id>/attachments/<uuid:file_id>/": _task_of,  # file_id: a fresh uuid (404 either way)
    "api/notes/<int:note_id>/": _note_id_of,
    "api/notes/<int:note_id>/items/<int:item_id>/": _note_of,
    "api/notes/<int:note_id>/state/": _note_id_of,
    "api/notes/<int:note_id>/secret/": _note_id_of,
    "api/notes/<int:note_id>/secret/reveal/": _note_id_of,
    "api/notes/<int:note_id>/secret/log/": _note_id_of,
    "api/notes/<int:note_id>/ink/": _note_id_of,
    "api/notes/<int:note_id>/ink/thumb/": _note_id_of,
    "api/notes/<int:note_id>/files/": _note_id_of,
    "api/notes/<int:note_id>/files/<uuid:file_id>/": _note_id_of,  # file_id: a fresh uuid (404 either way)
    "api/member/chat/files/<uuid:file_id>/": _file_of,
    "api/member/chat/files/<uuid:file_id>/stop/": _file_of,
    "api/member/chat/files/<uuid:file_id>/ticket/": _file_of,
    "api/member/chat/files/<uuid:file_id>/thumb/": _file_of,
    "api/member/chat/files/<uuid:file_id>/drive/session/": _file_of,
    "api/member/chat/files/<uuid:file_id>/drive/done/": _file_of,
    "api/member/chat/files/<uuid:file_id>/drive/failed/": _file_of,
    "api/member/chat/<int:conversation_id>/report/": _group_of,
}
# core §4.5: the member routes that stay open while a session hasn't accepted the current notice (path -> methods).
CONSENT_EXEMPT: dict[str, set[str]] = {
    "api/member/me/": {"get"},
    "api/member/consent/": {"post"},
    "api/member/auth/logout/": {"post"},
    "api/member/sessions/": {"get"},
    "api/member/sessions/<uuid:session_id>/": {"delete"},
    "api/member/sessions/sign-out-all/": {"post"},
    "api/app/version/": {"get"},
    "api/push/device/": {"delete"},
}

# L25: the PC routes. Only a PC token (`IsDevice`): the Windows app's own calls.
DEVICE_ONLY: set[str] = {
    "api/devices/heartbeat/",
    "api/devices/me/picture/",
    "api/devices/todos/<str:client_id>/",
    "api/devices/chat/",
    "api/devices/chat/direct/",
    "api/devices/chat/people/",
    "api/devices/chat/<int:conversation_id>/",
    "api/devices/chat/<int:conversation_id>/messages/",
    "api/devices/chat/<int:conversation_id>/messages/<int:line_id>/",
    "api/devices/chat/<int:conversation_id>/read/",
    "api/devices/chat/<int:conversation_id>/report/",
    "api/devices/chat/files/",
    "api/devices/chat/files/serve-ticket/",
    "api/devices/chat/files/shared/",
    "api/devices/chat/files/search/",  # v1.8 CHAT-05 (spec v18 §3.8)
    "api/devices/chat/files/<uuid:file_id>/",
    "api/devices/chat/files/<uuid:file_id>/stop/",
    "api/devices/chat/files/<uuid:file_id>/ticket/",
    "api/devices/chat/files/<uuid:file_id>/thumb/",
    "api/devices/chat/files/<uuid:file_id>/drive/session/",
    "api/devices/chat/files/<uuid:file_id>/drive/done/",
    "api/devices/chat/files/<uuid:file_id>/drive/failed/",
    "api/devices/messages/",
    "api/devices/messages/read/",
    "api/devices/feedback/",
    "api/devices/issues/",
    "api/devices/releases/<int:pk>/download/",
    "api/devices/policy/current/",
    "api/devices/policy/blocklist/",
    "api/devices/events/upload/",
    "api/devices/metrics/upload/",
}
# The legacy mixed views (`IsOwnerOrDevice`, tasks R3): a PC or the owner, never a member.
DEVICE_OR_OWNER: set[str] = {
    "api/devices/todos/",
    "api/devices/tasks/",
    "api/devices/tasks/<int:task_id>/",
    "api/devices/tasks/<int:task_id>/action/",
    "api/devices/tasks/<int:task_id>/chat/",
    "api/devices/tasks/<int:task_id>/chat/read/",
    "api/devices/leave/",
}
# L25: the staff routes (`IsAdminUser`): the admin console and the analytics summary.
STAFF_PREFIXES = ("api/admin/",)
STAFF_PATHS: set[str] = {"api/analytics/summary/"}
# v18 §3.13 "T": owner `Token` only (Drive, Storage, owner Today); the public OAuth callback is the one exception.
TOKEN_ONLY_PREFIXES = ("api/drive/", "api/storage/", "api/owner/")
# v18 §3.13 "T" routes that sit under a prefix shared with cookie routes: the owner's Drive file search and the
# browser's move jobs (wave-12 review: neither may take a cookie or a staff token). v1.9 (INT-19 sweep): the owner's
# AI voice switch (specs/v19.md §8.5, owner Token only) sits under the T·D·M `api/voice/` prefix.
TOKEN_ONLY_PATHS: set[str] = {"api/chat/files/search/", "api/chat/files/drive-jobs/", "api/voice/settings/",
                               # v2.0 (specs/v20.md V3, V4): the Business app's approvals, member day and activity.
                               "api/devices/approvals/", "api/devices/members/<int:member_id>/day/",
                               "api/devices/activity/"}
# v1.8 (spec v18 §3.7.3, §3.13 "internal key only"): the relay's loopback broker reads no credential at all (its
# own key header, constant time; nginx 404s `/api/internal/` publicly). Every `api/internal/` route must be here.
PUBLIC_PATHS: set[str] = {"api/drive/callback/", "api/internal/drive/open/"}
INTERNAL_PREFIX = "api/internal/"

MEMBER_KINDS = {"M", "M0", "T·D·M", "T·M"}
MEMBER_ONLY_KINDS = {"M", "M0"}
DEVICE_KINDS = {"T·D·M"}
# member-api M1: the prefix tells the token kind.
MEMBER_PREFIXES = ("api/member/", "api/push/", "api/live/", "api/tasks/", "api/app/version/", "api/chat/preview/",
                   "api/notes/", "api/voice/", "api/unread/")
# Exact routes under a NEVER_MEMBER prefix that a contract change row opens to members (core C43: link preview).
MEMBER_OPENINGS = ("api/chat/preview/",)
# X5 `GET /api/app/version/` is AllowAny and takes no credential at all (member-api §3).
NO_CREDENTIAL = ("api/app/version/",)
NEVER_MEMBER = ("api/devices/", "api/chat/", "api/admin/", "api/auth/", "api/support/", "api/payments/",
                "api/analytics/", "api/marketing/", "admin/", *TOKEN_ONLY_PREFIXES)
METHODS = ("get", "post", "put", "patch", "delete")


@dataclass
class Route:
    path: str
    callback: Any
    cls: type[APIView] | None
    names: dict[str, Any] = field(default_factory=dict)  # kwarg name -> converter (None for a regex group)

    @property
    def methods(self) -> list[str]:
        return [m for m in METHODS if self.cls is not None and hasattr(self.cls, m)]

    def kwargs(self, fill: dict[str, Any] | None = None) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for name, conv in self.names.items():
            if isinstance(conv, IntConverter):
                out[name] = 1
            elif isinstance(conv, UUIDConverter):
                out[name] = uuid.uuid4()
            else:
                out[name] = "x"
        out.update(fill or {})
        return out


def walk(patterns: list[Any], prefix: str = "", names: dict[str, Any] | None = None) -> list[Route]:
    out: list[Route] = []
    for p in patterns:
        here = dict(names or {})
        converters = getattr(p.pattern, "converters", None)
        if converters:
            here.update(converters)
        else:
            regex = getattr(p.pattern, "regex", None)
            for name in (regex.groupindex if regex is not None else {}):
                here.setdefault(name, None)
        if isinstance(p, URLResolver):
            out += walk(p.url_patterns, prefix + str(p.pattern), here)
        elif isinstance(p, URLPattern):
            cls = getattr(p.callback, "cls", None)
            out.append(Route(prefix + str(p.pattern), p.callback,
                             cls if isinstance(cls, type) and issubclass(cls, APIView) else None, here))
    return out


@dataclass
class Classes:
    """The non-member route kinds (L25). `None` in the Sweep = not checked (the engine tests on `_probe`)."""

    device_only: set[str]
    device_or_owner: set[str]
    staff_prefixes: tuple[str, ...]
    staff_paths: set[str]
    token_only_prefixes: tuple[str, ...] = ()
    public_paths: set[str] = field(default_factory=set)
    token_only_paths: set[str] = field(default_factory=set)

    def is_staff(self, path: str) -> bool:
        return path.startswith(self.staff_prefixes) or path in self.staff_paths

    def is_token_only(self, path: str) -> bool:
        if path in self.token_only_paths:
            return True
        return bool(self.token_only_prefixes) and path.startswith(self.token_only_prefixes) \
            and path not in self.public_paths


REAL_CLASSES = Classes(DEVICE_ONLY, DEVICE_OR_OWNER, STAFF_PREFIXES, STAFF_PATHS, TOKEN_ONLY_PREFIXES, PUBLIC_PATHS,
                       TOKEN_ONLY_PATHS)


@dataclass
class Outcome:
    admitted: bool
    user: Any = None
    auth: Any = None
    error: Exception | None = None
    view: Any = None  # the view instance that admitted the caller (its request is set)


def permission_types(permissions: list[Any]) -> set[type]:
    """The permission classes inside `IsOwner | IsMemberActor` style compositions (a NOT is not looked into)."""
    out: set[type] = set()
    stack = list(permissions)
    while stack:
        perm = stack.pop()
        if hasattr(perm, "op1") and hasattr(perm, "op2"):  # DRF's AND / OR
            stack += [perm.op1, perm.op2]
        elif not hasattr(perm, "op1"):
            out.add(type(perm))
    return out


class Sweep:
    """The engine: run against the real URLconf by the tests below, and against `_probe` to prove it catches leaks."""

    def __init__(self, routes: list[Route], kinds: dict[str, str], ids: dict[str, Callable[[Company], dict]],
                 a: Company, b: Company, staff_token: str, failing: dict[str, tuple[str, str]],
                 no_consent_token: str, classes: Classes | None = None,
                 consent_exempt: dict[str, set[str]] | None = None,
                 no_member_answer: set[str] | None = None) -> None:
        self.routes, self.kinds, self.ids = routes, kinds, ids
        self.a, self.b, self.staff_token, self.failing = a, b, staff_token, failing
        self.no_consent_token, self.classes = no_consent_token, classes
        self.consent_exempt = CONSENT_EXEMPT if consent_exempt is None else consent_exempt
        self.no_member_answer = NO_MEMBER_ANSWER if no_member_answer is None else no_member_answer
        self.factory = APIRequestFactory()
        self.problems: list[str] = []

    # --- callers ------------------------------------------------------------------------------------------------

    def creds(self) -> dict[str, tuple[str | None, Any]]:
        """kind -> (Authorization header or None, session user or None)."""
        a = self.a
        out: dict[str, tuple[str | None, Any]] = {
            "none": (None, None),
            "owner_token": (f"Token {a.owner_token}", None),
            "owner_session": (None, a.owner),
            "staff_token": (f"Token {self.staff_token}", None),
            "device": (f"Device {a.device_token}", None),
            "bare_device": (f"Device {a.bare_device_token}", None),
            "member": (f"Member {a.member_token}", None),
            "member_other": (f"Member {self.b.member_token}", None),
            "member_no_consent": (f"Member {self.no_consent_token}", None),
        }
        for kind, (token, _code) in self.failing.items():
            out[kind] = (f"Member {token}", None)
        return out

    def _request(self, method: str, route: Route, header: str | None, user: Any, kwargs: dict[str, Any]) -> Any:
        extra = {"HTTP_AUTHORIZATION": header} if header else {}
        body = {"data": "{}", "content_type": "application/json"} if method in ("post", "put", "patch") else {}
        request = self.factory.generic(method.upper(), "/" + route.path, **body, **extra)
        request.user = user or AnonymousUser()  # what AuthenticationMiddleware would set from a session cookie
        return request

    def admit(self, method: str, route: Route, header: str | None, user: Any, kwargs: dict[str, Any]) -> Outcome:
        """The view's own authentication + permission step only; the handler never runs."""
        assert route.cls is not None
        view = route.cls(**getattr(route.callback, "view_initkwargs", {}))
        view.args, view.kwargs, view.headers, view.format_kwarg = (), kwargs, {}, None
        request = view.initialize_request(self._request(method, route, header, user, kwargs), **kwargs)
        view.request = request
        try:
            view.perform_authentication(request)
            view.check_permissions(request)
        except (exceptions.NotAuthenticated, exceptions.AuthenticationFailed, exceptions.PermissionDenied) as exc:
            return Outcome(False, error=exc)
        return Outcome(True, request.user, request.auth, view=view)

    def dispatch(self, method: str, route: Route, header: str | None, user: Any, kwargs: dict[str, Any]) -> Any:
        return route.callback(self._request(method, route, header, user, kwargs), **kwargs)

    def refused(self, label: str, method: str, route: Route, header: str | None, user: Any,
                kwargs: dict[str, Any], code: str | None = None) -> None:
        """The caller must be refused, and the full view must answer 401/403 (with `code` when given)."""
        out = self.admit(method, route, header, user, kwargs)
        if out.admitted:
            self.problems.append(f"{label}: {method.upper()} {route.path} admitted ({out.user!r})")
            return
        response = self.dispatch(method, route, header, user, kwargs)
        if response.status_code not in (401, 403):
            self.problems.append(f"{label}: {method.upper()} {route.path} -> {response.status_code}, not 401/403")
            return
        if code is not None:
            got = getattr(response, "data", {}) or {}
            if response.status_code != 401 or got.get("code") != code:
                self.problems.append(f"{label}: {method.upper()} {route.path} -> {response.status_code} {got!r}, "
                                     f"wanted 401 code={code}")

    def consent_refused(self, method: str, route: Route, header: str | None, kwargs: dict[str, Any]) -> None:
        """A member who hasn't accepted the current notice: 403 `consent_required` (core §4.5)."""
        out = self.admit(method, route, header, None, kwargs)
        if out.admitted:
            self.problems.append(f"member_no_consent: {method.upper()} {route.path} admitted a member who hasn't "
                                 f"accepted the member notice")
            return
        response = self.dispatch(method, route, header, None, kwargs)
        got = getattr(response, "data", {}) or {}
        if response.status_code != 403 or got.get("code") != "consent_required":
            self.problems.append(f"member_no_consent: {method.upper()} {route.path} -> {response.status_code} "
                                 f"{got!r}, wanted 403 code=consent_required")

    def no_member(self, method: str, route: Route, header: str | None, kwargs: dict[str, Any]) -> None:
        """A PC without a member on the live ticket / config: 200 `enabled: false`, `no_member`, no ticket (core §3.2)."""
        response = self.dispatch(method, route, header, None, kwargs)
        got = getattr(response, "data", {}) or {}
        if (response.status_code != 200 or got.get("enabled") is not False or got.get("reason") != "no_member"
                or "ticket" in got):
            self.problems.append(f"bare_device: {method.upper()} {route.path} -> {response.status_code} {got!r}, "
                                 f"wanted 200 enabled=false reason=no_member and no ticket")

    def admitted(self, label: str, method: str, route: Route, out: Outcome) -> None:
        if not out.admitted:
            self.problems.append(f"{label}: {method.upper()} {route.path} refused ({out.error!r})")

    def not_found(self, label: str, method: str, route: Route, header: str | None, user: Any,
                  kwargs: dict[str, Any]) -> None:
        """Another company's caller on this company's ids: 404 for every method. The call runs in a savepoint that is
        always rolled back, so a handler that writes before checking ownership leaves the fixtures as they were."""
        try:
            with transaction.atomic():
                try:
                    response = self.dispatch(method, route, header, user, kwargs)
                finally:
                    transaction.set_rollback(True)
        except Exception as exc:  # a handler that blows up is a problem too, not a crash of the whole sweep
            self.problems.append(f"{label}: {method.upper()} {route.path} with company A's ids raised {exc!r}, "
                                 f"wanted 404")
            return
        if response.status_code != 404:
            self.problems.append(f"{label}: {method.upper()} {route.path} with company A's ids -> "
                                 f"{response.status_code}, wanted 404")

    def member_throttles(self, method: str, route: Route, out: Outcome) -> None:
        """A member call is throttled per member only (member-api M4). DRF's user/scoped throttles key on
        `request.user.pk`, None for every member: one bucket for all members of all companies."""
        if not out.admitted or out.view is None:
            return
        for throttle in out.view.get_throttles():
            if not isinstance(throttle, MemberScopedThrottle):
                self.problems.append(f"member: {method.upper()} {route.path} is throttled by "
                                     f"{type(throttle).__name__}, not MemberScopedThrottle (shared 'None' bucket)")

    # --- the checks -----------------------------------------------------------------------------------------------

    def static(self) -> None:
        """Every view that takes a member token is listed, in a member place; listed rows exist; member routes are
        DRF views (so this sweep sees them)."""
        seen = set()
        for route in self.routes:
            seen.add(route.path)
            if route.cls is None:
                if route.path.startswith(MEMBER_PREFIXES):
                    self.problems.append(f"{route.path}: a member-prefix route that is not a DRF view")
                continue
            view = route.cls(**getattr(route.callback, "view_initkwargs", {}))
            takes_member = any(isinstance(a, MemberTokenAuthentication) for a in view.get_authenticators())
            kind = self.kinds.get(route.path)
            if takes_member and kind not in MEMBER_KINDS:
                self.problems.append(f"{route.path}: takes a Member token but is not in ROUTE_KINDS "
                                     f"as M/M0/T·D·M/T·M (silent opening)")
            never = route.path.startswith(NEVER_MEMBER) and route.path not in MEMBER_OPENINGS
            if takes_member and (never or not route.path.startswith(MEMBER_PREFIXES)):
                self.problems.append(f"{route.path}: takes a Member token outside the member prefixes")
            if kind in MEMBER_KINDS and not takes_member:
                self.problems.append(f"{route.path}: listed as {kind} but has no MemberTokenAuthentication")
            member_place = kind in MEMBER_KINDS or (route.path.startswith(MEMBER_PREFIXES)
                                                    and not route.path.startswith(NO_CREDENTIAL))
            if member_place and any(isinstance(a, SessionAuthentication) for a in view.get_authenticators()):
                self.problems.append(f"{route.path}: has SessionAuthentication on a member route "
                                     f"(a cookie would act as the owner)")
            if kind in MEMBER_KINDS:
                if route.names and route.path not in self.ids:
                    self.problems.append(f"{route.path}: a {kind} route with path ids but no ROUTE_IDS row "
                                         f"(the other company's 404 would go unchecked)")
                if not permission_types(view.get_permissions()) & {IsMemberApp, IsMemberActor}:
                    self.problems.append(f"{route.path}: a {kind} route without IsMemberApp or IsMemberActor "
                                         f"in its permissions")
        for path in self.kinds:
            if path not in seen:
                self.problems.append(f"ROUTE_KINDS lists {path}, which is not a route")
        if self.classes is not None:
            self.static_classes(seen)

    def static_classes(self, seen: set[str]) -> None:
        """L25: every PC route and every staff route is in its list, and every listed path is that kind."""
        from rest_framework.permissions import IsAdminUser

        from z_devices.authentication import DeviceTokenAuthentication

        c = self.classes
        assert c is not None
        device_listed = c.device_only | c.device_or_owner
        for route in self.routes:
            if route.cls is None:
                continue
            view = route.cls(**getattr(route.callback, "view_initkwargs", {}))
            takes_device = any(isinstance(a, DeviceTokenAuthentication) for a in view.get_authenticators())
            if takes_device and self.kinds.get(route.path) not in MEMBER_KINDS and route.path not in device_listed:
                self.problems.append(f"{route.path}: takes a PC token but is in neither DEVICE_ONLY nor "
                                     f"DEVICE_OR_OWNER")
            if route.path in device_listed and not takes_device:
                self.problems.append(f"{route.path}: listed as a PC route but takes no PC token")
            staff_view = IsAdminUser in permission_types(view.get_permissions())
            if staff_view and not c.is_staff(route.path):
                self.problems.append(f"{route.path}: a staff view (IsAdminUser) outside the staff path lists")
            if c.is_staff(route.path) and not staff_view:
                self.problems.append(f"{route.path}: on the staff path list but not an IsAdminUser view")
            if c.is_token_only(route.path):
                if any(isinstance(a, SessionAuthentication) for a in view.get_authenticators()):
                    self.problems.append(f"{route.path}: a token-only owner route with SessionAuthentication "
                                         f"(a cookie would be enough)")
                if not any(issubclass(t, IsOwner) for t in permission_types(view.get_permissions())):
                    self.problems.append(f"{route.path}: a token-only owner route without IsOwner")
            if route.path in c.public_paths and view.get_authenticators():
                self.problems.append(f"{route.path}: a public path with authentication classes (it would read a "
                                     f"cookie or a token)")
        for path in sorted(device_listed | c.staff_paths | c.public_paths | c.token_only_paths):
            if path not in seen:
                self.problems.append(f"{path}: listed as a PC or staff route, but it is not a route")

    def dynamic(self) -> None:
        creds = self.creds()
        member_kinds = ["member", "member_other", "member_no_consent", *self.failing]
        for route in self.routes:
            if route.cls is None:
                continue
            kind = self.kinds.get(route.path)
            fill = self.ids[route.path](self.a) if route.path in self.ids else None
            kwargs = route.kwargs(fill)
            for method in route.methods:
                anon = self.admit(method, route, None, None, kwargs)
                outcomes = {k: self.admit(method, route, *creds[k], kwargs) for k in creds}

                # A member token is honoured only where ROUTE_KINDS says so.
                if kind not in MEMBER_KINDS:
                    for k in member_kinds:
                        out = outcomes[k]
                        if isinstance(out.auth, MemberSession) or isinstance(out.user, MemberPrincipal):
                            self.problems.append(f"{k}: {method.upper()} {route.path} authenticated a member")
                        elif out.admitted != anon.admitted:
                            self.problems.append(f"{k}: {method.upper()} {route.path} admitted={out.admitted}, "
                                                 f"anonymous={anon.admitted}")
                    if not anon.admitted:
                        for k in ("member", "member_other"):
                            self.refused(k, method, route, *creds[k], kwargs)
                else:
                    if not outcomes["member"].admitted:
                        self.problems.append(f"member: {method.upper()} {route.path} refused a valid member")
                    if method in self.consent_exempt.get(route.path, set()):
                        self.admitted("member_no_consent", method, route, outcomes["member_no_consent"])
                    else:
                        self.consent_refused(method, route, creds["member_no_consent"][0], kwargs)
                    for k, (_token, code) in self.failing.items():
                        self.refused(k, method, route, *creds[k], kwargs, code=code)
                    if fill:
                        self.not_found("member_other", method, route, *creds["member_other"], kwargs)
                    self.member_throttles(method, route, outcomes["member"])
                    if kind == "T·D·M" and route.path in self.no_member_answer:
                        self.no_member(method, route, creds["bare_device"][0], kwargs)
                    elif kind == "T·D·M":
                        self.refused("bare_device", method, route, *creds["bare_device"], kwargs)
                    if kind == "T·M":
                        for k in ("device", "bare_device"):
                            self.refused(k, method, route, *creds[k], kwargs)

                # Member-only routes refuse every other kind of caller (and Device / owner on /api/member/*).
                if kind in MEMBER_ONLY_KINDS or (route.path.startswith("api/member/") and kind != "Pub"):
                    for k in ("owner_token", "owner_session", "staff_token", "device", "bare_device"):
                        self.refused(k, method, route, *creds[k], kwargs)

                # A PC token is honoured only under /api/devices/ and on T·D·M routes (member-api M1).
                if not route.path.startswith("api/devices/") and kind not in DEVICE_KINDS:
                    for k in ("device", "bare_device"):
                        if isinstance(outcomes[k].auth, Device):
                            self.problems.append(f"{k}: {method.upper()} {route.path} authenticated a PC")

                # An ordinary owner token gets nothing more than an anonymous caller on staff routes.
                if route.path.startswith("api/admin/") and outcomes["owner_token"].admitted and not anon.admitted:
                    self.problems.append(f"owner_token: {method.upper()} {route.path} admitted a non-staff owner")

                if self.classes is not None and not anon.admitted:
                    self.dynamic_classes(method, route, creds, outcomes, kwargs)

    def dynamic_classes(self, method: str, route: Route, creds: dict[str, tuple[str | None, Any]],
                        outcomes: dict[str, Outcome], kwargs: dict[str, Any]) -> None:
        """L25: who gets into PC-only, legacy mixed, owner-only `/api/devices/*` and staff routes."""
        c = self.classes
        assert c is not None
        path = route.path
        if path in c.device_only:
            self.admitted("device", method, route, outcomes["device"])
            for k in ("owner_token", "owner_session", "staff_token"):
                self.refused(k, method, route, *creds[k], kwargs)
        elif path in c.device_or_owner:
            for k in ("device", "owner_token"):
                self.admitted(k, method, route, outcomes[k])
        elif path.startswith("api/devices/") and self.kinds.get(path) not in MEMBER_KINDS:
            for k in ("device", "bare_device"):  # owner-only: a PC token never gets in
                self.refused(k, method, route, *creds[k], kwargs)
        if c.is_staff(path):
            self.admitted("staff_token", method, route, outcomes["staff_token"])
            for k in ("owner_token", "owner_session", "device", "bare_device"):
                self.refused(k, method, route, *creds[k], kwargs)
        if c.is_token_only(path):
            self.admitted("owner_token", method, route, outcomes["owner_token"])
            for k in ("owner_session", "staff_token", "device", "bare_device", "member"):
                self.refused(k, method, route, *creds[k], kwargs)

    def run(self) -> list[str]:
        self.static()
        self.dynamic()
        return self.problems


class _SweepCase(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.a = make_company("acme")
        cls.b = make_company("other")
        staff = User.objects.create_user("staff@zinwe.io", "pw-12345678", is_staff=True)
        cls.staff_token = Token.objects.create(user=staff).key
        cls.failing = member_tokens_that_fail("sweep")
        # Company A's member on a second phone that hasn't accepted the member notice yet (core §4.5).
        _, cls.no_consent_token = make_session(cls.a.member, consent_version="", consent_at=None)

    def sweep(self, routes: list[Route], kinds: dict[str, str], ids: dict[str, Callable] | None = None,
              classes: Classes | None = None, consent_exempt: dict[str, set[str]] | None = None,
              no_member_answer: set[str] | None = None) -> Sweep:
        return Sweep(routes, kinds, ids or {}, self.a, self.b, self.staff_token, self.failing, self.no_consent_token,
                     classes, consent_exempt, no_member_answer)


class AuthSweepTests(_SweepCase):
    """The real URLconf."""

    def test_every_route_refuses_callers_it_does_not_serve(self) -> None:
        routes = walk(get_resolver().url_patterns)
        self.assertGreater(len([r for r in routes if r.cls is not None]), 200)  # the walk really found the API
        problems = self.sweep(routes, ROUTE_KINDS, ROUTE_IDS, REAL_CLASSES).run()
        self.assertEqual(problems, [], "\n".join(problems))

    def test_no_view_takes_a_member_token_unless_listed(self) -> None:
        sweep = self.sweep(walk(get_resolver().url_patterns), ROUTE_KINDS, ROUTE_IDS, REAL_CLASSES)
        sweep.static()
        self.assertEqual(sweep.problems, [], "\n".join(sweep.problems))

    def test_a_live_route_that_gives_a_pc_without_a_member_a_ticket_is_flagged(self) -> None:
        from rest_framework.response import Response

        from z_live.views import TicketView

        def leaky_post(view: Any, request: Any) -> Any:
            return Response({"enabled": True, "ticket": "x"})

        routes = [r for r in walk(get_resolver().url_patterns) if r.path.startswith("api/live/")]
        with self.settings(ZINWE_LIVE_DEFAULT="on"), mock.patch.object(TicketView, "post", leaky_post):
            problems = self.sweep(routes, ROUTE_KINDS, ROUTE_IDS).run()
        self.assertTrue(any(p.startswith("bare_device: POST api/live/ticket/") for p in problems), problems)
        # Without the exception the same route must refuse the bare PC outright (the default T·D·M rule).
        problems = self.sweep(routes, ROUTE_KINDS, ROUTE_IDS, no_member_answer=set()).run()
        self.assertTrue(any(p.startswith("bare_device: POST api/live/ticket/ admitted") for p in problems), problems)

    def test_member_auth_is_never_a_default(self) -> None:
        from django.conf import settings

        defaults = settings.REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"]
        self.assertNotIn("z_apps.authentication.MemberTokenAuthentication", defaults)
        self.assertNotIn("z_devices.authentication.DeviceTokenAuthentication", defaults)


class SweepEngineTests(_SweepCase):
    """The engine itself, on test-only member views (`_probe`), so the sweep is proven to catch what it claims."""

    KINDS = {"api/member/probe/": "M", "api/member/probe/<int:item_id>/": "M", "api/tasks/probe/": "T·D·M",
             "api/push/probe/": "T·M"}
    IDS = {"api/member/probe/<int:item_id>/": lambda c: {"item_id": c.member.pk}}

    def test_probe_routes_pass(self) -> None:
        problems = self.sweep(walk(_probe.urlpatterns), self.KINDS, self.IDS).run()
        self.assertEqual(problems, [], "\n".join(problems))

    def test_an_unlisted_member_view_is_flagged(self) -> None:
        problems = self.sweep(walk(_probe.urlpatterns_with_leak), self.KINDS, self.IDS).run()
        leak = [p for p in problems if p.startswith("api/devices/leaky/")]
        self.assertTrue(any("not in ROUTE_KINDS" in p for p in leak), problems)
        self.assertTrue(any("outside the member prefixes" in p for p in leak), problems)
        self.assertTrue(any("member: GET api/devices/leaky/ authenticated a member" in p for p in problems), problems)

    def test_a_member_route_missing_from_route_kinds_is_flagged(self) -> None:
        kinds = {k: v for k, v in self.KINDS.items() if k != "api/tasks/probe/"}
        problems = self.sweep(walk(_probe.urlpatterns), kinds, self.IDS).run()
        self.assertTrue(any(p.startswith("api/tasks/probe/: takes a Member token") for p in problems), problems)

    def test_a_stale_route_kinds_row_is_flagged(self) -> None:
        problems = self.sweep(walk(_probe.urlpatterns), {**self.KINDS, "api/member/gone/": "M"}, self.IDS).run()
        self.assertIn("ROUTE_KINDS lists api/member/gone/, which is not a route", problems)

    def test_another_companys_member_gets_404_on_id_routes(self) -> None:
        # Break the probe's ownership check: the sweep must notice company B reading company A's object.
        from rest_framework.response import Response

        def leaky_get(view: Any, request: Any, item_id: int | None = None) -> Any:
            return Response({"item_id": item_id})

        with mock.patch.object(_probe.MemberProbe, "get", leaky_get):
            problems = self.sweep(walk(_probe.urlpatterns), self.KINDS, self.IDS).run()
        self.assertIn("member_other: GET api/member/probe/<int:item_id>/ with company A's ids -> 200, wanted 404",
                      problems)

    def test_walk_fills_path_kwargs(self) -> None:
        route = next(r for r in walk(_probe.urlpatterns) if r.path == "api/member/probe/<int:item_id>/")
        self.assertEqual(route.kwargs(), {"item_id": 1})
        self.assertEqual(route.methods, ["get", "delete"])

    def test_a_leaky_write_on_an_id_route_is_caught_and_rolled_back(self) -> None:
        # GET checks ownership, DELETE doesn't (and writes): the 404 rule holds for every method, and the leaky
        # write is undone by the sweep's savepoint.
        from rest_framework.response import Response

        def leaky_delete(view: Any, request: Any, item_id: int | None = None) -> Any:
            Member.objects.filter(pk=item_id).update(name="leaked")
            return Response(status=204)

        with mock.patch.object(_probe.MemberProbe, "delete", leaky_delete):
            problems = self.sweep(walk(_probe.urlpatterns), self.KINDS, self.IDS).run()
        self.assertIn("member_other: DELETE api/member/probe/<int:item_id>/ with company A's ids -> 204, wanted 404",
                      problems)
        self.assertFalse(any(p.startswith("member_other: GET") for p in problems), problems)
        self.assertEqual(Member.objects.get(pk=self.a.member.pk).name, self.a.member.name)

    def test_a_handler_that_raises_for_the_other_company_is_a_problem(self) -> None:
        def broken_get(view: Any, request: Any, item_id: int | None = None) -> Any:
            raise KeyError("boom")

        with mock.patch.object(_probe.MemberProbe, "get", broken_get):
            problems = self.sweep(walk(_probe.urlpatterns), self.KINDS, self.IDS).run()
        self.assertTrue(any(p.startswith("member_other: GET api/member/probe/<int:item_id>/ with company A's ids "
                                         "raised KeyError") for p in problems), problems)

    def test_a_member_id_route_without_route_ids_is_flagged(self) -> None:
        problems = self.sweep(walk(_probe.urlpatterns), self.KINDS, {}).run()
        self.assertIn("api/member/probe/<int:item_id>/: a M route with path ids but no ROUTE_IDS row "
                      "(the other company's 404 would go unchecked)", problems)

    def test_a_tdm_route_that_admits_a_pc_without_a_member_is_flagged(self) -> None:
        from rest_framework.permissions import IsAuthenticated

        with mock.patch.object(_probe.MixedProbe, "permission_classes", [IsAuthenticated]):
            problems = self.sweep(walk(_probe.urlpatterns), self.KINDS, self.IDS).run()
        self.assertTrue(any(p.startswith("bare_device: GET api/tasks/probe/ admitted") for p in problems), problems)
        self.assertIn("api/tasks/probe/: a T·D·M route without IsMemberApp or IsMemberActor in its permissions",
                      problems)

    def test_a_tm_route_that_takes_a_pc_token_is_flagged(self) -> None:
        from z_devices.authentication import DeviceTokenAuthentication, IsOwner
        from rest_framework.authentication import TokenAuthentication

        with mock.patch.object(_probe.OwnerOrMemberProbe, "authentication_classes",
                               [TokenAuthentication, DeviceTokenAuthentication, MemberTokenAuthentication]), \
                mock.patch.object(_probe.OwnerOrMemberProbe, "permission_classes", [IsOwner | IsMemberActor]):
            problems = self.sweep(walk(_probe.urlpatterns), self.KINDS, self.IDS).run()
        self.assertTrue(any(p.startswith("device: GET api/push/probe/ admitted") for p in problems), problems)

    def test_session_auth_on_a_member_route_is_flagged(self) -> None:
        classes = [*_probe.MixedProbe.authentication_classes, SessionAuthentication]
        with mock.patch.object(_probe.MixedProbe, "authentication_classes", classes):
            problems = self.sweep(walk(_probe.urlpatterns), self.KINDS, self.IDS).run()
        self.assertIn("api/tasks/probe/: has SessionAuthentication on a member route (a cookie would act as the owner)",
                      problems)

    def test_session_auth_anywhere_under_a_member_prefix_is_flagged(self) -> None:
        # Not listed at all, and no member token: still a cookie route in a member place.
        from rest_framework.permissions import AllowAny
        from rest_framework.response import Response
        from rest_framework.views import APIView as _APIView
        from django.urls import path

        class CookieView(_APIView):
            authentication_classes = [SessionAuthentication]
            permission_classes = [AllowAny]

            def get(self, request: Any) -> Any:
                return Response({})

        routes = walk([path("api/member/cookie/", CookieView.as_view())])
        problems = self.sweep(routes, {}, {}).run()
        self.assertIn("api/member/cookie/: has SessionAuthentication on a member route "
                      "(a cookie would act as the owner)", problems)

    def test_a_member_route_with_a_user_keyed_throttle_is_flagged(self) -> None:
        from rest_framework.throttling import ScopedRateThrottle

        with mock.patch.object(_probe.MemberProbe, "throttle_classes", [ScopedRateThrottle]):
            problems = self.sweep(walk(_probe.urlpatterns), self.KINDS, self.IDS).run()
        self.assertIn("member: GET api/member/probe/ is throttled by ScopedRateThrottle, not MemberScopedThrottle "
                      "(shared 'None' bucket)", problems)


class SweepConsentAndClassTests(_SweepCase):
    """The K2 additions to the engine: the consent gate (core §4.5) and the PC / staff path lists (L25)."""

    KINDS = SweepEngineTests.KINDS
    IDS = SweepEngineTests.IDS

    def test_a_member_route_without_the_consent_gate_is_flagged(self) -> None:
        with mock.patch.object(_probe.MemberProbe, "permission_classes", [IsMemberApp]):
            problems = self.sweep(walk(_probe.urlpatterns), self.KINDS, self.IDS).run()
        self.assertIn("member_no_consent: GET api/member/probe/ admitted a member who hasn't accepted the member "
                      "notice", problems)

    def test_an_exempt_route_must_stay_open(self) -> None:
        problems = self.sweep(walk(_probe.urlpatterns), self.KINDS, self.IDS,
                              consent_exempt={"api/member/probe/": {"get"}}).run()
        self.assertTrue(any(p.startswith("member_no_consent: GET api/member/probe/ refused") for p in problems),
                        problems)

    def _views(self) -> dict[str, Any]:
        from rest_framework.authentication import TokenAuthentication
        from rest_framework.permissions import IsAdminUser, IsAuthenticated
        from rest_framework.response import Response as R

        from z_devices.authentication import DeviceTokenAuthentication, IsDevice

        def view(auth: list, perms: list) -> Any:
            return type("V", (APIView,), {"authentication_classes": auth, "permission_classes": perms,
                                          "get": lambda self, request: R({})}).as_view()

        return {
            "pc": view([DeviceTokenAuthentication], [IsDevice]),
            "pc_or_anyone": view([DeviceTokenAuthentication, TokenAuthentication], [IsAuthenticated]),
            "staff": view([TokenAuthentication], [IsAdminUser]),
            "loose_staff": view([TokenAuthentication], [IsAuthenticated]),
        }

    def run_classes(self, patterns: list[Any], classes: Classes) -> list[str]:
        return self.sweep(walk(patterns), {}, {}, classes).run()

    def test_a_pc_route_missing_from_the_lists_is_flagged(self) -> None:
        from django.urls import path

        v = self._views()
        problems = self.run_classes([path("api/devices/pc-probe/", v["pc"])], Classes(set(), set(), (), set()))
        self.assertIn("api/devices/pc-probe/: takes a PC token but is in neither DEVICE_ONLY nor DEVICE_OR_OWNER",
                      problems)

    def test_a_listed_pc_route_must_take_a_pc_token_and_admit_one(self) -> None:
        from django.urls import path

        v = self._views()
        problems = self.run_classes([path("api/devices/x/", v["staff"])],
                                    Classes({"api/devices/x/"}, set(), (), set()))
        self.assertIn("api/devices/x/: listed as a PC route but takes no PC token", problems)
        self.assertTrue(any(p.startswith("device: GET api/devices/x/ refused") for p in problems), problems)
        problems = self.run_classes([], Classes({"api/devices/gone/"}, set(), (), set()))
        self.assertIn("api/devices/gone/: listed as a PC or staff route, but it is not a route", problems)

    def test_a_pc_only_route_that_takes_an_owner_token_is_flagged(self) -> None:
        from django.urls import path

        v = self._views()
        problems = self.run_classes([path("api/devices/pc-probe/", v["pc_or_anyone"])],
                                    Classes({"api/devices/pc-probe/"}, set(), (), set()))
        self.assertTrue(any(p.startswith("owner_token: GET api/devices/pc-probe/ admitted") for p in problems),
                        problems)

    def test_an_owner_only_devices_route_that_takes_a_pc_token_is_flagged(self) -> None:
        from django.urls import path

        v = self._views()
        problems = self.run_classes([path("api/devices/owner-x/", v["pc_or_anyone"])],
                                    Classes(set(), set(), (), set()))
        self.assertTrue(any(p.startswith("device: GET api/devices/owner-x/ admitted") for p in problems), problems)

    def test_staff_routes(self) -> None:
        from django.urls import path

        v = self._views()
        classes = Classes(set(), set(), ("api/admin/",), set())
        problems = self.run_classes([path("api/admin/ok/", v["staff"])], classes)
        self.assertEqual(problems, [], problems)
        problems = self.run_classes([path("api/staffy/", v["staff"])], classes)
        self.assertIn("api/staffy/: a staff view (IsAdminUser) outside the staff path lists", problems)
        problems = self.run_classes([path("api/admin/loose/", v["loose_staff"])], classes)
        self.assertIn("api/admin/loose/: on the staff path list but not an IsAdminUser view", problems)
        self.assertTrue(any(p.startswith("owner_token: GET api/admin/loose/ admitted") for p in problems), problems)

    # --- v18 §3.13: token-only owner routes and the public OAuth callback ---------------------------------------

    def _owner_views(self) -> dict[str, Any]:
        from rest_framework.authentication import TokenAuthentication
        from rest_framework.permissions import AllowAny, IsAuthenticated
        from rest_framework.response import Response as R

        from z_devices.authentication import IsNotStaff

        def view(auth: list, perms: list) -> Any:
            return type("V", (APIView,), {"authentication_classes": auth, "permission_classes": perms,
                                          "get": lambda self, request: R({})}).as_view()

        return {
            "ok": view([TokenAuthentication], [IsOwner, IsNotStaff]),
            "cookie": view([TokenAuthentication, SessionAuthentication], [IsOwner, IsNotStaff]),
            "loose": view([TokenAuthentication], [IsAuthenticated]),
            "public": view([], [AllowAny]),
            "public_with_auth": view([TokenAuthentication], [AllowAny]),
        }

    def drive_classes(self) -> Classes:
        return Classes(set(), set(), (), set(), ("api/drive/",), {"api/drive/callback/"})

    def test_a_token_only_owner_route_passes(self) -> None:
        from django.urls import path

        v = self._owner_views()
        problems = self.run_classes([path("api/drive/", v["ok"]), path("api/drive/callback/", v["public"])],
                                    self.drive_classes())
        self.assertEqual(problems, [], problems)

    def test_a_cookie_on_a_token_only_route_is_flagged(self) -> None:
        from django.urls import path

        problems = self.run_classes([path("api/drive/", self._owner_views()["cookie"])], self.drive_classes())
        self.assertIn("api/drive/: a token-only owner route with SessionAuthentication (a cookie would be enough)",
                      problems)
        self.assertTrue(any(p.startswith("owner_session: GET api/drive/ admitted") for p in problems), problems)

    def test_a_token_only_route_without_is_owner_is_flagged(self) -> None:
        from django.urls import path

        problems = self.run_classes([path("api/drive/", self._owner_views()["loose"])], self.drive_classes())
        self.assertIn("api/drive/: a token-only owner route without IsOwner", problems)
        self.assertTrue(any(p.startswith("staff_token: GET api/drive/ admitted") for p in problems), problems)

    def test_the_public_callback_reads_no_credential(self) -> None:
        from django.urls import path

        problems = self.run_classes([path("api/drive/callback/", self._owner_views()["public_with_auth"])],
                                    self.drive_classes())
        self.assertIn("api/drive/callback/: a public path with authentication classes (it would read a cookie or a "
                      "token)", problems)
        problems = self.run_classes([], self.drive_classes())
        self.assertIn("api/drive/callback/: listed as a PC or staff route, but it is not a route", problems)

    def test_a_member_token_under_an_owner_only_prefix_is_flagged(self) -> None:
        from django.urls import path

        from rest_framework.response import Response as R

        member_view = type("V", (APIView,), {"authentication_classes": [MemberTokenAuthentication],
                                             "permission_classes": [IsMemberApp],
                                             "get": lambda self, request: R({})}).as_view()
        problems = self.sweep(walk([path("api/drive/", member_view)]), {}, {}).run()
        self.assertIn("api/drive/: takes a Member token outside the member prefixes", problems)

    def test_every_internal_route_is_listed_and_shut_without_the_key(self) -> None:
        # v1.8 (spec v18 §3.7.3): `/api/internal/` reads no credential (PUBLIC_PATHS) and refuses every caller that
        # lacks the internal key, whatever token it brings; the key is never configured in tests.
        internal = [r for r in walk(get_resolver().url_patterns) if r.path.startswith(INTERNAL_PREFIX)]
        self.assertTrue(internal)
        c = make_company("internal")
        for route in internal:
            self.assertIn(route.path, PUBLIC_PATHS)
            for auth in (None, f"Token {c.owner_token}", f"Device {c.device_token}", f"Member {c.member_token}"):
                headers = {"HTTP_AUTHORIZATION": auth} if auth else {}
                for method in route.methods:
                    r = getattr(self.client, method)("/" + route.path, {}, content_type="application/json",
                                                     **headers)
                    self.assertEqual(r.status_code, 403, (route.path, method, auth))

    def test_owner_token_routes(self) -> None:
        # v1.8 (member-api M1 A6): `/api/owner/*` takes the owner's Token only: a cookie, staff, a PC are refused.
        # (INT-18: be-core18's owner-token class joined be-drive's token-only class; IsCompanyOwner is an IsOwner.)
        from django.urls import path
        from rest_framework.authentication import TokenAuthentication

        from z_devices.authentication import DeviceTokenAuthentication, IsDevice, IsOwner

        from .views_today import IsCompanyOwner

        def view(auth: list, perms: list) -> Any:
            from rest_framework.response import Response as R

            return type("V", (APIView,), {"authentication_classes": auth, "permission_classes": perms,
                                          "get": lambda self, request: R({})}).as_view()

        classes = Classes(set(), set(), (), set(), ("api/owner/",))
        problems = self.run_classes([path("api/owner/ok/", view([TokenAuthentication], [IsCompanyOwner]))], classes)
        self.assertEqual(problems, [], problems)
        problems = self.run_classes([path("api/owner/cookie/", view([TokenAuthentication, SessionAuthentication],
                                                                    [IsOwner]))], classes)
        self.assertIn("api/owner/cookie/: a token-only owner route with SessionAuthentication (a cookie would be "
                      "enough)", problems)
        self.assertTrue(any(p.startswith("owner_session: GET api/owner/cookie/ admitted") for p in problems), problems)
        self.assertTrue(any(p.startswith("staff_token: GET api/owner/cookie/ admitted") for p in problems), problems)
        problems = self.run_classes([path("api/owner/pc/", view([TokenAuthentication, DeviceTokenAuthentication],
                                                                [IsOwner | IsDevice]))], classes)
        self.assertTrue(any(p.startswith("device: GET api/owner/pc/ admitted") for p in problems), problems)


class TokenOnlyPathTests(_SweepCase):
    """Wave-12 review: `GET /api/chat/files/search/` and `GET /api/chat/files/drive-jobs/` are v18 §3.13 "T" routes
    under `/api/chat/`, where other owner routes still take a cookie. TOKEN_ONLY_PATHS holds them to the T rule."""

    def run_classes(self, patterns: list[Any], classes: Classes) -> list[str]:
        return self.sweep(walk(patterns), {}, {}, classes=classes).run()

    def test_the_real_paths_are_listed_and_routes(self) -> None:
        paths = {r.path for r in walk(get_resolver().url_patterns)}
        self.assertTrue(TOKEN_ONLY_PATHS <= paths, TOKEN_ONLY_PATHS - paths)
        self.assertTrue(all(REAL_CLASSES.is_token_only(p) for p in TOKEN_ONLY_PATHS))
        self.assertFalse(REAL_CLASSES.is_token_only("api/chat/files/"))  # the rest of /api/chat/ is not T-only

    def test_a_cookie_or_staff_on_a_listed_path_is_flagged(self) -> None:
        from django.urls import path
        from rest_framework.authentication import TokenAuthentication

        from z_devices.authentication import IsNotStaff, IsOwner

        def view(auth: list, perms: list) -> Any:
            from rest_framework.response import Response as R

            return type("V", (APIView,), {"authentication_classes": auth, "permission_classes": perms,
                                          "get": lambda self, request: R({})}).as_view()

        classes = Classes(set(), set(), (), set(), (), set(), {"api/chat/files/search/"})
        ok = self.run_classes([path("api/chat/files/search/", view([TokenAuthentication], [IsOwner, IsNotStaff]))],
                              classes)
        self.assertEqual(ok, [], ok)
        cookie = self.run_classes([path("api/chat/files/search/", view([TokenAuthentication, SessionAuthentication],
                                                                       [IsOwner, IsNotStaff]))], classes)
        self.assertIn("api/chat/files/search/: a token-only owner route with SessionAuthentication (a cookie would "
                      "be enough)", cookie)
        staff = self.run_classes([path("api/chat/files/search/", view([TokenAuthentication], [IsOwner]))], classes)
        self.assertTrue(any(p.startswith("staff_token: GET api/chat/files/search/ admitted") for p in staff), staff)
        stale = self.run_classes([], Classes(set(), set(), (), set(), (), set(), {"api/chat/files/gone/"}))
        self.assertIn("api/chat/files/gone/: listed as a PC or staff route, but it is not a route", stale)


class MemberThrottleHazardTests(TestCase):
    """Why the sweep insists on MemberScopedThrottle: DRF's scoped throttle keys on `request.user.pk`, which is None
    for every `MemberPrincipal`, so members of different companies would share one bucket."""

    def key(self, throttle: Any, token: str) -> str:
        from types import SimpleNamespace

        from rest_framework.request import Request

        request = Request(APIRequestFactory().get("/api/member/probe/", HTTP_AUTHORIZATION=f"Member {token}"),
                          authenticators=[MemberTokenAuthentication()])
        throttle.scope = "device_tasks"
        return throttle.get_cache_key(request, SimpleNamespace(throttle_scope="device_tasks"))

    def test_scoped_rate_throttle_gives_every_member_the_same_none_bucket(self) -> None:
        from rest_framework.throttling import ScopedRateThrottle

        a, b = make_company("acme"), make_company("other")
        key_a = self.key(ScopedRateThrottle(), a.member_token)
        self.assertEqual(key_a, "throttle_device_tasks_None")
        self.assertEqual(key_a, self.key(ScopedRateThrottle(), b.member_token))

    def test_member_scoped_throttle_keys_per_member(self) -> None:
        a, b = make_company("acme"), make_company("other")
        self.assertEqual(self.key(MemberScopedThrottle(), a.member_token), f"throttle_device_tasks_member-{a.member.pk}")
        self.assertNotEqual(self.key(MemberScopedThrottle(), a.member_token),
                            self.key(MemberScopedThrottle(), b.member_token))
