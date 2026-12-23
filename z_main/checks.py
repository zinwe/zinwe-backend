"""
v2.0 LEGAL-06 (specs/v20.md V14): the two legal versions are dates, checked at start-up (`manage.py check`, every
`migrate` and deploy).

- `ZINWE_LEGAL_VERSION` (a code constant, `config/settings.py`): the Terms / Privacy / Refund / Cookie / Disclaimer /
  Acceptable Use date owners accept. Bumping it asks every owner once ("We updated our terms", dashboard and the
  Business app: `GET /api/auth/me/` `terms.needs_acceptance` + `POST /api/auth/terms/accept/`).
- `ZINWE_MEMBER_CONSENT_VERSION` (env, set by the lead at R4): the member notice date. Bumping it re-asks every phone
  and member-web session once (core §4.5, `z_apps.consent.ConsentGate`).

A typo in the env value would re-ask every member for a version no notice carries, and an empty value turns the
member consent gate off, so both are caught here before the server starts. Nothing here changes either value.
"""
from __future__ import annotations

from datetime import date
from typing import Any

from django.conf import settings
from django.core.checks import Error, Warning, register


def _is_date(value: str) -> bool:
    if len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


@register()
def legal_versions(app_configs: Any = None, **kwargs: Any) -> list[Any]:
    out: list[Any] = []
    legal = getattr(settings, "ZINWE_LEGAL_VERSION", "")
    if not isinstance(legal, str) or not _is_date(legal):
        out.append(Error(
            f"ZINWE_LEGAL_VERSION must be a date like 2026-12-20, not {legal!r}.",
            hint="It is a code constant in config/settings.py: the day the legal texts go live.",
            id="z_main.E001"))
    member = getattr(settings, "ZINWE_MEMBER_CONSENT_VERSION", "")
    member = member.strip() if isinstance(member, str) else member
    if member == "":
        out.append(Warning(
            "ZINWE_MEMBER_CONSENT_VERSION is empty, so phones and member web never ask for the member notice.",
            hint="Set it to the member notice's date (default 2026-10-22).", id="z_main.W002"))
    elif not isinstance(member, str) or not _is_date(member):
        out.append(Error(
            f"ZINWE_MEMBER_CONSENT_VERSION must be a date like 2026-12-20, not {member!r}.",
            hint="Fix the env value: every member would be asked to accept a notice version that does not exist.",
            id="z_main.E002"))
    return out
