from pathlib import Path
from contextlib import closing
import sqlite3
import tempfile
import unittest

from scripts.migrate_distribution import backup_database
from src.db.distribution import DistributionError, SCHEMA_VERSION, migrate, read_connection, require_initialized, transaction


class DistributionMigrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pan-migration-")
        self.addCleanup(self.directory.cleanup)
        self.source = Path(self.directory.name) / "source.db"
        self.backup = Path(self.directory.name) / "backup.db"
        with closing(sqlite3.connect(self.source)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("CREATE TABLE original(id INTEGER PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO original(value) VALUES('preserve')")
            conn.commit()

    def test_backup_and_migration_preserve_existing_rows(self):
        backup_database(self.source, self.backup)
        migrate(self.source, "main.test")
        for path in (self.source, self.backup):
            with read_connection(path) as conn:
                self.assertEqual("preserve", conn.execute("SELECT value FROM original").fetchone()[0])
                self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
        with read_connection(self.backup) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='tenants'").fetchone())

    def test_legacy_requests_keep_ids_status_and_main_owner(self):
        with transaction(self.source) as conn:
            conn.execute("""CREATE TABLE resource_requests(id INTEGER PRIMARY KEY,resource_name TEXT,
                status TEXT,created_at TEXT,custom_label TEXT)""")
            conn.execute("INSERT INTO resource_requests VALUES(17,'legacy','completed','2026-01-01','keep')")
        for _ in range(2):
            migrate(self.source, "main.test")
        with read_connection(self.source) as conn:
            self.assertEqual((17, "legacy", "completed", "keep", "MAIN", None, None),
                             tuple(conn.execute("""SELECT id,resource_name,status,custom_label,tenant_id,
                                 visitor_ref,request_key FROM resource_requests""").fetchone()))

    def test_backup_cannot_overwrite_or_replace_source(self):
        self.assertRaises(ValueError, backup_database, self.source, self.source)
        backup_database(self.source, self.backup)
        self.assertRaises(FileExistsError, backup_database, self.source, self.backup)

    def test_query_connection_refuses_writes(self):
        with read_connection(self.source) as conn:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM original")

    def test_missing_source_does_not_create_database(self):
        missing = self.source.parent / "missing.db"
        self.assertRaises(ValueError, backup_database, missing, self.backup)
        self.assertFalse(missing.exists())
        self.assertFalse(self.backup.exists())

    def test_future_schema_rejects_runtime_and_migration_without_changes(self):
        migrate(self.source, "main.test")
        require_initialized(self.source)
        with transaction(self.source) as conn:
            conn.execute("INSERT INTO distribution_migrations(version) VALUES(?)", (SCHEMA_VERSION+1,))
        with read_connection(self.source) as conn:
            before = list(conn.iterdump())
        with self.assertRaises(DistributionError):
            require_initialized(self.source)
        with self.assertRaises(DistributionError) as raised:
            migrate(self.source, "main.test")
        self.assertEqual("DISTRIBUTION_SCHEMA_UNSUPPORTED", raised.exception.code)
        with read_connection(self.source) as conn:
            self.assertEqual(before, list(conn.iterdump()))

    def test_v8_upgrade_adds_qr_table_without_changing_wallets_or_identity(self):
        migrate(self.source,"main.test")
        with transaction(self.source) as conn:
            conn.execute("DROP TABLE agent_qr_authorizations")
            conn.execute("DELETE FROM distribution_migrations WHERE version>=9")
            before=[tuple(row) for row in conn.execute("SELECT * FROM point_accounts ORDER BY id")]
        with self.assertRaises(DistributionError):
            require_initialized(self.source)
        migrate(self.source,"main.test")
        require_initialized(self.source)
        with read_connection(self.source) as conn:
            self.assertEqual(before,[tuple(row) for row in conn.execute("SELECT * FROM point_accounts ORDER BY id")])
            self.assertEqual(0,conn.execute("SELECT count(*) FROM agent_qr_authorizations").fetchone()[0])
