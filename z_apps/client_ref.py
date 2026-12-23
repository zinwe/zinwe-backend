"""
core C49 (DECISIONS L77(4), L78(1)): every chat line POST with a `client_ref` -- team chat (owner groups, a PC, a
member session) and admin chat (the owner, a PC, a member session) -- is de-duplicated per sender AND chat for 10
minutes (sender = `o<owner>` / `m<member>`, so a member's PC, phone and web are one sender; chat = `c<conversation>`
/ `a<member>`). The same `client_ref` in another chat is a new line (wave 18 asks the lead to write "per sender and
chat" into C49 and to mark specs/v20.md V8's own `client_ref` design as replaced by this one, keeping only `via`).
A repeat with the same `client_ref` answers 200 with the line already made (the same JSON as the first 201) and
makes nothing new: no second line, no second live event, push or email.

How: `once()` inserts a `ChatClientRef` row (unique `sender, scope, client_ref`) before the line is made, inside one
transaction with it. A racing repeat blocks on that unique key until the first commits (PostgreSQL) or waits for the
write lock (SQLite), then finds the row and answers the first line. When making the line fails (a refusal, a bad
file), the whole transaction rolls back and the ref with it, so a corrected retry with the same `client_ref` works.

`GET /api/app/version/` advertises `chat_client_ref_dedupe: true` (`DEDUPE_FLAG`), so the apps' outbox may send a
line again after a dropped connection without reading first (L78(1)).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, TypeVar

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import ChatClientRef

WINDOW = timedelta(minutes=10)
DEDUPE_FLAG = "chat_client_ref_dedupe"

T = TypeVar("T")


def owner_sender(owner_id: int) -> str:
    return f"o{owner_id}"


def member_sender(member_id: int) -> str:
    return f"m{member_id}"


def chat_scope(conversation_id: int) -> str:
    return f"c{conversation_id}"


def admin_scope(member_id: int) -> str:
    return f"a{member_id}"


def once(owner_id: int, sender: str, scope: str, client_ref: str | None, make: Callable[[], T],
         find: Callable[[int], T | None]) -> tuple[T, bool]:
    """`(line, created)`. Without a `client_ref`: `make()` as before. With one: the line this sender already made
    for this `client_ref` in this place in the last 10 minutes (`created` False), else `make()` (`created` True).
    `make()` returns the saved line (with `.pk`) and may raise; `find(pk)` loads a line for the repeat answer, or
    None when it is gone (then a new line is made, as if the ref were new)."""
    if not client_ref:
        return make(), True
    with transaction.atomic():
        now = timezone.now()
        ChatClientRef.objects.filter(sender=sender, created_at__lt=now - WINDOW).delete()
        ref = _claim(owner_id, sender, scope, client_ref, now)
        tries = 0
        while ref is None:
            tries += 1
            if tries > 3:  # pragma: no cover -- writers racing on one gone line; the caller sees a plain error
                raise IntegrityError("client_ref claim kept failing")
            seen = ChatClientRef.objects.filter(sender=sender, scope=scope, client_ref=client_ref).first()
            line = find(seen.line_id) if seen is not None and seen.line_id is not None else None
            if line is not None:
                return line, False
            if seen is not None:  # the first line is gone (hard-deleted): forget it and make a new one
                ChatClientRef.objects.filter(pk=seen.pk).delete()
            ref = _claim(owner_id, sender, scope, client_ref, now)
        line = make()
        ChatClientRef.objects.filter(pk=ref.pk).update(line_id=line.pk)  # type: ignore[attr-defined]
        return line, True


@dataclass
class PruneResult:
    removed: int = 0

    def summary(self) -> str:
        return f"{self.removed} chat client_ref rows past 10 minutes removed"


def prune(now: datetime | None = None) -> PruneResult:
    """`run_jobs`: rows past the window (senders who never posted again)."""
    now = now or timezone.now()
    removed, _ = ChatClientRef.objects.filter(created_at__lt=now - WINDOW).delete()
    return PruneResult(removed)


def _claim(owner_id: int, sender: str, scope: str, client_ref: str, now: datetime) -> ChatClientRef | None:
    try:
        with transaction.atomic():
            return ChatClientRef.objects.create(owner_id=owner_id, sender=sender, scope=scope, client_ref=client_ref,
                                                created_at=now)
    except IntegrityError:
        return None


def repeat_status(created: bool) -> int:
    """201 for a new line, 200 for a repeat (core C49)."""
    return 201 if created else 200

