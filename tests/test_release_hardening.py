"""Regression reproductions for the production-readiness findings."""
import base64
import csv
import io
import json
import os
import unittest
from unittest.mock import patch

from flask import Flask

from app import app
from src.db.accounts import create_account, delete_account, get_account_by_id, update_account
from src.db.distribution import DistributionError, read_connection, transaction
from src.db.system_configs import get_config_value
from src.routes.api_v1_routes import api_v1_bp
from src.routes.search_routes import search_bp
from src.services.account_pool_manager import AccountPoolManager, _aliyun_refresh_token
from src.services.admin_auth_service import ADMIN_AUTH_CONFIG_KEY, get_admin_auth_config, verify_admin_credentials
from src.services.agent_account_service import transfer_account_client
from src.services.credential_rotation_service import purge_migrated_cookie_table, rotate_page
from src.services.distribution_preflight_service import main_credentials_ready
from src.utils.auth_utils import admin_request_csrf, create_jwt_token
import test_aliyun_token_rotation as aliyun_fixtures
import test_distribution_credential_rotation as vault_fixtures


class LegacySurfaceTests(unittest.TestCase):
    def test_disabled_old_writes_are_guarded_before_probes_or_transfer(self):
        web = Flask(__name__)
        web.config["DISTRIBUTION_ENABLED"] = True
        web.register_blueprint(api_v1_bp)
        web.register_blueprint(search_bp)
        client = web.test_client()
        source = "https://pan.quark.cn/s/test"
        with (patch("src.routes.api_v1_routes.check_link") as probe,
              patch("src.routes.api_v1_routes.resolve_view_url") as api_write,
              patch("src.routes.search_routes.resolve_view_url") as web_write,
              patch("src.routes.search_routes.is_frontend_enabled", return_value=True)):
            for host in ("main.test", "shop.test"):
                headers = {"Host": host}
                self.assertEqual(403, client.post("/api/v1/transfer", headers=headers,
                    json={"url": source, "skip_check": True, "allow_original": True}).status_code)
                result = client.post("/api/view-link", headers=headers, json={"url": source, "password": "1234"})
                self.assertEqual("original", result.json["mode"])
                self.assertEqual(source + "?pwd=1234", result.json["url"])
            self.assertEqual(400, client.post("/api/view-link", json={"url": "javascript:alert(1)"}).status_code)
            probe.assert_not_called()
            api_write.assert_not_called()
            web_write.assert_not_called()

    def test_hash_literal_fails_without_mutating_auth_config(self):
        config = get_admin_auth_config()
        before = get_config_value(ADMIN_AUTH_CONFIG_KEY)
        self.assertFalse(verify_admin_credentials(config["username"], config["password_hash"])[0])
        self.assertEqual(before, get_config_value(ADMIN_AUTH_CONFIG_KEY))

    def test_cookie_mutations_require_csrf_and_reject_sibling_origins(self):
        token = create_jwt_token()
        client = app.test_client()
        client.set_cookie("token", token)
        endpoints = [("/admin/api/logs/clear", "POST"), ("/admin/api/accounts/import-csv", "POST"),
                     ("/api/temp-shares/cleanup", "POST"), ("/admin/api/credential-config", "POST")]
        with patch.dict(app.config, ADMIN_COOKIE_SECURE=True):
            for endpoint, method in endpoints:
                self.assertEqual(403, client.open(endpoint, method=method, json={}).status_code)
                self.assertEqual(403, client.open(endpoint, method=method, json={},
                    headers={"Origin": "http://sibling.localhost", "X-Admin-CSRF": admin_request_csrf(token)}).status_code)
            self.assertEqual(200, client.post("/admin/api/credential-config", json={},
                headers={"Origin": "http://localhost", "X-Admin-CSRF": admin_request_csrf(token)}).status_code)
        self.assertEqual(405, client.get("/logout").status_code)

    def test_main_status_export_and_edit_keep_credentials_private(self):
        secret = "private-synthetic-main-cookie"
        account = create_account({"cloud_name": "夸克网盘", "account_name": "=1+1",
                                  "credential": secret, "extra_data": {"private": secret}})
        self.addCleanup(delete_account, account)
        client = app.test_client()
        client.set_cookie("token", create_jwt_token())
        for endpoint in ("/admin/api/credential-config", "/admin/api/accounts", "/admin/api/accounts/export-csv"):
            result = client.get(endpoint)
            self.assertEqual(200, result.status_code)
            self.assertEqual("no-store", result.headers["Cache-Control"])
            self.assertNotIn(secret, result.get_data(as_text=True))
            if result.mimetype == "text/csv":
                rows = list(csv.reader(io.StringIO(result.get_data(as_text=True))))
                self.assertIn("'=1+1", [row[1] for row in rows])
        result = client.put(f"/admin/api/accounts/{account}", json={"account_name": "new label", "credential": ""})
        self.assertEqual(200, result.status_code)
        self.assertNotIn(secret, result.get_data(as_text=True))
        self.assertEqual(secret, get_account_by_id(account)["credential"])

    def test_svg_and_html_disguised_as_logo_are_refused(self):
        client = app.test_client()
        client.set_cookie("token", create_jwt_token())
        for name in ("image.svg", "image.png"):
            result = client.post("/api/site/logo/upload", data={"file": (io.BytesIO(b"<script>1</script>"), name)})
            self.assertEqual(400, result.status_code)

    def test_manual_share_failures_do_not_echo_request_or_provider_secrets(self):
        client = app.test_client()
        client.set_cookie("token", create_jwt_token())
        for endpoint in ("create_share", "del_share"):
            with (patch(f"src.routes.search_routes.{endpoint}", side_effect=ValueError("private-provider-output")),
                  patch("src.routes.search_routes.record_log") as audit):
                result = client.post(f"/{endpoint}", json={"share_url": "https://pan.quark.cn/s/private?pwd=secret",
                                                          "password": "private-extraction-code"})
                self.assertEqual(500, result.status_code)
                for private in ("private-provider-output", "private-extraction-code", "?pwd=secret"):
                    self.assertNotIn(private, result.get_data(as_text=True))
                    self.assertNotIn(private, str(audit.call_args))


class MainCredentialStorageTests(unittest.TestCase):
    setUp = vault_fixtures.DistributionCredentialRotationTests.setUp
    raw = vault_fixtures.DistributionCredentialRotationTests.raw
    target = vault_fixtures.DistributionCredentialRotationTests.target

    def test_main_migration_key_rotation_and_release_write(self):
        with transaction(self.path) as conn:
            identity = conn.execute("""INSERT INTO cloud_accounts(cloud_name,account_name,credential,extra_data)
                VALUES('阿里云盘','main','legacy-private',?)""", (json.dumps({"refresh_token": "effective-private"}),)).lastrowid
            conn.execute("CREATE TABLE cookie_config (cookie TEXT)")
            conn.execute("INSERT INTO cookie_config VALUES('legacy-private')")
            conn.execute("INSERT INTO system_config(config_key,config_value) VALUES('migration_cookie_config_v1','{}')")
        with read_connection(self.path) as conn:
            self.assertFalse(main_credentials_ready(conn, self.vault))
        self.assertEqual(1, rotate_page(self.path, vault=self.vault, include_main=True, apply=True)["rotated"])
        self.assertEqual("effective-private", self.vault.decrypt(self.raw(identity))["extra_data"]["refresh_token"])
        with read_connection(self.path) as conn:
            self.assertFalse(main_credentials_ready(conn, self.vault))
        purge_migrated_cookie_table(self.path)
        target = self.target()
        self.assertEqual(1, rotate_page(self.path, vault=target, include_main=True, apply=True)["rotated"])
        with read_connection(self.path) as conn:
            self.assertTrue(main_credentials_ready(conn, target))
            with self.assertRaises(DistributionError):
                main_credentials_ready(conn, self.vault)
        self.app.config.update(DISTRIBUTION_CREDENTIAL_KEYS={
            **self.keys, "v2": base64.b64encode(target.keys["v2"]).decode()}, DISTRIBUTION_CREDENTIAL_ACTIVE_KEY="v2")
        with (patch.dict(os.environ, PAN_RELAY_RELEASE_CREDENTIALS="1"),
              patch("src.db.connection.SQLITE_DB_PATH", self.path), self.app.app_context()):
            new_id = create_account({"cloud_name": "夸克网盘", "account_name": "new", "credential": "new-private"})
            self.assertEqual("new-private", get_account_by_id(new_id)["credential"])
            self.assertTrue(update_account(new_id, {"credential": "replacement-private"}))
            row = self.raw(new_id)
            self.assertEqual(2, row["credential_generation"])
            self.assertIsNone(row["extra_data"])
            self.assertEqual("replacement-private", target.decrypt(row)["credential"])


class MainKeepaliveTests(unittest.TestCase):
    setUp = aliyun_fixtures.AliyunTokenRotationTests.setUp
    transport = aliyun_fixtures.AliyunTokenRotationTests.transport

    def test_keepalive_shares_the_delivery_lease_and_updates_effective_token(self):
        from test_aliyun_token_rotation import SUBJECT
        with transaction(self.f.path) as conn:
            identity = conn.execute("""INSERT INTO cloud_accounts(cloud_name,account_name,credential,extra_data,is_valid,provider_subject)
                VALUES('阿里云盘','main','base',?,1,?)""", (json.dumps({"refresh_token": "old-token", "metadata": "keep"}), SUBJECT)).lastrowid
        pool = AccountPoolManager.get_instance()
        with patch("src.db.connection.SQLITE_DB_PATH", self.f.path):
            with transfer_account_client("MAIN", identity, self.f.path):
                self.assertFalse(pool.inspect_and_refresh_account(identity)[0])
                self.assertEqual([], self.calls)
            with patch("requests.sessions.Session.request", new=self.transport()):
                self.assertTrue(pool.inspect_and_refresh_account(identity)[0])
        row = self.f.raw(identity)
        self.assertEqual(1, row["credential_generation"])
        self.assertEqual("new-token", _aliyun_refresh_token(row["credential"], row["extra_data"]))
        self.assertEqual("keep", json.loads(row["extra_data"])["metadata"])
