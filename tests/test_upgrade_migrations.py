"""Regression coverage for upgrading the September single-account database."""

from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src.db import connection


ROOT = Path(__file__).resolve().parents[1]


class UpgradeMigrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pan-upgrade-test-")
        self.addCleanup(self.temp.cleanup)
        self.db_path = str(Path(self.temp.name) / "legacy.db")
        for patcher in (
            patch("src.db.connection.SQLITE_DB_PATH", self.db_path),
            patch("src.db.connection._db_initialized", False),
            patch("src.services.system_config_service.init_default_search_sources"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        with closing(sqlite3.connect(self.db_path)) as db:
            db.executescript((ROOT / "tests/fixtures/legacy_schema_sqlite.sql").read_text(encoding="utf-8"))
            db.executemany(
                "INSERT INTO cookie_config (cloud_name, cookie) VALUES (?, ?)",
                [("夸克网盘", "legacy-quark-cookie"), ("阿里云盘", "legacy-aliyun-token")],
            )
            db.execute(
                "INSERT INTO resources (name, share_link, cloud_name, file_id, is_replaced, remarks) "
                "VALUES ('owned', 'https://pan.quark.cn/s/owned', '夸克网盘', 'legacy-file', 1, 'keep remarks')"
            )
            db.execute(
                "INSERT INTO resources (name, share_link, cloud_name) "
                "VALUES ('external', 'https://pan.quark.cn/s/external', '夸克网盘')"
            )
            db.execute(
                "INSERT INTO temp_share (original_url, cloud_name, temp_share_url, file_id, expires_at) "
                "VALUES ('https://www.alipan.com/s/original', '阿里云盘', "
                "'https://www.alipan.com/s/temporary', 'legacy-temp-file', '2099-01-01')"
            )
            db.execute("INSERT INTO system_config (config_key, config_value) VALUES ('custom_setting', 'unchanged')")
            db.commit()

    def test_old_schema_preserves_data_and_links_legacy_accounts(self):
        connection.init_sqlite_db()
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual("ok", db.execute("PRAGMA integrity_check").fetchone()[0])
            columns = {row[1] for row in db.execute("PRAGMA table_info(resources)")}
            self.assertTrue({"health_status", "health_message", "checked_at", "account_id", "origin_type", "cover_url"} <= columns)
            accounts = dict(db.execute("SELECT cloud_name, id FROM cloud_accounts"))
            self.assertEqual(2, len(accounts))
            owned = db.execute("SELECT file_id, is_replaced, remarks, account_id FROM resources WHERE name='owned'").fetchone()
            self.assertEqual(("legacy-file", 1, "keep remarks", accounts["夸克网盘"]), owned)
            self.assertIsNone(db.execute("SELECT account_id FROM resources WHERE name='external'").fetchone()[0])
            self.assertEqual(accounts["阿里云盘"], db.execute("SELECT account_id FROM temp_share").fetchone()[0])
            from src.utils.netdisk_utils import share_request_key
            self.assertEqual(share_request_key("https://www.alipan.com/s/original"), db.execute("SELECT original_key FROM temp_share").fetchone()[0])
            self.assertEqual("legacy-quark-cookie", db.execute("SELECT credential FROM cloud_accounts WHERE cloud_name='夸克网盘'").fetchone()[0])
            self.assertEqual("unchanged", db.execute("SELECT config_value FROM system_config WHERE config_key='custom_setting'").fetchone()[0])
            self.assertEqual(2, db.execute("SELECT COUNT(*) FROM cookie_config").fetchone()[0])

    def test_restart_is_idempotent_and_does_not_restore_deleted_accounts(self):
        connection.init_sqlite_db()
        connection.init_sqlite_db()
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(2, db.execute("SELECT COUNT(*) FROM cloud_accounts").fetchone()[0])
            db.execute("DELETE FROM cloud_accounts WHERE cloud_name='夸克网盘'")
            db.commit()
        connection.init_sqlite_db()
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(1, db.execute("SELECT COUNT(*) FROM cloud_accounts").fetchone()[0])

    def test_prepared_release_restart_leaves_empty_sources_and_database_bytes_unchanged(self):
        connection.init_sqlite_db()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("DELETE FROM api_config")
            db.commit()
        before = hashlib.sha256(Path(self.db_path).read_bytes()).hexdigest()
        with patch.dict("os.environ", PAN_RELAY_RELEASE_CREDENTIALS="1"), \
                patch("src.services.system_config_service.init_default_search_sources") as seed:
            connection.init_sqlite_db()
            with connection.db_cursor() as cursor:
                cursor.execute("SELECT count(*) FROM api_config")
                self.assertEqual(0, cursor.fetchone()[0])
            seed.assert_not_called()
        self.assertEqual(before, hashlib.sha256(Path(self.db_path).read_bytes()).hexdigest())

    def test_existing_accounts_are_reused_without_overwriting_other_credentials(self):
        with closing(sqlite3.connect(self.db_path)) as db:
            connection._migrate_schema_columns(db)
            db.executescript((ROOT / "schema_sqlite.sql").read_text(encoding="utf-8"))
            db.executemany(
                "INSERT INTO cloud_accounts (cloud_name, account_name, credential) VALUES (?, ?, ?)",
                [("夸克网盘", "existing", "legacy-quark-cookie"), ("夸克网盘", "another", "another-cookie")],
            )
            existing_id = db.execute("SELECT id FROM cloud_accounts WHERE account_name='existing'").fetchone()[0]
            db.commit()
        connection.init_sqlite_db()
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(3, db.execute("SELECT COUNT(*) FROM cloud_accounts").fetchone()[0])
            self.assertEqual(existing_id, db.execute("SELECT account_id FROM resources WHERE name='owned'").fetchone()[0])
            self.assertEqual("another-cookie", db.execute("SELECT credential FROM cloud_accounts WHERE account_name='another'").fetchone()[0])


if __name__ == "__main__":
    unittest.main()
