"""Shared fixtures for the z_live tests (not a test module itself)."""
from __future__ import annotations

from typing import Any

from django.test import TestCase, override_settings

from z_apps._testing import Company, make_company
from z_devices.models import Member

from . import switch
from .models import LiveEvent


@override_settings(ZINWE_LIVE_ENABLED=True, ZINWE_LIVE_DEFAULT="on")
class LiveCase(TestCase):
    """Live on for every company (env default on); two companies, the first with a second member."""

    def setUp(self) -> None:
        from django.core.cache import cache

        cache.clear()
        switch.clear_cache()
        self.c: Company = make_company("acme")
        self.other: Company = make_company("other")
        self.priya = Member.objects.create(owner=self.c.owner, name="Priya Shah", email="priya@acme.in")

    def rows(self, **filters: Any) -> list[LiveEvent]:
        return list(LiveEvent.objects.filter(**filters).order_by("id"))

    def subjects(self, **filters: Any) -> list[str]:
        return [r.recipient for r in self.rows(**filters)]

    def clear(self) -> None:
        """Forget the rows written so far: since K5 the chat and admin chat services emit their own events, so a test
        of one helper starts from an empty outbox after its setup."""
        LiveEvent.objects.all().delete()
