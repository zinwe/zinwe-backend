"""Member tokens (core §4.2): `zm_` + `secrets.token_urlsafe(32)`, shown once, stored as SHA-256 like the PC token."""
from __future__ import annotations

import secrets

from z_devices.models import hash_device_token

TOKEN_PREFIX = "zm_"


def new_member_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def hash_member_token(token: str) -> str:
    """SHA-256 hex, the same function as `z_devices.models.hash_device_token`."""
    return hash_device_token(token)
