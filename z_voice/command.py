"""
v1.9 VOICE-03 (specs/v19.md §8.3, BD8): `POST /api/voice/command/` turns a spoken (already typed-out) command into a
draft task, note or message. It **writes nothing** but the AI minutes rows (S10): the client opens the add-task sheet,
the note sheet or the composer filled in, and only the user's tap calls `POST /api/tasks/`, `POST /api/notes/` or the
chat POST (tasks §6.5).

Order:
1. The rules reader (`reader.read`, free) with today's date in the company's work time zone (tasks §4.1, never the
   client's) and the people the caller may pick: the owner = the company's active members and (with team chat) its
   groups; a member = their chat people (member-api C10, `z_chat.services.people_for`) and the groups they can post
   in, plus "admin" for their owner; a member's task is always their own (L39).
2. Confidence >= `reader.THRESHOLD` -> the answer, `used_ai: false`, 0 s.
3. Else, when AI voice is on for this caller (`ai_on`: the master switch, a key on the server, the owner's switch for
   members, a plan with minutes) `ai_read_seconds` is held on the month under its lock (`ledger.reserve`) and
   `ai.read` asks the model; ok -> charged that, failed (refusal, cut off, timeout, bad answer) -> 0 s and the rules
   draft. v2.0 counting rule (specs/v20.md V11, which owns it; replaces v1.9 Q18's flat 10 s): the client can't be
   trusted to report its own use, so an AI read counts min(60, max(3, the client's `duration_ms` in seconds,
   ceil(characters / 15))) seconds; `duration_ms: 0` or none still counts at least 3 s. No minutes left -> a `refused` row and the rules draft. A rules draft that
   didn't reach the threshold always comes back with low confidence and "Fill in the rest" (never a blocking error).

Message targets: `group` -> the group's conversation id; `direct` (member) -> the other member's id; `admin` -> the
member's id (owner) or null (a member's own admin chat). A direct target is a member id, not a conversation id, because
the two may have no direct chat yet: the client opens it with member-api C9 `POST /api/member/chat/direct/
{member_id}` (200 existing / 201 new; a PC: `POST /api/devices/chat/direct/`), then posts with C5 (review finding 8; open for the lead to confirm with the
portal and Windows lanes).
"""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from django.conf import settings
from django.utils import timezone
from django.views.decorators.debug import sensitive_variables

from z_apps.actor import Actor

from . import ai, ledger, reader
from .models import AiUsageEvent

# v2.0 V11: what one AI read counts (rules-only reads are free).
AI_READ_MIN_SECONDS = 3
AI_READ_MAX_SECONDS = 60
CHARS_PER_SECOND = 15
MAX_PEOPLE = 500       # what the rules (and the model) look through; a company has far fewer members
MAX_GROUPS = 200


def ai_read_seconds(text: str, duration_ms: int | None = None) -> int:
    """V11: min(60, max(3, client seconds, ceil(characters / 15))). The client's duration only ever raises it."""
    claimed = math.ceil(max(0, duration_ms or 0) / 1000)
    by_text = math.ceil(len(text) / CHARS_PER_SECOND)
    return min(AI_READ_MAX_SECONDS, max(AI_READ_MIN_SECONDS, claimed, by_text))


def ai_on(who: Actor, b: ledger.Budget) -> bool:
    """Whether a low rules read may go to the AI for this caller (minutes left is the ledger's question)."""
    if not getattr(settings, "ZINWE_AI_VOICE_ENABLED", False) or not ai.configured():
        return False
    if who.kind in ("member", "device") and not ledger.members_enabled(who.owner):
        return False
    return b.limit_s > 0


def today_for(owner: Any, now: datetime | None = None) -> Any:
    from z_devices.work_time import work_zone

    return (now or timezone.now()).astimezone(work_zone(owner)).date()


def pickable(who: Actor, conversation_id: int | None = None) -> reader.Pickable:
    from z_auth import entitlements as plan
    from z_chat.models import Conversation, ConversationMember
    from z_chat.services import conversation_for_member, people_for
    from z_devices.models import Member

    owner = who.owner
    team_chat = plan.entitlements_for(owner).has(plan.TEAM_CHAT)
    if who.kind == "owner":
        people = [reader.Person(pk, name) for pk, name in Member.objects.filter(owner=owner, is_active=True)
                  .order_by("name", "pk").values_list("pk", "name")[:MAX_PEOPLE]]
        groups: list[reader.Group] = []
        context = None
        if team_chat:
            groups = [reader.Group(pk, name) for pk, name in Conversation.objects
                      .filter(owner=owner, kind=Conversation.Kind.GROUP).order_by("name", "pk")
                      .values_list("pk", "name")[:MAX_GROUPS]]
            if conversation_id is not None and any(g.id == conversation_id for g in groups):
                context = {"kind": "group", "id": conversation_id}
        return reader.Pickable("owner", people, groups, context_target=context)
    member = who.member
    from z_apps.services import owner_first_name

    people, groups, context = [], [], None
    if team_chat:
        people = [reader.Person(p["member_id"], p["name"]) for p in people_for(member)][:MAX_PEOPLE]
        rows = (ConversationMember.objects.filter(member=member, left_at__isnull=True,
                                                  conversation__owner_id=member.owner_id,
                                                  conversation__kind=Conversation.Kind.GROUP,
                                                  conversation__announce=False)
                .order_by("conversation__name", "conversation_id")
                .values_list("conversation_id", "conversation__name")[:MAX_GROUPS])
        groups = [reader.Group(pk, name) for pk, name in rows]
        if conversation_id is not None:
            found = conversation_for_member(member, conversation_id)
            if found is not None and found[1].left_at is None:
                conv = found[0]
                if conv.kind == Conversation.Kind.GROUP and any(g.id == conv.pk for g in groups):
                    context = {"kind": "group", "id": conv.pk}
                elif conv.kind == Conversation.Kind.DIRECT:
                    other = next((p for p in conv.people.all() if p.member_id != member.pk), None)
                    if other is not None and any(p.id == other.member_id for p in people):
                        context = {"kind": "direct", "id": other.member_id}
    return reader.Pickable("member", people, groups, owner_first_name=owner_first_name(owner), context_target=context)


def _actor_kind(who: Actor) -> str:
    return {"owner": AiUsageEvent.ActorKind.OWNER, "device": AiUsageEvent.ActorKind.DEVICE,
            "member": AiUsageEvent.ActorKind.MEMBER}[who.kind]


@sensitive_variables("text")
def run(who: Actor, text: str, conversation_id: int | None = None, now: datetime | None = None,
        duration_ms: int | None = None) -> dict[str, Any]:
    """The 200 body (§8.3): `intent, confidence, used_ai, seconds_charged, left_s, task, note, message, unresolved,
    candidates, warning`."""
    owner = who.owner
    today = today_for(owner, now)
    pick = pickable(who, conversation_id)
    draft = reader.read(text, today=today, pick=pick)
    b = ledger.budget(owner, now)
    left = b.left_s
    used_ai, charged = False, 0
    if draft.confidence < reader.THRESHOLD:
        if ai_on(who, b):
            kind = _actor_kind(who)
            member_id = who.member_id if who.kind != "owner" else None
            seconds = ai_read_seconds(text, duration_ms)
            try:
                held = ledger.reserve(owner, seconds, actor_kind=kind, member_id=member_id,
                                      kind=AiUsageEvent.Kind.COMMAND, now=now)
            except ledger.MinutesUsed:
                ledger.log_refused(owner, actor_kind=kind, member_id=member_id, kind=AiUsageEvent.Kind.COMMAND,
                                   now=now)
                draft = reader.low(draft) if draft.intent != "unknown" else draft
            else:
                try:
                    answer = ai.read(text, today, pick)
                except ai.AiFailed as exc:
                    left = ledger.settle(held, 0, provider=ai.PROVIDER, status=AiUsageEvent.Status.FAILED,
                                         error=exc.code)
                    draft = reader.low(draft) if draft.intent != "unknown" else draft
                else:
                    left = ledger.settle(held, seconds, provider=ai.PROVIDER, status=AiUsageEvent.Status.OK)
                    draft = reader.from_ai(answer.data, today=today, pick=pick, rules=draft)
                    used_ai, charged = True, seconds
        elif draft.intent != "unknown":
            draft = reader.low(draft)
    body = draft.body()
    if draft.warning:
        from z_apps.services import owner_first_name

        body["warning"] = draft.warning.replace("{owner}", owner_first_name(owner))
    body.update({"used_ai": used_ai, "seconds_charged": charged, "left_s": left})
    return body
