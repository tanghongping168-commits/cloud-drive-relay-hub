"""Integration regressions for the second review, using disposable local data."""
from collections import Counter
from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

from app import app
from src import pan_operator as pan
from src.clients.quark_client import QuarkPanClient
from src.clients.xunlei_client import _XUNLEI_ACCESS_TOKEN_CACHE
from src.db import connection
from src.db.accounts import create_account, delete_account, get_account_by_id
from src.db.credentials import update_xunlei_refresh_token
from src.db.resources import delete_by_file_id, get_resource_by_id, insert_resource
from src.db.system_configs import get_config_value, set_config_value
from src.db.temp_shares import create_temp_share_record, get_active_temp_share
from src.models.search_item import SearchResultItem
from src.services import account_pool_manager as accounts
from src.services import admin_auth_service as auth
from src.services import resource_health_service as health
from src.services import scheduler_service as scheduler
from src.services import search_service as search
from src.services import system_config_service as config
from src.services import temp_share_service as temp
from src.services.link_checker.engine import LinkCheckEngine
from src.services.search_executor import SearchExecutor
from src.utils.auth_utils import create_jwt_token
from src.utils.process_lock import resource_lock


class FullUpgradeTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pan-full-upgrade-")
        self.addCleanup(self.directory.cleanup)
        self.db = str(Path(self.directory.name) / "test.db")
        for p in (patch.object(connection, "SQLITE_DB_PATH", self.db),
                  patch.object(connection, "_db_initialized", False),
                  patch.object(config, "init_default_search_sources"),
                  patch.dict(app.config, {"TESTING": True})):
            p.start()
            self.addCleanup(p.stop)
        connection.init_sqlite_db()
        pan._TRANSFERRED_URL_CACHE.clear()
        search.clear_search_cache()
        self.addCleanup(search.clear_search_cache)
        config.save_frontend_link_mode("view")
        self.client = app.test_client()
        self.client.set_cookie("token", create_jwt_token())

    def owned(self, suffix, owner=71, file_id="same-file", cloud="夸克网盘"):
        return insert_resource({"name": "review", "file_id": file_id,
                                "share_link": "https://pan.quark.cn/s/" + suffix,
                                "cloud_name": cloud, "account_id": owner})

    def test_f01_same_file_id_isolated_by_cloud_and_owner(self):
        first = self.owned("first", 11, "/same.mkv", "百度网盘")
        second = self.owned("second", 22, "/same.mkv", "百度网盘")
        third = self.owned("third", 22, "/same.mkv", "夸克网盘")
        self.assertEqual(3, len({first, second, third}))
        self.assertEqual(1, delete_by_file_id("/same.mkv", account_id=22, cloud_name="百度网盘"))
        self.assertTrue(get_resource_by_id(first)[0])
        self.assertTrue(get_resource_by_id(third)[0])
        self.assertEqual(0, delete_by_file_id("/same.mkv"))

    def test_f01_legacy_schema_migration_preserves_rows_and_sequence(self):
        with closing(sqlite3.connect(self.db)) as db:
            db.execute("DROP TABLE resources")
            db.execute("CREATE TABLE resources(id INTEGER PRIMARY KEY AUTOINCREMENT, file_id TEXT DEFAULT NULL UNIQUE, name TEXT NOT NULL, share_link TEXT UNIQUE, cloud_name TEXT, account_id INTEGER)")
            db.execute("INSERT INTO resources(id,name,file_id,share_link,cloud_name,account_id) VALUES(91,'review','same','old','百度网盘',11)")
            db.execute("INSERT INTO resources(id,name) VALUES(101,'removed')")
            db.execute("DELETE FROM resources WHERE id=101")
            db.commit()
        connection.init_sqlite_db()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual((91, "review", "same", "old", "百度网盘", 11), db.execute("SELECT id,name,file_id,share_link,cloud_name,account_id FROM resources").fetchone())
            db.execute("INSERT INTO resources(name,file_id,share_link,cloud_name,account_id) VALUES('second','same','new','百度网盘',22)")
            self.assertGreater(db.execute("SELECT last_insert_rowid()").fetchone()[0], 101)
            self.assertEqual("ok", db.execute("PRAGMA integrity_check").fetchone()[0])
            db.commit()
        connection.init_sqlite_db()

    def test_f02_batch_probe_exceptions_preserve_result_positions(self):
        items = [{"id": i, "share_link": "https://pan.quark.cn/s/" + str(i), "cloud_name": "夸克网盘"} for i in range(3)]
        engine = LinkCheckEngine()
        def probe(url, **kwargs):
            if url.endswith("0") or url.endswith("2"):
                raise ConnectionError("offline")
            return {"state": "bad", "summary": "invalid", "url": url}
        with patch.object(engine, "check_link", side_effect=probe), patch.object(health, "get_resources_for_audit", return_value=items), patch.object(health, "check_links_batch", side_effect=engine.check_links_batch), patch.object(health, "update_resource_health") as update:
            health.audit_resources_batch()
        self.assertEqual({0: "uncertain", 1: "bad", 2: "uncertain"}, {c.args[0]: c.args[1] for c in update.call_args_list})

    def test_f03_renewal_and_expiry_cleanup_do_not_delete_live_link(self):
        pool = MagicMock()
        pool.get_candidate_accounts.return_value = [{"id": 71}]
        pool.select_account_for_transfer.return_value = ({"id": 71}, MagicMock())
        def operate(*args, **kwargs):
            return True if kwargs.get("operation") == "delete" else ("same-file", "review", "https://pan.quark.cn/s/saved")
        with patch.object(accounts.AccountPoolManager, "get_instance", return_value=pool), patch.object(pan, "check_link", return_value={"state": "ok"}), patch.object(pan, "_handle_netdisk_operation", side_effect=operate) as operation:
            first = temp.resolve_view_url("review", "https://pan.quark.cn/s/source")
            with closing(sqlite3.connect(self.db)) as db:
                db.execute("UPDATE temp_share SET expires_at=datetime('now','-1 hour')")
                db.commit()
            second = temp.resolve_view_url("review", "https://pan.quark.cn/s/source")
            self.assertEqual(0, temp.cleanup_expired_temp_shares())
            self.assertEqual(first, second)
            self.assertEqual(1, operation.call_count)
        self.assertIsNotNone(get_active_temp_share("https://pan.quark.cn/s/source", "夸克网盘"))

    def test_f03_other_live_reference_protects_same_object(self):
        self.owned("saved")
        create_temp_share_record("old", "review", "夸克网盘", "https://pan.quark.cn/s/saved", "same-file", expires_in_hours=0, account_id=71)
        create_temp_share_record("new", "review", "夸克网盘", "https://pan.quark.cn/s/saved", "same-file", expires_in_hours=6, account_id=71)
        with patch.object(temp, "del_share") as delete:
            self.assertEqual(1, temp.cleanup_expired_temp_shares())
            delete.assert_not_called()

    def test_f04_disabled_cleanup_never_calls_physical_delete(self):
        for cfg in ({"enabled": False}, {"enabled": True, "clean_temp_shares": False}):
            with patch.object(scheduler, "get_storage_cleanup_config", return_value=cfg), patch.object(scheduler, "cleanup_expired_temp_shares") as cleanup:
                self.assertEqual(0, scheduler.scheduled_temp_cleanup_job())
                cleanup.assert_not_called()

    def test_f04_scheduler_single_leader_lock(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("isolated_scheduler", Path(scheduler.__file__))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with resource_lock("scheduler-leader", timeout=0), patch.dict(os.environ, {"WERKZEUG_RUN_MAIN": "true"}), patch.object(module, "BackgroundScheduler") as factory:
            self.assertIsNone(module.start_scheduler())
            factory.assert_not_called()

    def test_f05_xunlei_secondary_rotation_updates_only_its_owner(self):
        first = create_account({"cloud_name": "迅雷网盘", "credential": "first-old", "priority": 0})
        second = create_account({"cloud_name": "迅雷网盘", "credential": "second-old", "priority": 1})
        pool = accounts.AccountPoolManager.get_instance()
        cli = pool.create_client_for_account(get_account_by_id(second))
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"access_token": "fake", "refresh_token": "second-new", "expires_in": 7200}
        _XUNLEI_ACCESS_TOKEN_CACHE.clear()
        with patch("src.clients.xunlei_client.requests.post", return_value=response):
            self.assertTrue(cli._get_access_token())
        self.assertEqual("first-old", get_account_by_id(first)["credential"])
        self.assertEqual("second-new", json.loads(get_account_by_id(second)["credential"])["refresh_token"])
        self.assertFalse(update_xunlei_refresh_token("wrong", account_id=second, old_refresh_token="second-old"))

    def test_f06_rest_cache_does_not_hide_different_cloud_or_limit(self):
        quark = SearchResultItem("hot", "review", "https://pan.quark.cn/s/q", "夸克网盘")
        baidu = SearchResultItem("tg", "review", "https://pan.baidu.com/s/1b", "百度网盘")
        with patch.object(search, "search_in_database", return_value=[quark]), patch.object(search, "iter_upstream_search_results", side_effect=lambda _: iter([[baidu]])):
            self.assertEqual(1, len(search.search_public_resources("review", 1, "夸克网盘")[2]))
            self.assertEqual(1, len(search.search_public_resources("review", 1, "百度网盘")[2]))
            self.assertEqual(2, len(search.search_public_resources("review", 2)[2]))

    def test_f07_capacity_and_weight_are_enforced(self):
        pool = accounts.AccountPoolManager.get_instance()
        candidates = [{"id": 1, "priority": 0, "weight": 9, "total_space_bytes": 100, "left_space_bytes": 1},
                      {"id": 2, "priority": 0, "weight": 1, "total_space_bytes": 100, "left_space_bytes": 1}]
        with patch.object(accounts, "get_accounts_by_cloud", return_value=candidates), patch.object(pool, "create_client_for_account", return_value=Mock()):
            self.assertEqual([], pool.get_candidate_accounts("夸克网盘", 100))
            counts = Counter(pool.select_account_for_transfer("夸克网盘")[0]["id"] for _ in range(100))
            self.assertEqual({1: 90, 2: 10}, counts)
            for candidate in candidates:
                candidate["left_space_bytes"] = 0
            self.assertEqual((None, None), pool.select_account_for_transfer("夸克网盘"))

    def test_f08_empty_transfer_result_reports_account_failure(self):
        pool = MagicMock()
        pool.get_candidate_accounts.return_value = [{"id": 71}]
        pool.select_account_for_transfer.return_value = ({"id": 71}, Mock())
        with patch.object(accounts.AccountPoolManager, "get_instance", return_value=pool), patch.object(pan, "check_link", return_value={"state": "ok"}), patch.object(pan, "_handle_netdisk_operation", return_value=(None, None, None)):
            self.assertIsNone(pan.create_share({"share_url": "https://pan.quark.cn/s/fail", "save_to_netdisk": {"quark": True}}))
        pool.report_failure.assert_called_once()

    def test_f09_password_change_revokes_old_token(self):
        self.assertTrue(auth.change_admin_password("admin123", "new-review-password")[0])
        self.assertEqual(401, self.client.get("/admin/api/resources").status_code)
        self.client.set_cookie("token", create_jwt_token())
        self.assertEqual(200, self.client.get("/admin/api/resources").status_code)

    def test_f10_transfer_fallback_requires_explicit_opt_in(self):
        with patch("src.routes.api_v1_routes.get_transfer_api_key", return_value=""), patch("src.routes.api_v1_routes.resolve_view_url", return_value={"mode": "original", "url": "source"}):
            payload = {"url": "https://pan.quark.cn/s/source", "skip_check": True}
            response = self.client.post("/api/v1/transfer", json=payload)
            self.assertEqual(503, response.status_code)
            self.assertFalse(response.json["success"])
            response = self.client.post("/api/v1/transfer", json={**payload, "allow_original": True})
            self.assertEqual(200, response.status_code)
            self.assertEqual("ORIGINAL_FALLBACK", response.json["code"])

    def test_f11_account_deletion_preserves_credentials_until_files_removed(self):
        owner = create_account({"cloud_name": "夸克网盘", "credential": "fake"})
        self.owned("owned", owner)
        self.assertFalse(delete_account(owner))
        self.assertIsNotNone(get_account_by_id(owner))
        self.assertEqual(409, self.client.delete(f"/admin/api/accounts/{owner}").status_code)

    def test_f12_unauthenticated_business_response_never_marks_account_valid(self):
        owner = create_account({"cloud_name": "夸克网盘", "credential": "fake"})
        pool = accounts.AccountPoolManager.get_instance()
        cli = QuarkPanClient("fake")
        with patch.object(cli, "_request", return_value={"status": 401, "message": "require login [guest]"}), patch.object(pool, "create_client_for_account", return_value=cli):
            self.assertFalse(pool.inspect_and_refresh_account(owner)[0])
        self.assertEqual(0, get_account_by_id(owner)["is_valid"])

    def test_o01_request_snapshot_refreshes_after_save_and_between_requests(self):
        set_config_value("snapshot-test", {"value": 1})
        real_connect = sqlite3.connect
        with app.test_request_context('/'), patch("src.db.connection.sqlite3.connect", wraps=real_connect) as connect:
            for _ in range(20):
                self.assertEqual({"value": 1}, json.loads(get_config_value("snapshot-test")))
            self.assertLessEqual(connect.call_count, 2)
            set_config_value("snapshot-test", {"value": 2})
            self.assertEqual({"value": 2}, json.loads(get_config_value("snapshot-test")))
        with app.test_request_context('/'):
            self.assertEqual({"value": 2}, json.loads(get_config_value("snapshot-test")))

    def test_o02_shared_executor_bounds_running_and_queued_tasks(self):
        pool = SearchExecutor(2, queue_size=3)
        release = threading.Event()
        entered = threading.Barrier(3)
        def slow():
            entered.wait(timeout=5)
            release.wait(timeout=5)
        first = pool.submit(slow)
        second = pool.submit(slow)
        entered.wait(timeout=5)
        third = pool.submit(lambda: True)
        self.assertIsNone(pool.submit(lambda: True))
        release.set()
        first.result(timeout=5)
        second.result(timeout=5)
        self.assertTrue(third.result(timeout=5))
        pool.shutdown()

    def test_health_endpoint_does_not_read_database(self):
        with patch("src.db.connection.sqlite3.connect", side_effect=AssertionError("liveness should not use DB")):
            self.assertEqual(200, self.client.get("/healthz").status_code)
        self.assertEqual(200, self.client.get("/readyz").status_code)
