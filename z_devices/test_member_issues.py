"""F-13: Report an issue from a member's Zinwe window and from the staff admin; owners see only their own reports."""
from __future__ import annotations

import base64
import shutil
import tempfile

from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework import status

from z_auth.models import Issue, User

from .tests import DeviceTestCase

URL = "/api/devices/issues/"
ADMIN = "/api/admin/issues/"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


class IssueCase(DeviceTestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()  # throttle counters
        media = tempfile.mkdtemp()
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        self.addCleanup(shutil.rmtree, media, True)
        self.as_device(self.enroll().json()["device_token"])

    def as_staff(self) -> User:
        staff = User.objects.filter(email="ops@zinwe.local").first() or User.objects.create_superuser(
            "ops@zinwe.local", "ops-12345678")
        self.client.credentials()
        self.client.force_authenticate(staff)
        return staff


class IssueSourceTests(IssueCase):
    def test_member_report_with_a_screenshot(self) -> None:
        response = self.client.post(URL, {
            "description": "  Tasks list is empty  ", "page": "Tasks", "context": {"viewport": "380x640", "secret": "x"},
            "screenshot_b64": base64.b64encode(PNG).decode(),
        }, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        issue = Issue.objects.get(pk=response.json()["id"])
        self.assertEqual(list(response.json()), ["id"])
        self.assertEqual((issue.owner, issue.source, issue.member, issue.device.hostname, issue.contact_ok),
                         (self.owner, "member", self.member, "ACCOUNTS-PC-01", False))
        self.assertEqual((issue.description, issue.page), ("Tasks list is empty", "Tasks"))
        self.assertEqual(issue.context["viewport"], "380x640")
        self.assertNotIn("secret", issue.context)
        self.assertEqual(issue.context["app"], "Zinwe window")
        self.assertTrue(issue.screenshot.name.endswith(".png"))
        self.assertEqual(issue.screenshot.read(), PNG)

    def test_member_report_checks(self) -> None:
        for body in ({}, {"description": " "}, {"description": "x", "screenshot_b64": "not base64!"},
                     {"description": "x", "screenshot_b64": base64.b64encode(b"GIF89a....").decode()}):
            self.assertEqual(self.client.post(URL, body, format="json").status_code, status.HTTP_400_BAD_REQUEST)
        with override_settings(ZINWE_ISSUE_SCREENSHOT_MAX_BYTES=32):
            big = base64.b64encode(PNG).decode()
            self.assertEqual(self.client.post(URL, {"description": "x", "screenshot_b64": big}, format="json").status_code,
                             status.HTTP_400_BAD_REQUEST)
        self.assertFalse(Issue.objects.exists())
        self.client.credentials()
        self.assertEqual(self.client.post(URL, {"description": "x"}, format="json").status_code,
                         status.HTTP_401_UNAUTHORIZED)

    def test_staff_report_from_the_admin(self) -> None:
        staff = self.as_staff()
        response = self.client.post(f"{ADMIN}report/", {
            "description": "Pricing page shows the old price", "page": "/pricing",
            "screenshot": SimpleUploadedFile("shot.png", PNG, content_type="image/png"),
        }, format="multipart")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        body = response.json()
        self.assertEqual((body["source"], body["reporter_email"], body["customer"], body["member_name"]),
                         ("staff", "ops@zinwe.local", None, None))
        issue = Issue.objects.get()
        self.assertEqual((issue.owner, issue.reporter, issue.contact_ok), (None, staff, False))
        self.assertTrue(issue.screenshot)
        # Nobody to email: a reply is refused, Fixed sends nothing.
        self.assertEqual(self.client.post(f"{ADMIN}{issue.pk}/reply/", {"message": "On it"}, format="json").status_code,
                         status.HTTP_400_BAD_REQUEST)
        fixed = self.client.patch(f"{ADMIN}{issue.pk}/", {"status": "fixed"}, format="json").json()
        self.assertEqual((fixed["status"], fixed["email"]), ("fixed", ""))
        self.assertEqual(len(mail.outbox), 0)

    def test_staff_only(self) -> None:
        self.as_owner()
        self.assertEqual(self.client.post(f"{ADMIN}report/", {"description": "x"}).status_code,
                         status.HTTP_403_FORBIDDEN)

    def test_inbox_filters_by_source_and_owner_sees_only_their_own(self) -> None:
        self.client.post(URL, {"description": "From the window"}, format="json")
        self.as_owner()
        self.client.post("/api/auth/issues/", {"description": "From the dashboard"}, format="json")
        mine = self.client.get("/api/auth/issues/").json()
        self.assertEqual([r["description"] for r in mine], ["From the dashboard"])
        member_issue = Issue.objects.get(source="member")
        Issue.objects.filter(pk=member_issue.pk).update(screenshot="issues/x.png")
        self.assertEqual(self.client.get(f"/api/auth/issues/{member_issue.pk}/screenshot/").status_code,
                         status.HTTP_404_NOT_FOUND)

        self.as_staff()
        self.client.post(f"{ADMIN}report/", {"description": "From staff"}, format="multipart")
        everything = self.client.get(ADMIN).json()
        self.assertEqual(sorted(r["source"] for r in everything["rows"]), ["member", "owner", "staff"])
        self.assertEqual(everything["counts"]["new"], 3)
        members = self.client.get(ADMIN, {"source": "member"}).json()
        self.assertEqual([(r["member_name"], r["customer"]["email"]) for r in members["rows"]],
                         [("Asha Rao", "owner@acme.in")])
        self.assertEqual(members["counts"]["new"], 1)
        self.assertEqual(self.client.get(ADMIN, {"source": "robot"}).status_code, status.HTTP_400_BAD_REQUEST)


class IssueKindTests(IssueCase):
    """v1.6 HOME-01: a member's report can be a problem (default), a question ("Ask support") or an idea."""

    def test_old_tray_without_kind_is_a_problem_and_the_answer_is_unchanged(self) -> None:
        response = self.client.post(URL, {"description": "Tray froze"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        self.assertEqual(list(response.json()), ["id"])
        self.assertEqual(Issue.objects.get().kind, "problem")

    def test_each_kind(self) -> None:
        for kind in ("problem", "question", "idea"):
            response = self.client.post(URL, {"description": f"A {kind}", "kind": kind}, format="json")
            self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
            self.assertEqual(Issue.objects.get(pk=response.json()["id"]).kind, kind)

    def test_bad_kind_and_blank_words(self) -> None:
        response = self.client.post(URL, {"description": "x", "kind": "bogus"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("kind", response.json())
        for kind, message in (("question", "Tell us what you need."), ("idea", "Tell us what you need."),
                              ("problem", "Tell us what went wrong."), (None, "Tell us what went wrong.")):
            body = {"description": " "} if kind is None else {"description": " ", "kind": kind}
            response = self.client.post(URL, body, format="json")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertEqual(response.json()["description"], [message], kind)
        self.assertFalse(Issue.objects.exists())

    def test_throttle_is_still_10_an_hour(self) -> None:
        for i in range(10):
            kind = ("problem", "question", "idea")[i % 3]
            self.assertEqual(self.client.post(URL, {"description": f"n{i}", "kind": kind}, format="json").status_code,
                             status.HTTP_201_CREATED)
        self.assertEqual(self.client.post(URL, {"description": "one more", "kind": "idea"}, format="json").status_code,
                         status.HTTP_429_TOO_MANY_REQUESTS)

    def test_admin_inbox_carries_kind_and_the_badge_counts_every_kind(self) -> None:
        self.client.post(URL, {"description": "Question", "kind": "question"}, format="json")
        self.client.post(URL, {"description": "Idea", "kind": "idea"}, format="json")
        self.as_owner()
        self.client.post("/api/auth/issues/", {"description": "Owner problem"}, format="json")
        # The member's reports stay invisible to the owner, whatever their kind.
        self.assertEqual([r["description"] for r in self.client.get("/api/auth/issues/").json()], ["Owner problem"])
        self.as_staff()
        rows = self.client.get(ADMIN).json()["rows"]
        self.assertEqual(sorted((r["description"], r["kind"]) for r in rows),
                         [("Idea", "idea"), ("Owner problem", "problem"), ("Question", "question")])
        self.assertEqual(self.client.get("/api/admin/badges/").json()["issues_new"], 3)
        issue = Issue.objects.get(kind="idea")
        self.assertEqual(self.client.patch(f"{ADMIN}{issue.pk}/", {"status": "looking"}, format="json").json()["kind"],
                         "idea")
