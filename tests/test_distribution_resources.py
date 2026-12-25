"""Owned cache, migration preservation and all legacy resource access boundaries."""
from contextlib import closing
from pathlib import Path
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src.db.distribution import DistributionError, migrate, read_connection, transaction
from src.db import resources, temp_shares
from src.db import tenant_resources as registry
from src.services.share_source_service import validated_share_url
from src.services.tenant_service import register_agent

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "https://pan.quark.cn/s/source001?pwd=abcd"
SHARE = "https://pan.quark.cn/s/owned001"
CLOUD = "夸克网盘"


class DistributionResourceTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pan-tenant-resources-")
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "test.db")
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript((ROOT / "schema_sqlite.sql").read_text(encoding="utf-8"))
        migrate(self.path, "main.test")
        with patch("src.services.tenant_service.generate_password_hash", return_value="unused-hash"):
            self.users = [register_agent(f"resources.{i}", "isolated-password-2026", secrets.token_hex(16),
                                        "shops.test", "secret-" + "s" * 40, path=self.path) for i in range(2)]
        self.tenants = [u["tenant_id"] for u in self.users]
        with transaction(self.path) as conn:
            self.accounts = [conn.execute("INSERT INTO cloud_accounts(tenant_id,cloud_name,account_name,credential) VALUES(?,?,'test','isolated-placeholder')",
                                          (owner, CLOUD)).lastrowid for owner in ["MAIN", *self.tenants]]
        self.owner, self.account = self.tenants[0], self.accounts[1]

    def assertCode(self, code, func, *args, **kwargs):
        with self.assertRaises(DistributionError) as context:
            func(*args, **kwargs)
        self.assertEqual(code, context.exception.code)

    def register(self, conn, *, owner=None, account=None, generation=1, source=SOURCE, share=SHARE, file_id="file-001", now=1000):
        return registry.register_resource(conn, owner or self.owner, account or self.account, generation,
                                          source, CLOUD, file_id, share, "owned test", now=now)

    def legacy_patches(self):
        from src.db.connection import SQLiteConnectionWrapper
        for name in ("src.db.connection.get_db_connection", "src.db.resources.get_db_connection", "src.db.temp_shares.get_db_connection"):
            patcher = patch(name, side_effect=lambda: SQLiteConnectionWrapper(sqlite3.connect(self.path)))
            patcher.start(); self.addCleanup(patcher.stop)

    def test_registry_requires_caller_transaction_and_commits_both_rows(self):
        with read_connection(self.path) as conn:
            self.assertRaises(RuntimeError, self.register, conn)
        with transaction(self.path) as conn:
            resource_id = self.register(conn)
            self.assertEqual(resource_id, registry.cached_resource(conn, self.owner, SOURCE, CLOUD, now=1000)["id"])
            self.assertEqual(self.owner, registry.resource_for_settlement(conn, self.owner, resource_id, now=1000)["tenant_id"])
        with read_connection(self.path) as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM resources").fetchone()[0])
            self.assertEqual(1, conn.execute("SELECT count(*) FROM temp_share").fetchone()[0])

    def test_caller_rollback_removes_entire_registry(self):
        try:
            with transaction(self.path) as conn:
                self.register(conn)
                raise RuntimeError("test rollback")
        except RuntimeError:
            pass
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM resources").fetchone()[0])

    def test_caught_partial_write_cannot_commit_half_registry(self):
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_temp_insert BEFORE INSERT ON temp_share BEGIN SELECT RAISE(ABORT,'test injected failure'); END")
            self.assertRaises(sqlite3.IntegrityError, self.register, conn)
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM resources").fetchone()[0])

    def test_cache_never_falls_back_to_another_owner(self):
        with transaction(self.path) as conn:
            first = self.register(conn)
            self.assertIsNone(registry.cached_resource(conn, "MAIN", SOURCE, CLOUD, now=1000))
            self.assertIsNone(registry.cached_resource(conn, self.tenants[1], SOURCE, CLOUD, now=1000))
            self.assertCode("RESOURCE_NOT_READY", registry.resource_for_settlement, conn, self.tenants[1], first, now=1000)
            second = self.register(conn, owner=self.tenants[1], account=self.accounts[2])
            self.assertNotEqual(first, second)
            self.assertEqual(second, registry.cached_resource(conn, self.tenants[1], SOURCE, CLOUD, now=1000)["id"])

    def test_source_alias_reuse_but_extraction_code_is_part_of_key(self):
        with transaction(self.path) as conn:
            resource_id = self.register(conn)
            row = registry.cached_resource(conn, self.owner, SOURCE + "&utm_source=test", CLOUD, now=1000)
            self.assertEqual(resource_id, row["id"])
            self.assertIsNone(registry.cached_resource(conn, self.owner, SOURCE.replace("abcd", "efgh"), CLOUD, now=1000))

    def test_repeat_registration_reuses_rows_and_regenerated_share_updates_same_file(self):
        with transaction(self.path) as conn:
            first = self.register(conn)
            self.assertEqual(first, self.register(conn))
            self.assertEqual(1, conn.execute("SELECT count(*) FROM temp_share").fetchone()[0])
            self.assertEqual(first, self.register(conn, share="https://pan.quark.cn/s/owned002"))
            self.assertEqual(1, conn.execute("SELECT count(*) FROM resources").fetchone()[0])
            self.assertEqual("https://pan.quark.cn/s/owned002", registry.cached_resource(conn, self.owner, SOURCE, CLOUD, now=1000)["share_link"])

    def test_conflicting_share_binding_is_rejected(self):
        with transaction(self.path) as conn:
            self.register(conn)
            self.assertCode("RESOURCE_CONFLICT", self.register, conn, file_id="different-file")

    def test_expired_unhealthy_unknown_or_stale_generation_not_reused(self):
        for change in ("UPDATE cloud_accounts SET credential_generation=2 WHERE id=?",
                       "UPDATE cloud_accounts SET is_active=0 WHERE id=?",
                       "UPDATE cloud_accounts SET is_valid=0 WHERE id=?"):
            with transaction(self.path) as conn:
                conn.execute("UPDATE cloud_accounts SET credential_generation=1,is_active=1,is_valid=1 WHERE id=?", (self.account,))
                self.register(conn)
                conn.execute(change, (self.account,))
                self.assertIsNone(registry.cached_resource(conn, self.owner, SOURCE, CLOUD, now=1000))
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET credential_generation=1,is_active=1,is_valid=1 WHERE id=?", (self.account,))
            resource_id = self.register(conn)
            self.assertIsNone(registry.cached_resource(conn, self.owner, SOURCE, CLOUD, now=1301))
            self.assertIsNone(registry.cached_resource(conn, self.owner, SOURCE, CLOUD, now=999))
            self.assertIsNone(registry.cached_resource(conn, self.owner, SOURCE, CLOUD, now=22600))
            conn.execute("UPDATE resources SET health_status='unknown' WHERE id=?", (resource_id,))
            self.assertIsNone(registry.cached_resource(conn, self.owner, SOURCE, CLOUD, now=1000))

    def test_registry_rechecks_owner_generation_status_before_writing(self):
        with transaction(self.path) as conn:
            self.assertCode("RESOURCE_OWNER_CHANGED", self.register, conn, account=self.accounts[0])
            self.assertCode("RESOURCE_OWNER_CHANGED", self.register, conn, generation=2)
            conn.execute("UPDATE tenants SET status='suspended' WHERE id=?", (self.owner,))
            self.assertCode("RESOURCE_OWNER_CHANGED", self.register, conn)

    def test_settlement_rechecks_expiry_generation_and_tenant(self):
        with transaction(self.path) as conn:
            resource_id = self.register(conn)
            self.assertCode("RESOURCE_NOT_READY", registry.resource_for_settlement, conn, self.owner, resource_id, now=22600)
            conn.execute("UPDATE cloud_accounts SET credential_generation=2 WHERE id=?", (self.account,))
            self.assertCode("RESOURCE_OWNER_CHANGED", registry.resource_for_settlement, conn, self.owner, resource_id, now=1000)

    def test_invalidate_is_scoped_and_keeps_other_tenant_active(self):
        with transaction(self.path) as conn:
            resource_id = self.register(conn)
            self.register(conn, owner=self.tenants[1], account=self.accounts[2])
            self.assertCode("NOT_FOUND", registry.mark_resource_bad, conn, self.tenants[1], resource_id)
            registry.mark_resource_bad(conn, self.owner, resource_id)
            self.assertIsNone(registry.cached_resource(conn, self.owner, SOURCE, CLOUD, now=1000))
            self.assertIsNotNone(registry.cached_resource(conn, self.tenants[1], SOURCE, CLOUD, now=1000))

    def test_database_guards_cross_owner_and_owner_mutation(self):
        with transaction(self.path) as conn:
            resource_id = self.register(conn)
            self.assertRaises(sqlite3.IntegrityError, conn.execute, "UPDATE resources SET tenant_id='MAIN' WHERE id=?", (resource_id,))
            self.assertRaises(sqlite3.IntegrityError, conn.execute, "UPDATE resources SET account_id=? WHERE id=?", (self.accounts[2], resource_id))
            self.assertRaises(sqlite3.IntegrityError, conn.execute, "UPDATE temp_share SET account_id=? WHERE tenant_id=?", (self.accounts[0], self.owner))

    def test_legacy_search_hall_detail_random_and_health_stats_exclude_agents(self):
        with transaction(self.path) as conn:
            resource_id = self.register(conn)
        self.legacy_patches()
        self.assertEqual([], resources.search_resources_by_title_terms(["owned", "test"]))
        self.assertEqual([], resources.search_resources_advanced(name="owned")[2])
        self.assertEqual([], resources.get_resource_hall_items())
        self.assertIsNone(resources.random_read_record())
        self.assertFalse(resources.get_resource_by_id(resource_id)[0])
        self.assertIsNone(resources.get_resource_by_share_link(SHARE))
        self.assertIsNone(resources.query_file_id_by_share_link(SHARE))
        self.assertEqual(0, resources.list_resources()[2]["total_count"])
        self.assertEqual([], resources.get_resources_for_audit([resource_id]))
        self.assertEqual([], resources.get_resources_for_audit())
        self.assertEqual([], resources.get_dead_resources())
        self.assertEqual(0, resources.count_resources_by_health()["total"])
        self.assertEqual([], resources.list_expired_resources(minutes=1))
        self.assertEqual(0, resources.count_expired_resources(minutes=1))

    def test_legacy_resource_mutations_cannot_touch_agents(self):
        with transaction(self.path) as conn:
            resource_id = self.register(conn)
        self.legacy_patches()
        self.assertEqual(0, resources.delete_by_share_link(SHARE))
        self.assertEqual(0, resources.delete_by_file_id("file-001", self.account, CLOUD))
        self.assertFalse(resources.delete_resource_by_id(resource_id)[0])
        self.assertFalse(resources.update_share_link(resource_id, "https://pan.quark.cn/s/attack"))
        self.assertFalse(resources.update_resource_health(resource_id, "bad"))
        self.assertFalse(resources.update_resource_basic_info(resource_id, {"name": "attack"})[0])
        with read_connection(self.path) as conn:
            self.assertEqual(SHARE, conn.execute("SELECT share_link FROM resources WHERE id=?", (resource_id,)).fetchone()[0])

    def test_legacy_insert_same_link_creates_main_row_not_agent_mutation(self):
        with transaction(self.path) as conn:
            resource_id = self.register(conn)
        self.legacy_patches()
        main_id = resources.insert_resource({"name": "main", "share_link": SHARE, "cloud_name": CLOUD})
        self.assertIsNotNone(main_id)
        self.assertNotEqual(main_id, resource_id)
        self.assertEqual(main_id, resources.get_resource_by_share_link(SHARE)["id"])

    def test_legacy_temp_cache_reads_and_cleanup_cannot_touch_agents(self):
        with transaction(self.path) as conn:
            self.register(conn)
            record_id = conn.execute("SELECT id FROM temp_share").fetchone()[0]
        self.legacy_patches()
        self.assertIsNone(temp_shares.get_active_temp_share(SOURCE, CLOUD, include_expired=True))
        self.assertEqual([], temp_shares.list_expired_temp_shares())
        self.assertIsNone(temp_shares.get_expired_temp_share(record_id))
        self.assertFalse(temp_shares.has_live_temp_reference("file-001", CLOUD, self.account))
        self.assertFalse(temp_shares.touch_temp_share(record_id))
        self.assertFalse(temp_shares.mark_temp_share_deleted(record_id))
        self.assertFalse(temp_shares.renew_temp_share(record_id, 60))
        self.assertEqual(0, temp_shares.mark_temp_share_deleted_by_url_or_file(url=SHARE))
        with read_connection(self.path) as conn:
            self.assertEqual("active", conn.execute("SELECT status FROM temp_share WHERE id=?", (record_id,)).fetchone()[0])

    def test_strict_url_validation_rejects_ssrf_and_scheme_attacks(self):
        for value in ("https://pan.quark.cn.evil.test/s/x", "https://evil-pan.quark.cn/s/x", "https://127.0.0.1/pan.quark.cn/s/x",
                      "https://pan.quark.cn@evil.test/s/x", "https://pan.quark.cn:5004/s/x", "javascript:alert(1)",
                      "https://pan.quark.cn/", "https://evil.test/?url=https://pan.quark.cn/s/x", "https://pan.quark.cn/s/x\n"):
            self.assertCode("INVALID_SHARE_URL", validated_share_url, value)
        self.assertEqual((SOURCE, CLOUD), validated_share_url(SOURCE))
        self.assertEqual("https://www.alipan.com/s/abc", validated_share_url("http://www.alipan.com/s/abc")[0])
        self.assertCode("INVALID_SHARE_URL", validated_share_url, SOURCE, "百度网盘")

    def test_migration_preserves_custom_column_index_trigger_ids_and_sequence(self):
        old = str(Path(self.directory.name) / "legacy.db")
        old_schema = (ROOT / "schema_sqlite.sql").read_text(encoding="utf-8").replace("share_link TEXT NOT NULL,", "share_link TEXT NOT NULL UNIQUE,")
        with closing(sqlite3.connect(old)) as conn:
            conn.executescript(old_schema)
            conn.execute("ALTER TABLE resources ADD COLUMN custom_note TEXT DEFAULT 'preserved'")
            conn.execute("CREATE INDEX custom_resource_name ON resources(name)")
            conn.execute("CREATE TABLE custom_audit(value TEXT)")
            conn.execute("CREATE TRIGGER custom_resource_update AFTER UPDATE OF name ON resources BEGIN INSERT INTO custom_audit VALUES(NEW.name); END")
            conn.execute("INSERT INTO resources(id,name,share_link,cloud_name) VALUES(42,'old',?,'夸克网盘')", (SHARE,))
            conn.execute("INSERT INTO resources(id,name,share_link,cloud_name) VALUES(99,'deleted','https://pan.quark.cn/s/deleted','夸克网盘')")
            conn.execute("DELETE FROM resources WHERE id=99"); conn.commit()
        migrate(old, "main.test"); migrate(old, "main.test")
        with transaction(old) as conn:
            row = conn.execute("SELECT * FROM resources WHERE id=42").fetchone()
            self.assertEqual("preserved", row["custom_note"])
            self.assertEqual("MAIN", row["tenant_id"])
            self.assertIsNotNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='custom_resource_name'").fetchone())
            conn.execute("UPDATE resources SET name='updated' WHERE id=42")
            self.assertEqual("updated", conn.execute("SELECT value FROM custom_audit").fetchone()[0])
            cursor = conn.execute("INSERT INTO resources(name,share_link,cloud_name) VALUES('new','https://pan.quark.cn/s/new','夸克网盘')")
            self.assertGreater(cursor.lastrowid, 99)
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])

    def test_migration_failure_rolls_back_ddl_and_rows(self):
        old = str(Path(self.directory.name) / "foreign-key.db")
        with closing(sqlite3.connect(old)) as conn:
            schema = (ROOT / "schema_sqlite.sql").read_text(encoding="utf-8").replace("share_link TEXT NOT NULL,", "share_link TEXT NOT NULL UNIQUE,")
            conn.executescript(schema)
            conn.execute("CREATE TABLE custom_child(id INTEGER PRIMARY KEY, resource_id INTEGER REFERENCES resources(id))")
            conn.execute("INSERT INTO resources(name,share_link,cloud_name) VALUES('old',?,'夸克网盘')", (SHARE,))
            conn.commit()
        self.assertRaises(RuntimeError, migrate, old, "main.test")
        with read_connection(old) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='tenants'").fetchone())
            self.assertEqual(1, conn.execute("SELECT count(*) FROM resources").fetchone()[0])
            self.assertIn("UNIQUE", conn.execute("SELECT sql FROM sqlite_master WHERE name='resources'").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
