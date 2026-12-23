"""
BE-01 K3: `emit()` and the delete scrubs (contract `core.md` §3.14, §10.1 "emit").

One row per recipient inside the caller's transaction; switches and plan; never from `on_commit`; a savepoint around
the inserts; `fetch: true` cuts (R5, X-08); the privacy guard (a)–(c); reserved names; scrubs by `ref`.
"""
from __future__ import annotations

from unittest import mock

from django.db import DatabaseError, connection, transaction
from django.test import override_settings

from z_auth.models import User

from . import publish, switch
from ._testing import LiveCase
from .models import LiveEvent, LiveSwitch
from .publish import LiveRuleBroken, emit


class EmitTests(LiveCase):
    def emit(self, *args, **kw):  # type: ignore[no-untyped-def]
        with transaction.atomic():
            return emit(*args, **kw)

    def test_one_row_per_recipient_rendered_for_each(self) -> None:
        o, m = f"o{self.c.owner.pk}", f"m{self.c.member.pk}"
        n = self.emit(self.c.owner.pk, "chat.settings", [o, m, m, ""], lambda s: {"for": s}, ref="settings:1")
        self.assertEqual(n, 2)
        rows = self.rows()
        self.assertEqual([(r.recipient, r.type, r.data, r.ref, r.fetch) for r in rows],
                         [(o, "chat.settings", {"for": o}, "settings:1", False),
                          (m, "chat.settings", {"for": m}, "settings:1", False)])

    def test_render_none_skips_that_recipient(self) -> None:
        o, m = f"o{self.c.owner.pk}", f"m{self.c.member.pk}"
        self.emit(self.c.owner.pk, "chat.settings", [o, m], lambda s: None if s == o else {"x": 1})
        self.assertEqual(self.subjects(), [m])

    def test_company_off_writes_nothing_but_control_rows(self) -> None:
        LiveSwitch.objects.create(owner=self.c.owner, mode="off")
        o = f"o{self.c.owner.pk}"
        self.assertEqual(self.emit(self.c.owner.pk, "feed.changed", [o], lambda s: {"kinds": ["alert"]}), 0)
        self.assertEqual(self.emit(self.c.owner.pk, "session.revoked", [o], lambda s: {"sids": ["t1"]}), 1)
        self.assertEqual([r.type for r in self.rows()], ["session.revoked"])

    def test_default_off_and_server_off(self) -> None:
        o = f"o{self.c.owner.pk}"
        with self.settings(ZINWE_LIVE_DEFAULT="off"):
            self.assertEqual(self.emit(self.c.owner.pk, "feed.changed", [o], lambda s: {}), 0)
            LiveSwitch.objects.create(owner=self.c.owner, mode="on")
            self.assertEqual(self.emit(self.c.owner.pk, "feed.changed", [o], lambda s: {}), 1)
        with self.settings(ZINWE_LIVE_ENABLED=False):
            self.assertEqual(self.emit(self.c.owner.pk, "feed.changed", [o], lambda s: {}), 0)
            self.assertEqual(self.emit(self.c.owner.pk, "live.off", [o], lambda s: {}), 1)

    def test_no_team_chat_on_the_plan_means_no_chat_or_task_rows(self) -> None:
        o = f"o{self.c.owner.pk}"
        with mock.patch.object(switch, "plan_has_live", return_value=False) as has:
            for type in ("chat.message.new", "admin_chat.read", "task.upsert"):
                self.assertEqual(self.emit(self.c.owner.pk, type, [o], lambda s: {}), 0, type)
            self.assertEqual(self.emit(self.c.owner.pk, "feed.changed", [o], lambda s: {}), 1)
        self.assertEqual(has.call_count, 3)  # asked for the chat and task types only

    def test_a_rolled_back_change_leaves_no_rows(self) -> None:
        o = f"o{self.c.owner.pk}"
        with self.assertRaises(RuntimeError), transaction.atomic():
            emit(self.c.owner.pk, "feed.changed", [o], lambda s: {})
            raise RuntimeError("the change failed")
        self.assertEqual(LiveEvent.objects.count(), 0)

    def test_outside_a_transaction_or_from_on_commit_fails_the_test(self) -> None:
        o = f"o{self.c.owner.pk}"
        with self.assertRaisesMessage(LiveRuleBroken, "outside a transaction"):
            emit(self.c.owner.pk, "feed.changed", [o], lambda s: {})
        with self.assertRaisesMessage(LiveRuleBroken, "never from on_commit"):
            with self.captureOnCommitCallbacks(execute=True):
                with transaction.atomic():
                    transaction.on_commit(lambda: emit(self.c.owner.pk, "feed.changed", [o], lambda s: {}))

    def test_outside_a_transaction_in_production_is_logged_and_still_written(self) -> None:
        o = f"o{self.c.owner.pk}"
        with self.settings(ZINWE_LIVE_STRICT=False), self.assertLogs("zinwe.live", "ERROR"):
            self.assertEqual(emit(self.c.owner.pk, "feed.changed", [o], lambda s: {}), 1)

    def test_a_failed_insert_never_breaks_the_callers_transaction(self) -> None:
        o = f"o{self.c.owner.pk}"
        with transaction.atomic():
            with mock.patch.object(LiveEvent.objects, "bulk_create", side_effect=DatabaseError("boom")), \
                    self.assertLogs("zinwe.live", "ERROR"):
                self.assertEqual(emit(self.c.owner.pk, "feed.changed", [o], lambda s: {}), 0)
            # The caller's next query still works (X-02: the inserts ran in a savepoint).
            self.assertTrue(User.objects.filter(pk=self.c.owner.pk).exists())

    def test_a_raising_render_is_logged_not_raised(self) -> None:
        def render(_s: str) -> dict:
            raise ValueError("bad")

        with self.assertLogs("zinwe.live", "ERROR"):
            self.assertEqual(self.emit(self.c.owner.pk, "feed.changed", [f"o{self.c.owner.pk}"], render), 0)

    def test_over_200_recipients_cuts_to_the_id_keys(self) -> None:
        subjects = [f"m{i}" for i in range(1, 252)]
        render = mock.Mock(return_value={"line": {"body": "hi"}})
        self.emit(self.c.owner.pk, "chat.message.new", subjects, render, ref="chat:5",
                  ids={"conversation_id": 9, "line_id": 5})
        render.assert_not_called()
        rows = self.rows()
        self.assertEqual(len(rows), 251)
        self.assertTrue(all(r.fetch and r.data == {"conversation_id": 9, "line_id": 5} for r in rows))

    def test_over_200_recipients_of_a_small_type_is_not_cut(self) -> None:
        subjects = [f"m{i}" for i in range(1, 252)]
        self.emit(self.c.owner.pk, "chat.read", subjects, lambda s: {"conversation_id": 9}, ids={"x": 1})
        self.assertFalse(LiveEvent.objects.filter(fetch=True).exists())

    def test_over_16_kb_for_one_recipient_is_cut(self) -> None:
        o, m = f"o{self.c.owner.pk}", f"m{self.c.member.pk}"
        big = "x" * (17 * 1024)
        self.emit(self.c.owner.pk, "task.upsert", [o, m],
                  lambda s: {"task": {"note": big if s == m else "short"}}, ids={"task_id": 3, "rev": 7})
        rows = {r.recipient: r for r in self.rows()}
        self.assertFalse(rows[o].fetch)
        self.assertEqual((rows[m].fetch, rows[m].data), (True, {"task_id": 3, "rev": 7}))

    def test_reserved_names_are_refused(self) -> None:
        for type in ("todo.upsert", "todo.removed"):  # `work.changed` went live in v2.0 (V5)
            with self.assertRaises(LiveRuleBroken):
                self.emit(self.c.owner.pk, type, [f"m{self.c.member.pk}"], lambda s: {})

    def test_privacy_guard_fails_the_test_for_an_owner_row(self) -> None:
        o, m = f"o{self.c.owner.pk}", f"m{self.c.member.pk}"
        for guard in (publish.GUARD_DIRECT_CHAT, publish.GUARD_PRIVATE_TASK, publish.GUARD_PRIVATE_TASK_LINE):
            with self.assertRaisesMessage(LiveRuleBroken, f"privacy guard {guard}"):
                self.emit(self.c.owner.pk, "chat.message.new", [m, o], lambda s: {}, guard=guard)
        self.assertEqual(self.rows(), [])
        # Members only: fine.
        self.emit(self.c.owner.pk, "chat.message.new", [m], lambda s: {}, guard=publish.GUARD_DIRECT_CHAT)
        self.assertEqual(self.subjects(), [m])

    def test_privacy_guard_in_production_drops_the_owner_row_only(self) -> None:
        o, m = f"o{self.c.owner.pk}", f"m{self.c.member.pk}"
        with self.settings(ZINWE_LIVE_STRICT=False), self.assertLogs("zinwe.live", "ERROR"):
            self.emit(self.c.owner.pk, "task.upsert", [o, m], lambda s: {}, guard=publish.GUARD_PRIVATE_TASK)
        self.assertEqual(self.subjects(), [m])

    def test_unknown_guard_is_a_programming_error(self) -> None:
        with self.assertRaises(ValueError):
            self.emit(self.c.owner.pk, "task.upsert", [], lambda s: {}, guard="typo")

    def test_notify_only_on_postgresql(self) -> None:
        with mock.patch.object(publish, "_notify") as notify:
            self.emit(self.c.owner.pk, "feed.changed", [f"o{self.c.owner.pk}"], lambda s: {})
        notify.assert_called_once_with(LiveEvent.objects.get().pk)
        if connection.vendor != "postgresql":
            publish._notify(5)  # a no-op on SQLite
            publish.notify_control({"o": 1, "reason": "deleted"})


class ScrubTests(LiveCase):
    def add(self, ref: str, data: dict) -> LiveEvent:
        return LiveEvent.objects.create(owner=self.c.owner, recipient=f"m{self.c.member.pk}", type="x", ref=ref,
                                        data=data)

    def test_chat_line_text_file_and_quotes_are_blanked(self) -> None:
        line = self.add("chat:5", {"line": {"id": 5, "body": "secret", "file": {"id": "f", "caption": "c"}}})
        reply = self.add("chat:6", {"line": {"id": 6, "body": "ok", "reply_to": {"id": 5, "body": "secret"}}})
        other_quote = self.add("chat:7", {"line": {"id": 7, "body": "x", "reply_to": {"id": 4, "body": "keep"}}})
        conv = self.add("conv:9", {"conversation": {"id": 9, "last": {"text": "secret", "by": "Karan"}}})
        untouched = self.add("chat:55", {"line": {"id": 55, "body": "not this one"}})
        publish.scrub_chat_line(5, [6, 7])
        publish.scrub_conversation(9)
        for row in (line, reply, other_quote, conv, untouched):
            row.refresh_from_db()
        self.assertEqual(line.data["line"], {"id": 5, "body": "", "file": None})
        self.assertEqual(reply.data["line"]["reply_to"]["body"], "")
        self.assertEqual(reply.data["line"]["body"], "ok")
        self.assertEqual(other_quote.data["line"]["reply_to"]["body"], "keep")
        self.assertEqual(conv.data["conversation"]["last"]["text"], "")
        self.assertEqual(untouched.data["line"]["body"], "not this one")

    def test_admin_line_rows_and_task_thread_rows_are_blanked(self) -> None:
        msg = self.add("admin:8", {"message": {"id": 8, "title": "t", "body": "secret", "file": {"id": "f"}}})
        thread = self.add("admin:8", {"task_id": 3, "line": {"id": 8, "body": "secret"}})
        cut = self.add("admin:8", {"member_id": 1, "message_id": 8})
        publish.scrub_admin_line(8)
        for row in (msg, thread, cut):
            row.refresh_from_db()
        self.assertEqual(msg.data["message"], {"id": 8, "title": "", "body": None, "file": None})
        self.assertEqual(thread.data["line"]["body"], "")
        self.assertEqual(cut.data, {"member_id": 1, "message_id": 8})


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="off")
class SwitchTests(LiveCase):
    def test_set_mode_off_writes_live_off_once_and_on_waits_60_s(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        with self.settings(ZINWE_LIVE_DEFAULT="on"):
            switch.set_mode(self.c.owner, "off")
            self.assertEqual([(r.type, r.recipient) for r in self.rows()], [("live.off", f"o{self.c.owner.pk}")])
            switch.set_mode(self.c.owner, "off")  # already off: no second control
            self.assertEqual(LiveEvent.objects.count(), 1)
            switch.set_mode(self.c.owner, "on")
            state = switch.state_for(self.c.owner)
            self.assertEqual((state.enabled, state.reason, state.recheck_s), (False, "company_off", 60))
            LiveSwitch.objects.filter(owner=self.c.owner).update(changed_at=timezone.now() - timedelta(seconds=61))
            self.assertTrue(switch.state_for(self.c.owner).enabled)
            # Re-saving "on" keeps the time: open clients are not sent back to polling.
            switch.set_mode(self.c.owner, "on")
            self.assertTrue(switch.state_for(self.c.owner).enabled)

    def test_unknown_mode(self) -> None:
        with self.assertRaises(ValueError):
            switch.set_mode(self.c.owner, "maybe")

    def test_blocked_company_and_plan(self) -> None:
        with self.settings(ZINWE_LIVE_DEFAULT="on"):
            User.objects.filter(pk=self.c.owner.pk).update(is_active=False)
            self.c.owner.refresh_from_db()
            self.assertEqual(switch.state_for(self.c.owner).reason, "company_off")
            with mock.patch.object(switch, "plan_has_live", return_value=False):
                self.assertEqual(switch.state_for(self.other.owner).reason, "plan")

    def test_emit_cache_is_used_outside_tests(self) -> None:
        with self.settings(ZINWE_LIVE_SWITCH_CACHE_S=60):
            switch.clear_cache()
            self.assertFalse(switch.company_on(self.c.owner.pk))
            LiveSwitch.objects.create(owner=self.c.owner, mode="on")
            self.assertFalse(switch.company_on(self.c.owner.pk))  # cached for 60 s (core §7.1)
            self.assertTrue(switch.company_on(self.c.owner.pk, cached=False))
            switch.clear_cache(self.c.owner.pk)
            self.assertTrue(switch.company_on(self.c.owner.pk))
        switch.clear_cache()


class PruneTests(LiveCase):
    def test_old_rows_go_but_the_newest_stays(self) -> None:
        from datetime import timedelta

        from django.utils import timezone

        from .services import prune

        old = timezone.now() - timedelta(hours=49)
        for _ in range(3):
            LiveEvent.objects.create(owner=self.c.owner, recipient="o1", type="x", created_at=old)
        result = prune()
        self.assertEqual(result.events, 2)
        self.assertEqual(LiveEvent.objects.count(), 1)  # the newest one, so cursor_too_old still works
        self.assertIn("2 old live events", result.summary())
