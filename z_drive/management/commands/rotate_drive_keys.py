"""`manage.py rotate_drive_keys`: re-encrypt every Drive token blob with the first key of ZINWE_DRIVE_TOKEN_KEYS.

How to rotate (v18 §3.4): put the new key FIRST in the env (`k2:<new>,k1:<old>`), restart, run this command, check it
says "0 could not be read", then drop the old key from the env and restart again. Prints counts only, never a key or
a token. Exits with an error when some blob could not be read (its key is not in the env), so nothing is dropped
by mistake.
"""
from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError

from z_drive import crypto


class Command(BaseCommand):
    help = "Re-encrypt every Google Drive token with the first key of ZINWE_DRIVE_TOKEN_KEYS."

    def handle(self, *args: Any, **options: Any) -> None:
        if crypto.keys() is None:
            raise CommandError("ZINWE_DRIVE_TOKEN_KEYS is not set or can't be read: nothing to rotate with.")
        result = crypto.rotate()
        self.stdout.write(f"rotate_drive_keys: {result.summary()} (writer key {crypto.writer_key_id()})")
        if result.failed:
            raise CommandError(f"{result.failed} blob(s) were written with a key that is not in the env; keep that key "
                               "until they are re-encrypted or the connection is made again.")
