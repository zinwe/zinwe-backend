"""
Every test class whose writes really commit uses `z_auth._testing.CommitTestCase` (`serialized_rollback`). A bare
`TransactionTestCase` flushes every table after each test, the plans made by the data migrations included, and re-creates
the content types under new ids, so a later committing test fails in `give_plan` (`Plan.DoesNotExist`) or in its restore
(a content type clash). The PostgreSQL-only classes are skipped locally, so this check is what catches a bare one before
the VPS test step does.
"""
from __future__ import annotations

import unittest
from typing import Iterator

from django.conf import settings
from django.test import SimpleTestCase, TestCase, TransactionTestCase


def _cases(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from _cases(item)
        else:
            yield item


class CommitCaseTests(SimpleTestCase):
    def test_every_committing_test_class_restores_the_migrated_data(self) -> None:
        loader = unittest.TestLoader()
        suite = loader.discover(str(settings.BASE_DIR), pattern="test*.py", top_level_dir=str(settings.BASE_DIR))
        self.assertEqual(loader.errors, [])
        committing = {type(case) for case in _cases(suite)
                      if isinstance(case, TransactionTestCase) and not isinstance(case, TestCase)}
        self.assertTrue(committing, "the discovery found no committing test class at all")
        bare = sorted(f"{c.__module__}.{c.__qualname__}" for c in committing if not c.serialized_rollback)
        self.assertEqual(bare, [], "use z_auth._testing.CommitTestCase (serialized_rollback) for these")
