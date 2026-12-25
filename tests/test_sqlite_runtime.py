import sqlite3
import unittest
from unittest.mock import patch

from src.db.distribution import DistributionError
from src.utils import sqlite_runtime as runtime


class SqliteRuntimeTests(unittest.TestCase):
    def test_official_fix_and_backport_boundaries(self):
        for version in ((3, 51, 3), (3, 52, 0), (3, 50, 7), (3, 44, 6)):
            self.assertTrue(runtime.wal_reset_fixed(version), version)
        for version in ((3, 51, 2), (3, 50, 6), (3, 50, 4), (3, 44, 5), (3, 49, 99), (3, 45, 99)):
            self.assertFalse(runtime.wal_reset_fixed(version), version)

    def test_malformed_versions_are_not_accepted(self):
        for version in ("3.51.3", [3, 51, 3], (), (3, 51), (3, 51, True), (-1, 51, 3)):
            self.assertFalse(runtime.wal_reset_fixed(version), version)

    def test_actual_linked_runtime_not_python_version_controls_gate(self):
        with patch.object(runtime.sqlite3, "sqlite_version_info", (3, 50, 4)):
            with self.assertRaises(DistributionError) as caught:
                runtime.require_wal_reset_fix()
            self.assertEqual("SQLITE_RUNTIME_UNSAFE", caught.exception.code)
        with patch.object(runtime.sqlite3, "sqlite_version_info", (3, 51, 3)):
            runtime.require_wal_reset_fix()
        self.assertEqual(runtime.wal_reset_fixed(sqlite3.sqlite_version_info), runtime.wal_reset_fixed())
