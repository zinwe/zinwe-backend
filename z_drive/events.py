"""
`drive.changed` (v18 §3.10, DR11; core C47): connect, finish, disconnect, broken, rules change.

Recipients: the owner and every active member of the company. Data per viewer:
- owner `o<id>`: `{"connected", "state", "files_send", "rules_version"}`;
- member `m<id>`: `{"connected", "files_send", "rules_version"}` (no email, no folder, no state).
Which copy wins: `at`. Clients refetch `GET {P}` when `rules_version` grows.

Written inside the saving transaction (core §3.14 F5a), like every live event. Not a chat / task type, so it streams
on every plan (DR16: Drive has no module gate) whenever the company's live switch is on.
"""
from __future__ import annotations

from typing import Any

from django.apps import apps

TYPE = "drive.changed"


def drive_changed(owner_id: int) -> int:
    from z_live.publish import emit
    from z_live.render import member_subject, owner_subject

    from . import rules as rules_mod
    from .status import connection, files_send, is_connected, state_of

    row = connection(owner_id)
    connected = is_connected(owner_id, row)
    send = files_send(owner_id, row)
    version = rules_mod.rules_for(owner_id).version
    Member = apps.get_model("z_devices", "Member")
    owner_sub = owner_subject(owner_id)
    subjects = [owner_sub] + [member_subject(pk) for pk in
                              Member.objects.filter(owner_id=owner_id, is_active=True).values_list("pk", flat=True)]

    def render(subject: str) -> dict[str, Any]:
        data: dict[str, Any] = {"connected": connected, "files_send": send, "rules_version": version}
        if subject == owner_sub:
            data = {"connected": connected, "state": state_of(row), "files_send": send, "rules_version": version}
        return data

    return emit(owner_id, TYPE, subjects, render, ref=f"drive:{owner_id}")
