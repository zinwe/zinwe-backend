"""
`manage.py secret_keys <init-dev|status|rewrap|rotate-dek>` (specs/v19.md §4.3, §4.4, S2, S8).

- `init-dev [--path P]`: a new keys file with one fresh key, for local dev (and tests, into a temp path). Refuses to
  overwrite a file and, outside DEBUG, to run without an explicit `--path`. Never prints a key.
- `status`: exit 0 when the keys file loads and every live `CompanyKey.kek_id` is in it; exit 1 otherwise (missing,
  unreadable, malformed, a key id not in the file). Counts and ids only (the deploy health check runs it).
- `rewrap --to kN`: re-wrap every live company key under kN (after the owner's `deploy.ps1 … secret-kek-new`).
- `rotate-dek --owner ID | --all`: a new data key for one company (or all) and every card re-sealed under it.

Output is counts and key ids only; no key, value or card label is ever printed.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from z_notes import crypto


class Command(BaseCommand):
    help = "Secret card keys: init-dev, status, rewrap, rotate-dek (never prints a key)."

    def add_arguments(self, parser) -> None:  # type: ignore[no-untyped-def]
        sub = parser.add_subparsers(dest="action", required=True)
        init = sub.add_parser("init-dev", help="Make a dev keys file with one fresh key.")
        init.add_argument("--path", default="", help="Where to write it (default: ZINWE_SECRET_KEKS_FILE, or "
                                                     ".secret-keks.json in the backend folder).")
        sub.add_parser("status", help="Check the keys file and the stored company keys (exit 1 on any problem).")
        rewrap = sub.add_parser("rewrap", help="Re-wrap every company key under one key of the file.")
        rewrap.add_argument("--to", required=True, dest="to_kid")
        rotate = sub.add_parser("rotate-dek", help="New data key for a company, every card re-sealed.")
        group = rotate.add_mutually_exclusive_group(required=True)
        group.add_argument("--owner", type=int)
        group.add_argument("--all", action="store_true")

    def handle(self, *args: Any, **options: Any) -> None:
        action = options["action"]
        if action == "init-dev":
            return self.init_dev(options["path"])
        if action == "status":
            return self.status()
        crypto.reset()  # a long-lived shell may hold an older copy of the file
        try:
            if action == "rewrap":
                result = crypto.rewrap(options["to_kid"])
            else:
                owners = list(crypto.owners_with_keys()) if options["all"] else [options["owner"]]
                result = crypto.RotationResult()
                for owner_id in owners:
                    one = crypto.rotate_dek(owner_id)
                    result.companies += 1
                    result.keys += one.keys
                    result.cards += one.cards
                    result.skipped += one.skipped
        except (crypto.SecretsOff, crypto.KeysFileError, crypto.SecretCryptoError) as exc:
            raise CommandError(str(exc)) from None
        self.stdout.write(f"{action}: {result.summary()}")

    def init_dev(self, path: str) -> None:
        if not path and not settings.DEBUG:
            raise CommandError("init-dev makes a development key: outside DEBUG give --path explicitly.")
        target = Path(path or crypto.keys_path() or Path(settings.BASE_DIR) / ".secret-keks.json")
        if target.exists():
            raise CommandError(f"{target} already exists; not replaced (its key may lock cards).")
        target.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(crypto.new_keys_json())
        crypto.reset()
        self.stdout.write(f"init-dev: wrote a new keys file with key k1 to {target}")

    def status(self) -> None:
        from z_notes.models import CompanyKey

        crypto.reset()
        try:
            ring = crypto.read_keys(crypto.keys_path())
        except crypto.KeysFileError as exc:
            raise CommandError(f"Secret card keys: {exc}") from None
        used = set(CompanyKey.objects.filter(retired_at__isnull=True).values_list("kek_id", flat=True))
        missing = sorted(used - set(ring.keys))
        live = CompanyKey.objects.filter(retired_at__isnull=True).count()
        if missing:
            raise CommandError(f"Secret card keys: company keys use {', '.join(missing)}, not in the keys file.")
        self.stdout.write(f"status: ok · active {ring.active} · keys {', '.join(sorted(ring.keys))} · "
                          f"{live} company key(s)")
