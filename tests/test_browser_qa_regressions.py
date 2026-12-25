"""Regressions found during UI QA and its follow-up boundary checks."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from app import app
from src.db import connection
from src.db.resources import get_resource_by_id, insert_resource
from src.services import resource_service
from src.services import system_config_service as config
from src.utils.auth_utils import create_jwt_token
from src.utils.netdisk_utils import is_valid_resource_link


class ShopDemoFaultReviewTests(unittest.TestCase):
    def setUp(self):
        from flask import Flask, g, jsonify, request
        from types import SimpleNamespace
        from scripts.run_shop_demo import install_delivery_response_review
        self.app = Flask(__name__)
        self.app.config["TESTING"] = True
        self.commits = []

        @self.app.before_request
        def identify():
            if request.headers.get("X-Demo-Tenant") != "missing":
                g.distribution_context = SimpleNamespace(tenant_id=request.headers.get("X-Demo-Tenant", "one"))

        @self.app.route("/shop-api/v1/deliveries", methods=["GET", "POST"])
        @self.app.route("/other", methods=["POST"])
        def commit():
            mode = request.headers.get("X-Demo-Reply", "success")
            if mode == "invalid-json": return "not JSON", 202
            if mode == "bad-data": return jsonify(success=True, data=[]), 202
            if mode == "business-error": return jsonify(success=False, data={"delivery_id": "receipt"}), 202
            if mode == "rejected": return jsonify(success=False, message="rejected"), 409
            self.commits.append(request.headers.get("X-Demo-Tenant", "one"))
            return jsonify(success=True, data={"delivery_id": "synthetic-receipt"}), 202

        install_delivery_response_review(self.app, {"one", "two", "three"})
        self.client = self.app.test_client()

    def test_response_is_failed_after_the_original_route_committed(self):
        response = self.client.post("/shop-api/v1/deliveries")
        self.assertEqual(["one"], self.commits)
        self.assertEqual(503, response.status_code)
        self.assertEqual("DEMO_RESPONSE_FAILURE", response.json["code"])
        self.assertNotIn("data", response.json)
        self.assertEqual("no-store", response.headers["Cache-Control"])
        self.assertEqual("committed-delivery-response", response.headers["X-Demo-Fault"])

    def test_each_synthetic_shop_gets_one_fault_then_original_response(self):
        for owner in ("one", "two", "three"):
            headers = {"X-Demo-Tenant": owner}
            self.assertEqual(503, self.client.post("/shop-api/v1/deliveries", headers=headers).status_code)
            response = self.client.post("/shop-api/v1/deliveries", headers=headers)
            self.assertEqual((202, "synthetic-receipt"), (response.status_code, response.json["data"]["delivery_id"]))
        self.assertEqual(6, len(self.commits))

    def test_unknown_or_missing_owner_is_never_faulted(self):
        for owner in ("missing", "MAIN", "unknown"):
            self.assertEqual(202, self.client.post("/shop-api/v1/deliveries", headers={"X-Demo-Tenant": owner}).status_code)
        self.assertEqual(503, self.client.post("/shop-api/v1/deliveries").status_code)

    def test_non_post_and_other_paths_do_not_consume_the_fault(self):
        self.assertEqual(202, self.client.get("/shop-api/v1/deliveries").status_code)
        self.assertEqual(202, self.client.post("/other").status_code)
        self.assertEqual(503, self.client.post("/shop-api/v1/deliveries").status_code)

    def test_rejected_or_malformed_replies_are_unchanged_and_do_not_consume_the_fault(self):
        for mode, expected in (("invalid-json", 202), ("bad-data", 202), ("business-error", 202), ("rejected", 409)):
            with self.subTest(mode=mode):
                response = self.client.post("/shop-api/v1/deliveries", headers={"X-Demo-Reply": mode})
                self.assertEqual(expected, response.status_code)
                self.assertNotIn("X-Demo-Fault", response.headers)
        self.assertEqual(503, self.client.post("/shop-api/v1/deliveries").status_code)

    def test_concurrent_submissions_have_exactly_one_injected_response(self):
        from concurrent.futures import ThreadPoolExecutor

        def submit(_):
            with self.app.test_client() as client:
                return client.post("/shop-api/v1/deliveries").status_code

        with ThreadPoolExecutor(max_workers=4) as pool:
            statuses = list(pool.map(submit, range(8)))
        self.assertEqual(1, statuses.count(503))
        self.assertEqual(7, statuses.count(202))
        self.assertEqual(8, len(self.commits))


class BrowserQaRegressions(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="pan-browser-qa-")
        self.addCleanup(directory.cleanup)
        self.database = str(Path(directory.name) / "qa.db")
        for item in (patch.object(connection, "SQLITE_DB_PATH", self.database),
                     patch.object(connection, "_db_initialized", False),
                     patch.object(config, "init_default_search_sources"),
                     patch.dict(app.config, {"TESTING": True})):
            item.start()
            self.addCleanup(item.stop)
        connection.init_sqlite_db()
        self.client = app.test_client()
        self.client.set_cookie("token", create_jwt_token())

    def add(self, url="https://pan.quark.cn/s/qa-owned"):
        return insert_resource({"name": "QA owned", "share_link": url, "cloud_name": "夸克网盘",
                                "file_id": "qa-owned-file", "account_id": 91, "health_status": "ok"})

    def test_add_invalid_link_does_not_enter_library(self):
        for url in ("这不是网盘链接", "javascript:alert(1)", "data:text/html,x", "http://", "https:///invalid", "https://host:bad/x"):
            with self.subTest(url=url):
                response = self.client.post("/admin/api/resources", json={"name": "QA", "share_link": url})
                self.assertEqual(400, response.status_code)
                self.assertFalse(response.json["success"])
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM resources").fetchone()[0])

    def test_supported_links_can_be_saved_and_duplicates_reuse_record(self):
        for url in ("https://pan.quark.cn/s/qa?pwd=abcd", "https://example.com/share", "magnet:?xt=urn:btih:abcdef", "thunder://QUFodHRwOi8vZXhhbXBsZS5jb21aWg==", "ed2k://|file|QA.mkv|123|" + "a" * 32 + "|/"):
            with self.subTest(url=url):
                first = self.client.post("/admin/api/resources", json={"name": " QA ", "share_link": url})
                again = self.client.post("/admin/api/resources", json={"name": "QA", "share_link": url})
                self.assertEqual(201, first.status_code)
                self.assertEqual(first.json["id"], again.json["id"])
                self.assertEqual("QA", get_resource_by_id(first.json["id"])[2]["name"])

    def test_bad_json_and_whitespace_titles_return_validation_error(self):
        for payload in (None, [], [1], "text", {"name": "  ", "share_link": "https://example.com"},
                        {"name": 42, "share_link": "https://example.com"},
                        {"name": "QA", "share_link": "https://example.com", "save_to_netdisk": [True]}):
            with self.subTest(payload=payload):
                self.assertEqual(400, self.client.post("/admin/api/resources", json=payload).status_code)

    def test_invalid_edit_cannot_erase_existing_link(self):
        rid = self.add()
        before = get_resource_by_id(rid)[2]
        for payload in ([], {"name": "QA"}, {"name": "QA", "share_link": "bad"}):
            self.assertEqual(400, self.client.put(f"/admin/api/resources/{rid}", json=payload).status_code)
        self.assertEqual(before, get_resource_by_id(rid)[2])

    def test_edit_title_retains_owner_and_health(self):
        rid = self.add()
        payload = {"name": "QA renamed", "share_link": "https://pan.quark.cn/s/qa-owned", "cloud_name": "夸克网盘"}
        self.assertEqual(200, self.client.put(f"/admin/api/resources/{rid}", json=payload).status_code)
        row = get_resource_by_id(rid)[2]
        self.assertEqual(("QA renamed", "qa-owned-file", 91, 1, "ok"),
                         tuple(row[key] for key in ("name", "file_id", "account_id", "is_replaced", "health_status")))

    def test_edit_link_resets_stale_owner_and_health(self):
        rid = self.add()
        response = self.client.put(f"/admin/api/resources/{rid}", json={"name": "QA changed", "share_link": "https://pan.baidu.com/s/qa-new"})
        self.assertEqual(200, response.status_code)
        row = get_resource_by_id(rid)[2]
        self.assertEqual((None, None, 0, "unknown", None, "百度网盘"),
                         tuple(row[key] for key in ("file_id", "account_id", "is_replaced", "health_status", "checked_at", "cloud_name")))

    def test_edit_to_duplicate_link_is_conflict_and_preserves_mapping(self):
        rid = self.add()
        self.client.post("/admin/api/resources", json={"name": "other", "share_link": "https://example.com/other"})
        response = self.client.put(f"/admin/api/resources/{rid}", json={"name": "QA", "share_link": "https://example.com/other"})
        self.assertEqual(409, response.status_code)
        self.assertEqual("qa-owned-file", get_resource_by_id(rid)[2]["file_id"])

    def test_string_false_never_triggers_cloud_deletion(self):
        rid = self.add()
        with patch.object(resource_service, "del_share") as remote:
            response = self.client.delete(f"/admin/api/resources/{rid}", json={"delete_netdisk_file": "false"})
        self.assertEqual(400, response.status_code)
        remote.assert_not_called()
        self.assertTrue(get_resource_by_id(rid)[0])

    def test_boolean_false_deletes_local_row_only(self):
        rid = self.add()
        with patch.object(resource_service, "del_share") as remote:
            response = self.client.delete(f"/admin/api/resources/{rid}", json={"delete_netdisk_file": False})
        self.assertEqual(200, response.status_code)
        remote.assert_not_called()
        self.assertFalse(get_resource_by_id(rid)[0])

    def test_invalid_audit_options_do_not_start_scan(self):
        with patch("src.services.resource_health_service.audit_resources_batch") as audit:
            for payload in ([], {"limit": "bad"}, {"max_workers": 1.5}, {"ids": []}, {"ids": [True]}, {"ids": [-1]}, {"ids": "1"}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.client.post("/admin/api/resources/audit", json=payload).status_code)
            audit.assert_not_called()

    def test_invalid_cleanup_options_do_not_start_cleanup(self):
        with patch("src.services.resource_health_service.cleanup_dead_resources") as cleanup:
            for payload in ([], {"limit": "bad"}, {"dry_run": "false"}, {"limit": True}):
                with self.subTest(payload=payload):
                    self.assertEqual(400, self.client.post("/admin/api/resources/cleanup-dead", json=payload).status_code)
            cleanup.assert_not_called()

    def test_malformed_json_cannot_start_deletion_or_audit(self):
        rid = self.add()
        with patch("src.services.resource_health_service.cleanup_dead_resources") as cleanup, patch("src.services.resource_health_service.audit_resources_batch") as audit, patch.object(resource_service, "del_share") as remote:
            for path, method in (("/admin/api/resources/cleanup-dead", "POST"), ("/admin/api/resources/audit", "POST"), (f"/admin/api/resources/{rid}", "DELETE")):
                for content in ('{"dry_run":', 'null'):
                    with self.subTest(path=path, content=content):
                        response = self.client.open(path, method=method, data=content, content_type="application/json")
                        self.assertEqual(400, response.status_code)
            cleanup.assert_not_called()
            audit.assert_not_called()
            remote.assert_not_called()
        self.assertTrue(get_resource_by_id(rid)[0])

    def test_link_validation_rejects_credentials_and_malformed_urls(self):
        for url in ("https://user:secret@example.com/", "https://example.com\\other", "https://example.com:0", "https://example.com/a b", "magnet:?dn=no-hash", "thunder://", "ed2k://bad"):
            with self.subTest(url=url):
                self.assertFalse(is_valid_resource_link(url))

    def test_public_status_never_exposes_transfer_key(self):
        config.save_transfer_api_key("qa-private-transfer-key")
        anonymous = app.test_client()
        response = anonymous.get("/api/v1/status")
        self.assertEqual(200, response.status_code)
        self.assertNotIn("qa-private-transfer-key", response.get_data(as_text=True))
        self.assertNotIn("transfer_api_key", response.json["api_mode"])
        self.assertTrue(response.json["api_mode"]["transfer_api_key_configured"])
        protected = anonymous.post("/api/v1/transfer", json={"url": "https://pan.quark.cn/s/qa"})
        self.assertEqual(401, protected.status_code)
        self.assertEqual("qa-private-transfer-key", self.client.get("/admin/api/api-mode-config").json["config"]["transfer_api_key"])
