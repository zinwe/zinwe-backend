"""`manage.py run_jobs [--interval 3600] [--once]`: the background jobs loop.

Runs every scheduled job now, then again every `--interval` seconds. Today that's renewal
reminders (z_auth.renewals), feedback requests (z_auth.feedback_requests), blog newsletters
(z_blog.newsletter: what a background send left, and issues of scheduled articles that went live), scheduled
reports (z_devices.report_schedules), the weekly new version plan (z_versions, Thursday 03:00), email retries (z_notification.retry: failed transactional
emails sent again with back-off, rows stuck mid-send marked failed) and
the history clean-up (z_devices.retention: data past each plan's history window + 30 days). A failing job is logged and retried next round; the loop keeps
going. Used by the local start script; a server can run this as a service or schedule the
individual commands with cron instead.
"""
from __future__ import annotations

import time
from typing import Any

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.utils import timezone

from z_auth.feedback_requests import send_feedback_requests
from z_auth.renewals import send_due_reminders
from z_blog.drip import send_due as send_series_emails
from z_blog.guide_followups import send_due as send_guide_followups
from z_blog.newsletter import send_pending as send_newsletters
from z_devices.report_schedules import send_due as send_scheduled_reports
from z_chat.files import prune_chat_files
from z_chat.retention import prune_chat
from z_devices.retention import prune_history
from z_devices.task_gone import prune as prune_task_removals
from z_marketing.outreach import send_pending as send_outreach
from z_notification.retry import run as retry_failed_emails
from z_payments.services import reconcile as check_online_payments
from z_versions.services import plan_due as make_version_plan
from z_apps.services import prune as prune_member_sessions
from z_live.services import prune as prune_live_events
from z_apps.push import send_due_reminders as send_task_due_pushes
from z_notes.jobs import run as run_notes_jobs
from z_voice.ledger import prune as prune_ai_voice_usage
from z_voice.usage import send_nudges as send_ai_minutes_nudges
from z_drive.tokens import run_jobs as drive_jobs
from z_drive.uploads import reconcile as drive_uploads

# (label, job): each returns a result with .summary(). One failing job doesn't stop the others.
JOBS = (
    # FIX-008: transactional emails that failed or died mid-send, sent again with back-off (z_notification.retry).
    ("email retries", retry_failed_emails),
    # Razorpay payments whose browser closed before confirming (z_payments): before the renewal reminders, so
    # nobody is reminded to pay for something they just paid.
    ("online payments check", check_online_payments),
    ("renewal reminders", send_due_reminders),
    ("feedback requests", send_feedback_requests),
    ("newsletters", send_newsletters),
    ("series emails", send_series_emails),
    ("outreach emails", send_outreach),  # only what staff already approved; nothing here picks new contacts
    ("guide follow-ups", send_guide_followups),  # after the series: one Zinwe email a day per member
    ("scheduled reports", send_scheduled_reports),  # FR-22: daily / weekly / monthly reports by email
    ("history clean-up", prune_history),
    ("chat clean-up", prune_chat),  # v1.4: team chat past each plan's chat_history_days + 30 days
    ("chat files clean-up", prune_chat_files),  # v1.5: chat files past 30 days marked (nothing on disk), unsent ones after 1 h
    ("task removals clean-up", prune_task_removals),  # v1.7 (L22 b): removal tombstones past 90 days
    # v1.7 BE-03: member sessions revoked / idle long ago, and company picks older than a day (core §8).
    ("member sessions clean-up", prune_member_sessions),
    ("live events clean-up", prune_live_events),  # v1.7 BE-01: outbox rows past 48 h (core §8)
    # v1.7 BE-04: "due today" / "due soon" phone pushes, once per person (core §5.6); PushSent keys past 7 days.
    ("task due pushes", send_task_due_pushes),
    # v1.9 BD3b: Secret cards past their auto-delete wiped; note / removal tombstones past 90 days, reveal rows past 1 year.
    ("notes clean-up", run_notes_jobs),
    ("AI voice usage clean-up", prune_ai_voice_usage),  # v1.9 BE-09: per-call rows past 13 months (specs/v19.md §12)
    # v2.0 PLAN-02 (specs/v20.md V16): one email to the owner per month at 80 % and at 100 % of the AI minutes.
    ("AI minutes emails", send_ai_minutes_nudges),
    # v1.8 BE-05 (spec v18 §3.15): unfinished Drive grants revoked + old ones deleted; idle connections probed weekly.
    ("google drive", drive_jobs),
    # v1.8 FILE-04 (v18 §3.1): Drive uploads stuck past 24 h settled; unsent holder-less files trashed + deleted.
    ("drive uploads", drive_uploads),
    ("new version plan", make_version_plan),  # Thursday 03:00 IST: the week's feedback + issues -> plan, PDF to the founder
)


class Command(BaseCommand):
    help = "Run Zinwe's scheduled jobs in a loop (renewal reminders, feedback requests)."

    def add_arguments(self, parser) -> None:  # type: ignore[no-untyped-def]
        parser.add_argument("--interval", type=int, default=3600, help="Seconds between rounds (default 3600).")
        parser.add_argument("--once", action="store_true", help="Run one round and exit.")

    def handle(self, *args: Any, **options: Any) -> None:
        interval = max(60, options["interval"])
        names = ", ".join(label for label, _ in JOBS)
        self.stdout.write(f"Zinwe jobs: {names} every {interval // 60} min")
        while True:
            for label, job in JOBS:
                # Long-running loop only: drop stale DB connections between jobs. A --once run is a
                # fresh process (systemd timer) -- and inside a test, closing would kill the test's own
                # connection on PostgreSQL.
                if not options["once"]:
                    close_old_connections()
                stamp = f"[{timezone.localtime():%Y-%m-%d %H:%M}]"
                try:
                    result = job()
                    self.stdout.write(f"{stamp} {label}: {result.summary()}")
                except Exception as exc:  # noqa: BLE001 -- keep the loop alive; retried next round
                    self.stderr.write(f"{stamp} {label} failed: {exc!r}")
            self.stdout.flush()
            if options["once"]:
                return
            time.sleep(interval)
