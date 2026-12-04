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
T·M) and the public `Pub` routes under `/api/member/`. K1 opens no member route, so it is empty; each lane that opens
one (K2 sign-in S1–S9, D3 `/api/tasks/` T1–T5, K3 live X3, K7 push X1–X2, K8 version X5, …) adds its rows here in the
same PR. A view that takes `MemberTokenAuthentication` but is missing from `ROUTE_KINDS` fails the sweep (no silent
openings).
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Callable
from unittest import mock

from django.contrib.auth.models import AnonymousUser
from django.test import TestCase
from django.urls import URLPattern, URLResolver, get_resolver
from django.urls.converters import IntConverter, UUIDConverter
from rest_framework import exceptions
from rest_framework.authtoken.models import Token
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from z_auth.models import User
from z_devices.models import Device

from . import _probe
from ._testing import Company, make_company, member_tokens_that_fail
from .authentication import MemberPrincipal, MemberTokenAuthentication
from .models import MemberSession

# member-api §3, route by route (path as Django prints the pattern) -> auth code (member-api §2.1).
ROUTE_KINDS: dict[str, str] = {
    # K1 opens no route. Rows land here with the lane that builds them, e.g.:
    # "api/member/auth/code/": "Pub", "api/member/auth/logout/": "M0", "api/member/me/": "M",
    # "api/tasks/": "T·D·M", "api/push/device/": "T·M", ...
}
# Path kwargs for a member route with ids: filled from company A, so company B's member must get 404 (T-AUTH).
ROUTE_IDS: dict[str, Callable[[Company], dict[str, Any]]] = {}

MEMBER_KINDS = {"M", "M0", "T·D·M", "T·M"}
MEMBER_ONLY_KINDS = {"M", "M0"}
DEVICE_KINDS = {"T·D·M"}
# member-api M1: the prefix tells the token kind.
MEMBER_PREFIXES = ("api/member/", "api/push/", "api/live/", "api/tasks/", "api/app/version/")
NEVER_MEMBER = ("api/devices/", "api/chat/", "api/admin/", "api/auth/", "api/support/", "api/payments/",
                "api/analytics/", "api/marketing/", "admin/")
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
class Outcome:
    admitted: bool
    user: Any = None
    auth: Any = None
    error: Exception | None = None


class Sweep:
    """The engine: run against the real URLconf by the tests below, and against `_probe` to prove it catches leaks."""

    def __init__(self, routes: list[Route], kinds: dict[str, str], ids: dict[str, Callable[[Company], dict]],
                 a: Company, b: Company, staff_token: str, failing: dict[str, tuple[str, str]]) -> None:
        self.routes, self.kinds, self.ids = routes, kinds, ids
        self.a, self.b, self.staff_token, self.failing = a, b, staff_token, failing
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
        return Outcome(True, request.user, request.auth)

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
            if takes_member and (route.path.startswith(NEVER_MEMBER) or not route.path.startswith(MEMBER_PREFIXES)):
                self.problems.append(f"{route.path}: takes a Member token outside the member prefixes")
            if kind in MEMBER_KINDS and not takes_member:
                self.problems.append(f"{route.path}: listed as {kind} but has no MemberTokenAuthentication")
        for path in self.kinds:
            if path not in seen:
                self.problems.append(f"ROUTE_KINDS lists {path}, which is not a route")

    def dynamic(self) -> None:
        creds = self.creds()
        member_kinds = ["member", "member_other", *self.failing]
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
                    for k, (_token, code) in self.failing.items():
                        self.refused(k, method, route, *creds[k], kwargs, code=code)
                    if fill and method == "get":
                        response = self.dispatch(method, route, *creds["member_other"], kwargs)
                        if response.status_code != 404:
                            self.problems.append(f"member_other: GET {route.path} with company A's ids -> "
                                                 f"{response.status_code}, wanted 404")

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

    def sweep(self, routes: list[Route], kinds: dict[str, str], ids: dict[str, Callable] | None = None) -> Sweep:
        return Sweep(routes, kinds, ids or {}, self.a, self.b, self.staff_token, self.failing)


class AuthSweepTests(_SweepCase):
    """The real URLconf."""

    def test_every_route_refuses_callers_it_does_not_serve(self) -> None:
        routes = walk(get_resolver().url_patterns)
        self.assertGreater(len([r for r in routes if r.cls is not None]), 200)  # the walk really found the API
        problems = self.sweep(routes, ROUTE_KINDS, ROUTE_IDS).run()
        self.assertEqual(problems, [], "\n".join(problems))

    def test_no_view_takes_a_member_token_unless_listed(self) -> None:
        sweep = self.sweep(walk(get_resolver().url_patterns), ROUTE_KINDS, ROUTE_IDS)
        sweep.static()
        self.assertEqual(sweep.problems, [], "\n".join(sweep.problems))

    def test_member_auth_is_never_a_default(self) -> None:
        from django.conf import settings

        defaults = settings.REST_FRAMEWORK["DEFAULT_AUTHENTICATION_CLASSES"]
        self.assertNotIn("z_apps.authentication.MemberTokenAuthentication", defaults)
        self.assertNotIn("z_devices.authentication.DeviceTokenAuthentication", defaults)


class SweepEngineTests(_SweepCase):
    """The engine itself, on test-only member views (`_probe`), so the sweep is proven to catch what it claims."""

    KINDS = {"api/member/probe/": "M", "api/member/probe/<int:item_id>/": "M", "api/tasks/probe/": "T·D·M"}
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
        self.assertEqual(route.methods, ["get"])
