"""
Live tickets (contract `core.md` §3.3): a 60-second signed value Django hands a client after its normal auth, which the
client sends in its first socket frame (or as `Authorization: Live <ticket>` on the long-poll). No token ever travels
in a URL. Django's `TimestampSigner` with the salt `zinwe.live` (SECRET_KEY); this module imports nothing that needs
the app registry, so the live process can read tickets before Django is set up.

Payload: `{"k": "live", "s": subject, "o": owner id, "m": member id | null, "a": "owner"|"device"|"member",
"sid": session id, "app", "v", "p": platform (BE-07, core §6; tickets made before K8 have none), "n": 16 random bytes
(b64), "st": poll stream id (long-poll only)}`.
"""
from __future__ import annotations

import base64
import re
import secrets
from typing import Any

from django.core import signing

SALT = "zinwe.live"
KIND = "live"
SOCKET_MAX_AGE = 60      # single use on the socket
POLL_MAX_AGE = 120       # the long-poll takes it for 120 s (DECISIONS L9: reuse inside that window accepted)
MAX_LENGTH = 2048

KINDS = ("owner", "device", "member")
_SUBJECT = re.compile(r"^[om][1-9][0-9]{0,18}$")
_SID = re.compile(r"^(t[0-9a-f]{16}|d[1-9][0-9]{0,18}\.[0-9a-f]{0,8}|s[0-9a-f]{32})$")


def _signer() -> signing.TimestampSigner:
    return signing.TimestampSigner(salt=SALT)


def nonce() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(16)).decode().rstrip("=")


def make(subject: str, owner_id: int, member_id: int | None, kind: str, sid: str, app: str = "", version: str = "",
         stream: str | None = None, platform: str = "") -> str:
    payload: dict[str, Any] = {"k": KIND, "s": subject, "o": int(owner_id), "m": member_id, "a": kind, "sid": sid,
                               "app": app[:24], "v": version[:24], "n": nonce()}
    if platform:
        payload["p"] = platform[:16]
    if stream:
        payload["st"] = stream
    return _signer().sign_object(payload)


def renew(data: dict[str, Any]) -> str:
    """The long-poll's `next_ticket`: the same subject and session, a fresh time and nonce, the same poll stream."""
    return make(data["s"], data["o"], data.get("m"), data["a"], data["sid"], data.get("app", ""), data.get("v", ""),
                stream=stream_of(data), platform=str(data.get("p") or ""))


def stream_of(data: dict[str, Any]) -> str:
    """The poll stream a ticket belongs to (X-05): the first ticket's nonce, carried in every `next_ticket`."""
    return str(data.get("st") or data.get("n") or "")


def read(token: Any, max_age: int = SOCKET_MAX_AGE) -> dict[str, Any] | None:
    """The payload when the ticket is genuine, young enough and well formed; None otherwise."""
    if not isinstance(token, str) or not token or len(token) > MAX_LENGTH:
        return None
    try:
        data = signing.TimestampSigner(salt=SALT).unsign_object(token, max_age=max_age)
    except (signing.BadSignature, ValueError, TypeError):  # SignatureExpired is a BadSignature
        return None
    if not isinstance(data, dict) or data.get("k") != KIND or data.get("a") not in KINDS:
        return None
    subject, sid = str(data.get("s", "")), str(data.get("sid", ""))
    if not _SUBJECT.match(subject) or not _SID.match(sid) or not isinstance(data.get("o"), int):
        return None
    member = data.get("m")
    if member is not None and not isinstance(member, int):
        return None
    if subject[0] == "m" and member != int(subject[1:]):
        return None
    if subject[0] == "o" and (data["a"] != "owner" or int(subject[1:]) != data["o"]):
        return None
    if not isinstance(data.get("n"), str) or not data["n"]:
        return None
    return data


def is_renewed(data: dict[str, Any]) -> bool:
    """A long-poll `next_ticket` (it carries its stream id `st`): good for that poll stream only, never a socket."""
    return bool(data.get("st"))
