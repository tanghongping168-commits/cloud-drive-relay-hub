"""Regression tests for review findings R01-R13, with no real cloud operations."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, Mock, patch

from app import app
from src.clients.aliyun_client import AliyunPanClient
from src.clients.baidu_client import BaiduPanClient
from src.clients.quark_client import QuarkPanClient
from src.clients.uc_client import UcPanClient
from src.db import connection
from src.db.resources import get_resource_by_id, insert_resource, insert_resource_simple, update_share_link
from src.db.temp_shares import create_temp_share_record, get_active_temp_share
from src.models.search_item import SearchResultItem
from src import pan_operator as pan
from src.services import resource_service as resources
from src.services import search_service as search
from src.services import system_config_service as config
from src.services import temp_share_service as temp
from src.services import storage_cleanup_service as storage
from src.services.cleanup_recovery_service import enqueue_cleanup, retry_pending_cleanup
from src.services.link_checker.engine import LinkCheckEngine
from src.utils.auth_utils import create_jwt_token
from src.utils.netdisk_utils import attach_share_password


class ReviewRegressionTest(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory(prefix="pan-review-regressions-")
        self.addCleanup(self.tempdir.cleanup)
        self.db_path = str(Path(self.tempdir.name) / "test.db")
        for patcher in (patch.object(connection, "SQLITE_DB_PATH", self.db_path),
                        patch.object(connection, "_db_initialized", False),
                        patch.object(config, "init_default_search_sources"),
                        patch.dict(app.config, {"TESTING": True})):
            patcher.start()
            self.addCleanup(patcher.stop)
        connection.init_sqlite_db()
        pan._TRANSFERRED_URL_CACHE.clear()
        search.clear_search_cache()
        self.addCleanup(search.clear_search_cache)
        self.client = app.test_client()
        self.client.set_cookie("token", create_jwt_token())
        config.save_frontend_link_mode("view")
        self.pool = MagicMock()
        self.account = {"id": 71, "account_name": "test-account"}
        self.cloud = MagicMock()
        self.pool.get_candidate_accounts.return_value = [self.account]
        self.pool.select_account_for_transfer.return_value = self.account, self.cloud
        self.pool.get_client_by_account_id.return_value = self.cloud
        pool_patch = patch("src.services.account_pool_manager.AccountPoolManager.get_instance", return_value=self.pool)
        pool_patch.start()
        self.addCleanup(pool_patch.stop)

    def owned(self, suffix="one"):
        return insert_resource({"name": "review" + suffix, "file_id": "fid-" + suffix,
                                "share_link": "https://pan.quark.cn/s/" + suffix,
                                "cloud_name": "夸克网盘", "account_id": 71})

    def expire_temp(self, suffix="one"):
        return create_temp_share_record("https://pan.quark.cn/s/source" + suffix, "review", "夸克网盘",
                                        "https://pan.quark.cn/s/" + suffix, "fid-" + suffix,
                                        expires_in_hours=0, account_id=71)

    def test_r01_failed_delete_preserves_record_and_routes_to_owner(self):
        rid = self.owned()
        with patch.object(resources, "del_share", side_effect=[False, True]) as remote:
            first = self.client.delete(f"/admin/api/resources/{rid}?delete_netdisk_file=true")
            self.assertEqual(500, first.status_code)
            self.assertEqual("fid-one", get_resource_by_id(rid)[2]["file_id"])
            self.assertEqual(71, remote.call_args.args[0]["account_id"])
            second = self.client.delete(f"/admin/api/resources/{rid}?delete_netdisk_file=true")
        self.assertEqual(200, second.status_code)
        self.assertFalse(get_resource_by_id(rid)[0])

    def test_r01_unavailable_owner_never_falls_back_or_removes_tracking(self):
        rid = self.owned()
        self.pool.get_client_by_account_id.return_value = None
        self.assertFalse(pan.del_share({"share_url": "https://pan.quark.cn/s/one", "file_id": "fid-one", "account_id": 71}))
        self.pool.get_candidate_accounts.assert_not_called()
        self.assertTrue(get_resource_by_id(rid)[0])

    def test_r01_expired_temp_delete_failure_is_retried(self):
        rid = self.owned()
        tid = self.expire_temp()
        with patch.object(temp, "del_share", side_effect=[False, True]):
            self.assertEqual(0, temp.cleanup_expired_temp_shares())
            self.assertTrue(get_resource_by_id(rid)[0])
            with closing(sqlite3.connect(self.db_path)) as db:
                self.assertEqual("active", db.execute("SELECT status FROM temp_share WHERE id=?", (tid,)).fetchone()[0])
            self.assertEqual(1, temp.cleanup_expired_temp_shares())
        self.assertFalse(get_resource_by_id(rid)[0])

    def test_r01_expired_resource_delete_failure_preserves_record(self):
        rid = self.owned()
        with closing(sqlite3.connect(self.db_path)) as db:
            db.execute("UPDATE resources SET created_at=datetime('now','-30 days') WHERE id=?", (rid,))
            db.commit()
        with patch.object(storage, "del_share", return_value=False):
            self.assertEqual(0, storage.cleanup_expired_resources(retention_days=1))
        self.assertTrue(get_resource_by_id(rid)[0])

    def test_r01_local_only_delete_keeps_temp_cleanup_tracking(self):
        rid = self.owned()
        create_temp_share_record("source", "review", "夸克网盘", "https://pan.quark.cn/s/one", "fid-one", 6)
        with patch.object(resources, "del_share") as remote:
            self.assertTrue(resources.delete_resource_and_share(rid, False)[0])
        remote.assert_not_called()
        self.assertIsNotNone(get_active_temp_share("source", "夸克网盘"))

    def test_r02_failed_new_and_duplicate_transfer_are_not_successes(self):
        payload = {"name": "review", "share_link": "https://pan.quark.cn/s/import",
                   "cloud_name": "夸克网盘", "save_to_netdisk": {"quark": True}}
        with patch.object(resources, "create_share", return_value=None):
            first = self.client.post("/admin/api/resources", json=payload)
            again = self.client.post("/admin/api/resources", json=payload)
        self.assertEqual(500, first.status_code)
        self.assertFalse(first.json["success"])
        self.assertFalse(again.json["success"])
        self.assertEqual(first.json["id"], again.json["id"])
        self.assertEqual(0, get_resource_by_id(first.json["id"])[2]["is_replaced"])

    def test_r02_create_no_account_or_failed_store_never_returns_input_as_success(self):
        payload = {"title": "review", "share_url": "https://pan.quark.cn/s/new", "save_to_netdisk": {"quark": True}}
        self.pool.get_candidate_accounts.return_value = []
        self.assertIsNone(pan.create_share(payload))
        self.assertFalse(self.client.post("/create_share", json=payload).json["success"])
        self.pool.get_candidate_accounts.return_value = [self.account]
        with patch.object(pan, "check_link", return_value={"state": "ok"}), patch.object(pan, "_handle_netdisk_operation", return_value=(None, None, None)):
            self.assertIsNone(pan.create_share(payload))

    def test_r02_existing_record_persists_actual_account_and_json_file_ids(self):
        rid = insert_resource_simple({"name": "review", "share_link": "https://pan.quark.cn/s/source", "cloud_name": "夸克网盘"})[2]
        with patch.object(pan, "check_link", return_value={"state": "ok"}), patch.object(pan, "_handle_netdisk_operation", return_value=(["a", "b"], "review", "https://pan.quark.cn/s/new")):
            result = pan.create_share({"id": rid, "share_url": "https://pan.quark.cn/s/source", "save_to_netdisk": {"quark": True}})
        self.assertIsNotNone(result)
        row = get_resource_by_id(rid)[2]
        self.assertEqual(["a", "b"], json.loads(row["file_id"]))
        self.assertEqual(71, row["account_id"])
        self.assertEqual("relay", row["origin_type"])

    def test_r03_aliyun_batch_checks_every_item_and_all_responses(self):
        cli = object.__new__(AliyunPanClient)
        cli.drive_id = "drive"
        cases = [([{"status": 403, "body": {"code": "Forbidden"}}], False),
                 ([{"status": 204, "body": {}}], True),
                 ([{"status": 404, "body": {"code": "NotFound"}}], True),
                 ([], False)]
        for response, expected in cases:
            with self.subTest(response=response):
                cli._request = Mock(return_value={"responses": response})
                self.assertEqual(expected, cli.del_file(["f1"]))
        cli._request = Mock(return_value={"responses": [{"status": 204}, {"status": 403}]})
        self.assertFalse(cli.del_file(["a", "b"]))
        cli._request = Mock(return_value={"responses": [{"status": 204}]})
        self.assertFalse(cli.del_file(["a", "b"]))

    def test_r04_quark_waits_for_completion(self):
        cli = QuarkPanClient("cookie")
        with patch.object(cli, "_request", side_effect=[{"status": 200, "data": {"status": 1}}, {"status": 200, "data": {"status": 2}}]) as network, patch("src.clients.quark_client.time.sleep"):
            self.assertEqual(2, cli.task("task")["data"]["status"])
            self.assertEqual(2, network.call_count)

    def test_r05_baidu_multiple_files_are_shared_and_deletable(self):
        with patch.object(BaiduPanClient, "_get_bdstoken", return_value="token"):
            cli = BaiduPanClient("cookie")
        with patch.object(cli, "_get_share_page_info", return_value=("sid", "uk", [1, 2], ["one.mkv", "two.mkv"])), patch.object(cli, "_transfer_file", side_effect=[101, 102]) as transfer, patch.object(cli, "_clean_ad_files", return_value=True), patch.object(cli, "add_ad"), patch.object(cli, "_create_share", return_value="https://pan.baidu.com/s/new") as share:
            file_id, _, url = cli.store("https://pan.baidu.com/s/1source")
        self.assertTrue(url)
        self.assertEqual([[1], [2]], [c.args[2] for c in transfer.call_args_list])
        share.assert_called_once_with([101, 102])
        with patch.object(cli, "del_file", return_value=True) as delete:
            self.assertTrue(pan._execute_delete(cli, file_id))
        delete.assert_called_once_with(["/one.mkv", "/two.mkv"])

    def test_r05_quark_list_reads_remaining_pages(self):
        cli = QuarkPanClient("cookie")
        first = [{"fid": str(i), "file_name": "video", "share_fid_token": "token"} for i in range(50)]
        with patch.object(cli, "_request", side_effect=[{"status": 200, "data": {"list": first}}, {"status": 200, "data": {"list": [{"fid": "last"}]}}]) as network:
            self.assertEqual(51, len(cli.detail("sid", "token")["list"]))
        self.assertEqual(2, network.call_count)

    def test_r05_baidu_records_actual_paths_after_name_conflicts(self):
        with patch.object(BaiduPanClient, "_get_bdstoken", return_value="token"):
            cli = BaiduPanClient("cookie")
        replies = [
            {"errno": 0, "extra": {"list": [{"to_fs_id": 101, "to": "/one(1).mkv"}]}},
            {"errno": 0, "extra": {"list": [{"to_fs_id": 102, "to": "/two(1).mkv"}]}},
        ]
        with patch.object(cli, "_get_share_page_info", return_value=("sid", "uk", [1, 2], ["one.mkv", "two.mkv"])), patch.object(cli, "_request", side_effect=replies), patch.object(cli, "_clean_ad_files", return_value=True), patch.object(cli, "add_ad"), patch.object(cli, "_create_share", return_value="https://pan.baidu.com/s/new"):
            file_id, _, link = cli.store("https://pan.baidu.com/s/1source")
        self.assertTrue(link)
        self.assertEqual(["/one(1).mkv", "/two(1).mkv"], json.loads(file_id))

    def test_r05_baidu_lists_remaining_share_pages(self):
        with patch.object(BaiduPanClient, "_get_bdstoken", return_value="token"):
            cli = BaiduPanClient("cookie")
        first = [{"fs_id": i, "server_filename": str(i)} for i in range(100)]
        with patch.object(cli, "_request", side_effect=[
            {"errno": 0, "share_id": 1, "uk": 2, "list": first},
            {"errno": 0, "list": [{"fs_id": 100, "server_filename": "last"}]},
        ]):
            result = cli._get_share_page_info("source")
        self.assertEqual(101, len(result[2]))
        self.assertEqual("last", result[3][-1])

    def test_r06_three_clients_send_url_passwords(self):
        quark = QuarkPanClient("cookie")
        with patch.object(quark, "_request", return_value={}) as network:
            quark.store("https://pan.quark.cn/s/source?pwd=abcd")
            self.assertEqual("abcd", network.call_args.kwargs["payload"]["passcode"])
        uc = UcPanClient("cookie")
        with patch.object(uc, "_request", return_value={}) as network:
            uc.store("https://drive.uc.cn/s/source?pwd=abcd")
            self.assertEqual("abcd", network.call_args.args[2]["passcode"])
        ali = object.__new__(AliyunPanClient)
        ali._post_anonymous = Mock(return_value={"file_infos": [{"file_id": "file"}]})
        ali._request = Mock(return_value={})
        ali.store("https://www.alipan.com/s/source?pwd=abcd")
        self.assertEqual("abcd", ali._request.call_args.args[2]["share_pwd"])

    def test_r06_separate_password_reaches_actual_transfer(self):
        with patch.object(pan, "check_link", return_value={"state": "ok"}), patch.object(pan, "_handle_netdisk_operation", return_value=("new", "review", "https://pan.quark.cn/s/out")) as operation:
            self.assertIsNotNone(pan.create_share({"title": "review", "share_url": "https://pan.quark.cn/s/in", "password": "abcd", "save_to_netdisk": {"quark": True}}))
        self.assertIn("pwd=abcd", operation.call_args.args[2])

    def test_r06_routes_and_import_preserve_separate_password(self):
        original = "https://pan.quark.cn/s/in"
        with patch("src.routes.search_routes.resolve_view_url", return_value={"mode": "original", "url": original}) as resolve:
            response = self.client.post("/api/view-link", json={"url": original, "password": "abcd"})
            self.assertEqual(200, response.status_code)
            self.assertIn("pwd=abcd", resolve.call_args.kwargs["original_url"])
        with patch("src.routes.api_v1_routes.get_transfer_api_key", return_value=""), patch("src.routes.api_v1_routes.check_link", return_value={"state": "ok"}), patch("src.routes.api_v1_routes.resolve_view_url", return_value={"mode": "temp_share", "url": original}) as resolve:
            response = self.client.post("/api/v1/transfer", json={"url": original, "password": "abcd"})
            self.assertEqual(200, response.status_code)
            self.assertIn("pwd=abcd", resolve.call_args.kwargs["original_url"])
        with patch.object(resources, "create_share", return_value={"file_id": "test"}) as transfer:
            self.assertTrue(resources.add_resource_and_share({"name": "review", "share_link": original, "password": "abcd", "save_to_netdisk": {"quark": True}})[0])
            self.assertIn("pwd=abcd", transfer.call_args.args[0]["share_url"])

    def test_r07_password_survives_sse_and_existing_field_positions(self):
        item = SearchResultItem("plugin:test", "review", "https://pan.baidu.com/s/1review#fragment", "百度网盘", password="abcd")
        with patch.object(search, "search_in_database", return_value=[]), patch.object(search, "iter_upstream_search_results", return_value=iter([[item]])):
            event = json.loads(list(search.generate_search_stream_events("review"))[-1])
        self.assertIn("?pwd=abcd#fragment", event["results"][0][2])
        self.assertEqual(11, len(event["results"][0]))
        self.assertEqual("百度网盘", event["results"][0][3])
        self.assertEqual("https://pan.baidu.com/s/x?pwd=abcd#fragment", attach_share_password("https://pan.baidu.com/s/x#fragment", "abcd"))

    def test_r08_first_viewers_create_one_transfer_and_one_temp_record(self):
        barrier = threading.Barrier(4)
        def viewer(_):
            barrier.wait(timeout=10)
            return temp.resolve_view_url("review", "https://pan.quark.cn/s/concurrent", "夸克网盘")
        with patch.object(temp, "create_share", return_value={"file_id": "concurrent", "share_url": "https://pan.quark.cn/s/out", "account_id": 71}) as transfer:
            with ThreadPoolExecutor(max_workers=4) as pool:
                replies = list(pool.map(viewer, range(4)))
        self.assertEqual(1, transfer.call_count)
        self.assertTrue(all(r["mode"] == "temp_share" for r in replies))
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(1, db.execute("SELECT count(*) FROM temp_share").fetchone()[0])

    def test_r08_file_lock_serializes_independent_processes(self):
        counter = Path(self.tempdir.name) / "counter.txt"
        counter.write_text("0", encoding="utf-8")
        program = """
import sys
from pathlib import Path
from src.db import connection
from src.utils.process_lock import resource_lock
connection.SQLITE_DB_PATH=sys.argv[1]
counter=Path(sys.argv[2])
for i in range(15):
    with resource_lock('regression-counter'):
        value=int(counter.read_text())
        counter.write_text(str(value+1))
"""
        processes = [subprocess.Popen([sys.executable, "-B", "-c", program, self.db_path, str(counter)], stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(3)]
        for proc in processes:
            _, error = proc.communicate(timeout=30)
            self.assertEqual(0, proc.returncode, error.decode(errors="replace"))
        self.assertEqual("45", counter.read_text())

    def test_r08_same_share_alias_reuses_registered_temp_link(self):
        with patch.object(temp, "create_share", return_value={"file_id": "same", "share_url": "https://pan.quark.cn/s/out"}) as transfer:
            first = temp.resolve_view_url("review", "https://pan.quark.cn/s/alias?utm_source=one")
            second = temp.resolve_view_url("review", "https://pan.quark.cn/s/alias?utm_source=two")
        self.assertEqual(first, second)
        self.assertEqual(1, transfer.call_count)

    def test_r09_copy_mode_never_transfers(self):
        config.save_frontend_link_mode("copy")
        with patch.object(temp, "create_share") as transfer:
            self.assertEqual("original", temp.resolve_view_url("review", "https://pan.quark.cn/s/source")["mode"])
        transfer.assert_not_called()

    def test_r10_cache_visibility_changes_and_api_remains_independent(self):
        item = SearchResultItem("hot", "review", "https://pan.quark.cn/s/source", "夸克网盘")
        config.save_frontend_display_netdisk_config(["夸克网盘"])
        with patch.object(search, "search_in_database", return_value=[item]), patch.object(search, "iter_upstream_search_results", return_value=iter([])):
            first = list(search.generate_search_stream_events("review", action="search.web"))
        self.assertEqual(1, len(json.loads(first[-1])["results"]))
        config.save_frontend_display_netdisk_config(["百度网盘"])
        with patch.object(search, "search_in_database", return_value=[item]), patch.object(search, "iter_upstream_search_results", return_value=iter([])):
            after = list(search.generate_search_stream_events("review", action="search.web"))
        self.assertEqual([], json.loads(after[-1])["results"])
        # API has its own visibility policy and cannot reuse the filtered web cache.
        with patch.object(search, "search_in_database", return_value=[item]), patch.object(search, "iter_upstream_search_results", return_value=iter([])):
            self.assertEqual(1, len(search.search_public_resources("review")[2]))

    def test_r11_passwords_have_distinct_cache_entries(self):
        engine = LinkCheckEngine()
        engine.clear_cache()
        detector = Mock()
        detector.can_handle.return_value = True
        detector.check.side_effect = lambda url, password, session: {"state": "ok" if password == "abcd" else "locked"}
        with patch.object(engine, "_detectors", [detector]):
            first = engine.check_link("https://pan.quark.cn/s/password")
            second = engine.check_link("https://pan.quark.cn/s/password?pwd=abcd")
            hit = engine.check_link("https://pan.quark.cn/s/password?pwd=abcd&x=1")
        self.assertEqual("locked", first["state"])
        self.assertEqual("ok", second["state"])
        self.assertEqual(2, detector.check.call_count)
        self.assertTrue(hit["cache_hit"])
        self.assertTrue(hit["url"].endswith("&x=1"))

    def test_r12_invalid_pagination_is_400(self):
        for query in ("page_size=0", "page_size=-1", "page=0", "page_size=1001"):
            with self.subTest(query=query):
                self.assertEqual(400, self.client.get("/admin/api/resources?" + query).status_code)
        self.assertEqual(200, self.client.get("/admin/api/resources?page_size=100").status_code)

    def test_r13_registration_failure_compensates_and_keeps_failed_cleanup_durable(self):
        with patch.object(temp, "create_share", return_value={"file_id": "orphan", "share_url": "https://pan.quark.cn/s/orphan", "account_id": 71}), patch.object(temp, "create_temp_share_record", return_value=None), patch.object(temp, "del_share", return_value=False):
            reply = temp.resolve_view_url("review", "https://pan.quark.cn/s/source")
        self.assertEqual("original", reply["mode"])
        files = list((Path(self.tempdir.name) / "pending-cleanup").glob("*.json"))
        self.assertEqual(1, len(files))
        self.assertEqual(71, json.loads(files[0].read_text(encoding="utf-8"))["account_id"])
        with patch.object(pan, "del_share", side_effect=[False, True]):
            self.assertEqual(0, retry_pending_cleanup())
            self.assertTrue(files[0].exists())
            self.assertEqual(1, retry_pending_cleanup())
        self.assertFalse(files[0].exists())

    def test_r13_resource_persistence_failure_never_returns_untracked_success(self):
        with patch.object(pan, "check_link", return_value={"state": "ok"}), patch.object(pan, "_handle_netdisk_operation", return_value=("orphan", "review", "https://pan.quark.cn/s/orphan")), patch.object(pan, "insert_resource", return_value=None), patch.object(pan, "del_share", return_value=True) as rollback:
            result = pan.create_share({"share_url": "https://pan.quark.cn/s/source", "save_to_netdisk": {"quark": True}})
        self.assertIsNone(result)
        self.assertEqual("orphan", rollback.call_args.args[0]["file_id"])
        self.assertEqual(71, rollback.call_args.args[0]["account_id"])

    def test_r13_registration_exception_compensates_but_reused_files_are_preserved(self):
        with patch.object(temp, "create_share", return_value={"file_id": "new", "share_url": "https://pan.quark.cn/s/new"}), patch.object(temp, "create_temp_share_record", side_effect=sqlite3.OperationalError("unavailable")), patch.object(temp, "del_share", return_value=True) as rollback:
            self.assertEqual("original", temp.resolve_view_url("review", "https://pan.quark.cn/s/source")["mode"])
            rollback.assert_called_once()
        with patch.object(temp, "create_share", return_value={"file_id": "owned", "share_url": "https://pan.quark.cn/s/owned", "reused": True}), patch.object(temp, "create_temp_share_record", return_value=None), patch.object(temp, "del_share") as rollback:
            self.assertEqual("original", temp.resolve_view_url("review", "https://pan.quark.cn/s/source")["mode"])
            rollback.assert_not_called()

    def test_r13_bad_recovery_record_does_not_block_other_cleanup(self):
        bad = Path(self.tempdir.name) / "pending-cleanup" / "000-invalid.json"
        bad.parent.mkdir(exist_ok=True)
        bad.write_text("invalid json", encoding="utf-8")
        first = enqueue_cleanup({"share_url": "https://pan.quark.cn/s/first", "file_id": "first", "delete_local": False})
        second = enqueue_cleanup({"share_url": "https://pan.quark.cn/s/second", "file_id": "second", "delete_local": False})
        def delete(payload):
            self.assertFalse(payload["delete_local"])
            if payload["file_id"] == "first":
                raise ConnectionError("offline")
            return True
        with patch.object(pan, "del_share", side_effect=delete):
            self.assertEqual(1, retry_pending_cleanup())
        self.assertTrue(bad.exists())
        self.assertTrue(first.exists())
        self.assertFalse(second.exists())


if __name__ == "__main__":
    unittest.main()
