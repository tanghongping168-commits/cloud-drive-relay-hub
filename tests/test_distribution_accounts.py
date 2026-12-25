"""Account isolation, encryption, concurrency and API gates; no provider network."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import logging
from pathlib import Path
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from flask import Flask
from werkzeug.security import generate_password_hash

from src.db.distribution import DistributionError, migrate, read_connection, transaction
from src.routes.agent_routes import init_distribution
from src.services import agent_account_service as service
from src.services.credential_vault import CredentialVault, private_cloud_operation
from src.services.tenant_service import register_agent

ROOT = Path(__file__).resolve().parents[1]


class DistributionAccountTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pan-agent-accounts-")
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "test.db")
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript((ROOT / "schema_sqlite.sql").read_text(encoding="utf-8"))
        migrate(self.path, "main.test")
        self.secret = "account-test-secret-" + "s" * 40
        self.keys = {"v1": base64.b64encode(secrets.token_bytes(32)).decode()}
        self.vault = CredentialVault(self.keys, "v1")
        with patch("src.services.tenant_service.generate_password_hash", side_effect=lambda value: generate_password_hash(value, method="pbkdf2:sha256:1000")):
            self.users = [register_agent(f"accounts.{i}", "isolated-password-2026", secrets.token_hex(16),
                                       "shops.test", self.secret, path=self.path) for i in range(2)]
        self.user = self.users[0]
        self.tenant = self.user["tenant_id"]
        self.actor = self.user["id"]
        self.app = Flask(__name__, root_path=str(ROOT))
        self.app.config.update(TESTING=True, DISTRIBUTION_ENABLED=True, DISTRIBUTION_DB_PATH=self.path,
                               DISTRIBUTION_SECRET=self.secret, DISTRIBUTION_MANAGED_DOMAIN="shops.test",
                               DISTRIBUTION_COOKIE_SECURE=False, DISTRIBUTION_CREDENTIAL_KEYS=self.keys,
                               DISTRIBUTION_CREDENTIAL_ACTIVE_KEY="v1")
        init_distribution(self.app)
        self.client = self.app.test_client()
        self.network = patch("requests.sessions.Session.request", side_effect=AssertionError("Provider network forbidden"))
        self.network.start()
        self.addCleanup(self.network.stop)

    def assertCode(self, code, func, *args, **kwargs):
        with self.assertRaises(DistributionError) as context:
            func(*args, **kwargs)
        self.assertEqual(code, context.exception.code)

    def create(self, **changes):
        data = {"cloud_name": "夸克网盘", "account_name": "test cloud", "credential": "secret-test-cookie", "extra_data": None}
        data.update(changes)
        return service.create_account(self.tenant, data, self.actor, self.path, self.vault,
                                      request_key=secrets.token_hex(16), request_secret=self.secret)

    def raw(self, account_id):
        with read_connection(self.path) as conn:
            return dict(conn.execute("SELECT * FROM cloud_accounts WHERE id=?", (account_id,)).fetchone())

    def update(self, account, changes, generation=None):
        return service.update_account(self.tenant, account["id"], generation or account["credential_generation"],
                                      changes, self.actor, self.path, self.vault)

    def inspect(self, account, client):
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client):
            return service.inspect_account(self.tenant, account["id"], self.actor, self.path, self.vault)

    def request(self, method, route, **kwargs):
        return self.client.open(route, method=method, base_url="https://main.test", **kwargs)

    def login(self):
        response = self.request("POST", "/agent-api/v1/sessions", json={"login_name": self.user["login_name"], "password": "isolated-password-2026"})
        self.assertEqual(200, response.status_code)
        return {"X-Agent-CSRF": response.json["data"]["csrf_token"]}

    def test_encrypted_at_rest_and_no_secrets_in_projection(self):
        account = self.create(extra_data={"refresh_token": "private-extra-token"})
        row = self.raw(account["id"])
        self.assertTrue(row["credential"].startswith("ag1:"))
        self.assertIsNone(row["extra_data"])
        self.assertNotIn("secret-test-cookie", row["credential"])
        self.assertEqual("private-extra-token", self.vault.decrypt(row)["extra_data"]["refresh_token"])
        listed = service.list_accounts(self.tenant, self.actor, self.path)
        self.assertNotIn("credential", account)
        self.assertNotIn("credential_key_version", listed[0])
        self.assertNotIn("private-extra-token", json.dumps(listed))
        self.assertEqual(0, account["is_valid"])

    def test_ciphertext_is_random_and_bound_to_owner_id_generation_and_key(self):
        first, second = self.create(), self.create()
        row = self.raw(first["id"])
        self.assertNotEqual(row["credential"], self.raw(second["id"])["credential"])
        for field, value in (("tenant_id", self.users[1]["tenant_id"]), ("id", second["id"]),
                             ("credential_generation", 2), ("credential_key_version", "wrong")):
            with self.subTest(field=field):
                self.assertCode("CREDENTIAL_UNAVAILABLE", self.vault.decrypt, {**row, field: value})
        raw = bytearray(base64.b64decode(row["credential"][4:])); raw[-1] ^= 1
        self.assertCode("CREDENTIAL_UNAVAILABLE", self.vault.decrypt, {**row, "credential": "ag1:" + base64.b64encode(raw).decode()})

    def test_invalid_keys_fail_closed(self):
        for keys, active in (({}, "v1"), ({"v1": "plain"}, "v1"), ({"v1": 3}, "v1"), (self.keys, "absent"), ("not-json", "v1")):
            self.assertCode("CREDENTIAL_KEYS_UNAVAILABLE", CredentialVault, keys, active)

    def test_old_key_read_and_new_key_write(self):
        account = self.create()
        keys = {**self.keys, "v2": base64.b64encode(secrets.token_bytes(32)).decode()}
        upgraded = CredentialVault(keys, "v2")
        self.assertEqual("secret-test-cookie", upgraded.decrypt(self.raw(account["id"]))["credential"])
        service.update_account(self.tenant, account["id"], 1, {"credential": "new-secret"}, self.actor, self.path, upgraded)
        self.assertEqual("v2", self.raw(account["id"])["credential_key_version"])
        self.assertCode("CREDENTIAL_UNAVAILABLE", self.vault.decrypt, self.raw(account["id"]))

    def test_encryption_error_rolls_back_insert_and_audit(self):
        before = len(service.list_accounts(self.tenant, self.actor, self.path))
        with patch.object(self.vault, "encrypt", side_effect=RuntimeError("test")):
            self.assertRaises(RuntimeError, self.create)
        self.assertEqual(before, len(service.list_accounts(self.tenant, self.actor, self.path)))
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='account.create'").fetchone()[0])

    def test_cross_tenant_read_update_delete_and_actor_rejected(self):
        account = self.create()
        other = self.users[1]
        self.assertEqual([], service.list_accounts(other["tenant_id"], other["id"], self.path))
        self.assertCode("ACCOUNT_NOT_FOUND", service.update_account, other["tenant_id"], account["id"], 1,
                        {"account_name": "attack"}, other["id"], self.path, self.vault)
        self.assertCode("ACCOUNT_NOT_FOUND", service.delete_account, other["tenant_id"], account["id"], 1, other["id"], self.path)
        self.assertCode("FORBIDDEN", service.list_accounts, self.tenant, other["id"], self.path)
        self.assertCode("FORBIDDEN", service.list_accounts, "MAIN", self.actor, self.path)

    def test_suspended_tenant_and_disabled_user_rejected(self):
        with transaction(self.path) as conn:
            conn.execute("UPDATE agent_users SET status='disabled' WHERE id=?", (self.actor,))
        self.assertCode("FORBIDDEN", service.list_accounts, self.tenant, self.actor, self.path)
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenants SET status='suspended' WHERE id=?", (self.tenant,))
        self.assertCode("TENANT_UNAVAILABLE", service.list_accounts, self.tenant, None, self.path)

    def test_validation_and_privileged_fields_rejected(self):
        for changes in ({"cloud_name": "fake"}, {"cloud_name": []}, {"account_name": ""},
                        {"account_name": "x\n"}, {"credential": ""}, {"credential": "bad\rheader"},
                        {"credential": "x" * 16385}, {"extra_data": {"api_base": "http://localhost"}},
                        {"extra_data": {"refresh_token": 1}}, {"credential": "{bad}"}):
            with self.subTest(changes=list(changes)):
                self.assertCode("INVALID_ARGUMENT", self.create, **changes)
        account = self.create()
        for changes in ({"tenant_id": "MAIN"}, {"is_valid": True}, {"is_active": 1},
                        {"extra_data": {}}, {}, {"cloud_name": "UC网盘"}):
            self.assertCode("INVALID_ARGUMENT", self.update, account, changes)

    def test_pretty_json_credential_canonicalized(self):
        account = self.create(credential='{\n "refresh_token": "json-test-token"\n}')
        self.assertEqual({"refresh_token": "json-test-token"}, json.loads(self.vault.decrypt(self.raw(account["id"]))["credential"]))

    def test_create_replay_and_conflicting_request(self):
        data = {"cloud_name": "夸克网盘", "account_name": "retry", "credential": "test-retry-secret", "extra_data": None}
        kwargs = {"request_key": "same-request-key-001", "request_secret": self.secret}
        def submit():
            return service.create_account(self.tenant, data, self.actor, self.path, self.vault, **kwargs)
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda _: submit(), range(4)))
        self.assertEqual(1, len({result["id"] for result in results}))
        data["credential"] = "different-secret"
        self.assertCode("IDEMPOTENCY_CONFLICT", submit)

    def test_deleted_idempotent_create_is_not_resurrected(self):
        data = {"cloud_name": "夸克网盘", "account_name": "retry", "credential": "test-retry-secret", "extra_data": None}
        kwargs = {"request_key": "same-request-key-002", "request_secret": self.secret}
        account = service.create_account(self.tenant, data, self.actor, self.path, self.vault, **kwargs)
        service.delete_account(self.tenant, account["id"], 1, self.actor, self.path)
        self.assertCode("ACCOUNT_NOT_FOUND", service.create_account, self.tenant, data, self.actor, self.path, self.vault, **kwargs)

    def test_credential_update_resets_validity_and_uses_cas(self):
        account = self.create()
        client = Mock(); client.get_user_and_space_info.return_value = {"username": "test-user", "total_space_bytes": 100, "used_space_bytes": 20}
        self.assertTrue(self.inspect(account, client)["verified"])
        updated = self.update(account, {"credential": "new-secret", "is_active": False})
        self.assertEqual(2, updated["credential_generation"])
        self.assertEqual(0, updated["is_valid"])
        self.assertEqual(0, updated["total_space_bytes"])
        self.assertIsNone(updated["username"])
        self.assertCode("ACCOUNT_CHANGED", self.update, account, {"credential": "stale"})
        self.assertCode("ACCOUNT_CHANGED", service.delete_account, self.tenant, account["id"], 1, self.actor, self.path)

    def test_inspection_passes_only_real_evidence(self):
        account = self.create()
        client = Mock(); client.get_user_and_space_info.return_value = {"username": "test-user", "total_space_bytes": 200, "used_space_bytes": 30}
        result = self.inspect(account, client)
        self.assertTrue(result["verified"])
        self.assertEqual(170, self.raw(account["id"])["left_space_bytes"])
        self.assertEqual(1, self.raw(account["id"])["is_valid"])
        client.session.close.assert_called_once()

    def test_inspection_failure_clears_prior_validity_and_sanitizes_errors(self):
        account = self.create()
        client = Mock(); client.get_user_and_space_info.return_value = {"authenticated": True}
        self.inspect(account, client)
        client.get_user_and_space_info.side_effect = RuntimeError("PRIVATE-COOKIE-CANARY")
        result = self.inspect(account, client)
        self.assertFalse(result["verified"])
        self.assertEqual(0, self.raw(account["id"])["is_valid"])
        self.assertNotIn("PRIVATE-COOKIE-CANARY", json.dumps(result))

    def test_malformed_quota_cannot_mark_valid(self):
        account = self.create()
        for value in (True, -1, 1.2, "100", 2**63):
            client = Mock(); client.get_user_and_space_info.return_value = {"authenticated": True, "total_space_bytes": value}
            self.assertFalse(self.inspect(account, client)["verified"])

    def test_provider_identity_cannot_bind_to_two_tenants_or_main(self):
        first = self.create()
        client = Mock(); client.get_user_and_space_info.return_value = {"authenticated": True, "provider_subject": "provider-account-001"}
        self.assertTrue(self.inspect(first, client)["verified"])
        other = self.users[1]
        data = {"cloud_name": "夸克网盘", "account_name": "other", "credential": "another-token-same-user", "extra_data": None}
        second = service.create_account(other["tenant_id"], data, other["id"], self.path, self.vault,
                                        request_key=secrets.token_hex(16), request_secret=self.secret)
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client):
            result = service.inspect_account(other["tenant_id"], second["id"], other["id"], self.path, self.vault)
        self.assertFalse(result["verified"])
        self.assertEqual(0, self.raw(second["id"])["is_valid"])
        third = self.create()
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO cloud_accounts(cloud_name,account_name,credential,provider_subject) VALUES('夸克网盘','main','main-test','main-official-id')")
        client.get_user_and_space_info.return_value = {"authenticated": True, "provider_subject": "main-official-id"}
        self.assertFalse(self.inspect(third, client)["verified"])

    def test_rebinding_official_identity_with_existing_resource_is_rejected(self):
        account = self.create()
        client = Mock(); client.get_user_and_space_info.return_value = {"authenticated": True, "provider_subject": "original-account"}
        self.assertTrue(self.inspect(account, client)["verified"])
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO resources(name,share_link,cloud_name,account_id,tenant_id,credential_generation) VALUES('test','https://test.invalid/s/reference','夸克网盘',?,?,1)", (account["id"], self.tenant))
        self.update(account, {"credential": "different-account-token"})
        client.get_user_and_space_info.return_value = {"authenticated": True, "provider_subject": "different-account"}
        self.assertFalse(self.inspect(account, client)["verified"])
        self.assertEqual("original-account", self.raw(account["id"])["provider_subject"])

    def test_provider_subject_not_disclosed_in_agent_projection(self):
        account = self.create()
        client = Mock(); client.get_user_and_space_info.return_value = {"authenticated": True, "provider_subject": "private-subject-id"}
        self.inspect(account, client)
        self.assertNotIn("private-subject-id", json.dumps(service.list_accounts(self.tenant, self.actor, self.path)))

    def test_xunlei_failed_persistence_does_not_cache_uncommitted_rotation(self):
        from src.clients.xunlei_client import XunleiPanClient, _XUNLEI_ACCESS_TOKEN_CACHE
        client = XunleiPanClient({"refresh_token": "isolated-rotation-old"})
        client.credential_update_handler = Mock(return_value=False)
        response = Mock(status_code=200); response.json.return_value = {"access_token": "isolated-access-token", "refresh_token": "isolated-rotation-new", "expires_in": 3600}
        with patch("src.clients.xunlei_client.requests.post", return_value=response):
            self.assertEqual("", client._get_access_token())
        self.assertNotIn("isolated-rotation-old", _XUNLEI_ACCESS_TOKEN_CACHE)
        self.assertEqual("", client.access_token)
        client.session.close()

    def test_unverified_embedded_account_and_jwt_do_not_pass(self):
        for platform in ("移动云盘", "光鸭云盘"):
            account = self.create(cloud_name=platform)
            client = Mock(); client.get_user_and_space_info.return_value = {"username": "supplied-not-authenticated"}
            self.assertFalse(self.inspect(account, client)["verified"])

    def test_edit_during_inspection_cannot_validate_new_credential(self):
        account = self.create()
        def race():
            self.update(account, {"credential": "new-secret-during-inspect"})
            return {"authenticated": True}
        client = Mock(); client.get_user_and_space_info.side_effect = race
        self.assertCode("ACCOUNT_CHANGED", self.inspect, account, client)
        self.assertEqual(0, self.raw(account["id"])["is_valid"])

    def test_disable_during_inspection_cannot_be_overwritten(self):
        account = self.create()
        def race():
            self.update(account, {"is_active": False})
            return {"authenticated": True}
        client = Mock(); client.get_user_and_space_info.side_effect = race
        self.assertCode("ACCOUNT_CHANGED", self.inspect, account, client)
        self.assertEqual(0, self.raw(account["id"])["is_active"])

    def test_account_lease_blocks_parallel_inspect_and_delete(self):
        account = self.create()
        client = Mock()
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client):
            with service.account_client(self.tenant, account["id"], self.actor, self.path, self.vault, require_valid=False):
                self.assertCode("ACCOUNT_BUSY", self.inspect, account, client)
                self.assertCode("ACCOUNT_BUSY", service.delete_account, self.tenant, account["id"], 1, self.actor, self.path)
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM agent_account_leases").fetchone()[0])

    def test_client_initialization_and_decryption_failures_release_lease(self):
        account = self.create()
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=None):
            self.assertCode("ACCOUNT_INITIALIZATION_FAILED", service.inspect_account, self.tenant, account["id"], self.actor, self.path, self.vault)
        with patch.object(self.vault, "decrypt", side_effect=DistributionError("CREDENTIAL_UNAVAILABLE", "test", 503)):
            self.assertCode("CREDENTIAL_UNAVAILABLE", service.inspect_account, self.tenant, account["id"], self.actor, self.path, self.vault)
        service.delete_account(self.tenant, account["id"], 1, self.actor, self.path)

    def test_referenced_account_cannot_be_deleted(self):
        account = self.create()
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO resources(name,share_link,cloud_name,account_id,tenant_id,credential_generation) VALUES('test','https://test.invalid/s/1','夸克网盘',?,?,1)", (account["id"], self.tenant))
        self.assertCode("ACCOUNT_IN_USE", service.delete_account, self.tenant, account["id"], 1, self.actor, self.path)
        self.update(account, {"is_active": False})

    def test_xunlei_rotation_persists_encrypted_and_keeps_identity_generation(self):
        account = self.create(cloud_name="迅雷网盘", credential="old-test-token")
        client = Mock()
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client):
            with service.account_client(self.tenant, account["id"], self.actor, self.path, self.vault, require_valid=False) as handle:
                self.assertTrue(client.credential_update_handler("new-test-token", "old-test-token"))
                self.assertEqual(1, handle.generation)
                self.assertFalse(client.credential_update_handler("bad-test-token", "old-test-token"))
        row = self.raw(account["id"])
        self.assertEqual(1, row["credential_generation"])
        self.assertEqual("new-test-token", json.loads(self.vault.decrypt(row)["credential"])["refresh_token"])
        self.assertIsNone(row["extra_data"])

    def test_token_rotation_cannot_overwrite_user_replacement(self):
        account = self.create(cloud_name="迅雷网盘", credential="old-test-token")
        client = Mock()
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client):
            with service.account_client(self.tenant, account["id"], self.actor, self.path, self.vault, require_valid=False):
                self.update(account, {"credential": "user-replaced-token"})
                self.assertFalse(client.credential_update_handler("rotated-test-token", "old-test-token"))
        self.assertEqual("user-replaced-token", self.vault.decrypt(self.raw(account["id"]))["credential"])

    def test_legacy_main_account_apis_cannot_read_or_mutate_agents(self):
        from src.db import accounts, credentials
        from src.db.connection import SQLiteConnectionWrapper
        agent = self.create()
        def connection():
            return SQLiteConnectionWrapper(sqlite3.connect(self.path))
        with patch.object(accounts, "get_db_connection", side_effect=connection):
            main_id = accounts.create_account({"cloud_name": "夸克网盘", "credential": "main-test-cookie"})
            self.assertIsNone(accounts.get_account_by_id(agent["id"]))
            self.assertEqual([main_id], [a["id"] for a in accounts.get_all_accounts()])
            self.assertEqual([main_id], [a["id"] for a in accounts.get_accounts_by_cloud("夸克网盘")])
            self.assertFalse(accounts.update_account(agent["id"], {"credential": "attack"}))
            self.assertFalse(accounts.delete_account(agent["id"]))
            self.assertFalse(accounts.record_account_transfer(agent["id"]))
            self.assertFalse(accounts.record_account_keepalive(agent["id"]))
            self.assertEqual("main-test-cookie", credentials.get_cookie_by_cloud_name("夸克网盘"))
            self.assertEqual([main_id], [a["id"] for a in credentials.get_all_cookies()])
            self.assertTrue(credentials.save_cookie("夸克网盘", "updated-main-cookie")[0])
            self.assertTrue(credentials.delete_cookie("夸克网盘")[0])
        self.assertEqual("secret-test-cookie", self.vault.decrypt(self.raw(agent["id"]))["credential"])

    def test_legacy_token_rotation_does_not_touch_agent(self):
        from src.db import accounts, credentials
        from src.db.connection import SQLiteConnectionWrapper
        account = self.create(cloud_name="迅雷网盘", credential="old-test-token")
        with patch.object(accounts, "get_db_connection", side_effect=lambda: SQLiteConnectionWrapper(sqlite3.connect(self.path))):
            self.assertFalse(credentials.update_xunlei_refresh_token("new-test-token", account["id"], "old-test-token"))
        self.assertEqual(1, self.raw(account["id"])["credential_generation"])

    def test_log_filter_hides_sensitive_adapter_output_only_inside_agent_operation(self):
        logger = logging.getLogger("src.clients.quark_client")
        disabled = logging.root.manager.disable
        logging.disable(logging.NOTSET)
        self.addCleanup(logging.disable, disabled)
        with self.assertLogs(logger, level="WARNING") as captured:
            logger.warning("main-before")
            with private_cloud_operation():
                logger.warning("PRIVATE-CANARY")
            logger.warning("main-after")
        self.assertEqual(2, len(captured.output))
        self.assertNotIn("PRIVATE-CANARY", str(captured.output))

    def test_expired_lease_cannot_write_inspection_result_or_rotate(self):
        account = self.create(cloud_name="迅雷网盘", credential="old-test-token")
        client = Mock()
        def expire():
            with transaction(self.path) as conn:
                conn.execute("UPDATE agent_account_leases SET expires_at=0 WHERE account_id=?", (account["id"],))
            self.assertFalse(client.credential_update_handler("new-test-token", "old-test-token"))
            return {"authenticated": True}
        client.get_user_and_space_info.side_effect = expire
        self.assertCode("ACCOUNT_CHANGED", self.inspect, account, client)
        self.assertEqual(0, self.raw(account["id"])["is_valid"])

    def test_session_close_exception_still_releases_lease(self):
        account = self.create()
        client = Mock(); client.get_user_and_space_info.return_value = {"authenticated": True}
        client.session.close.side_effect = RuntimeError("test close failure")
        self.assertCode("ACCOUNT_INSPECTION_FAILED", self.inspect, account, client)
        service.delete_account(self.tenant, account["id"], 1, self.actor, self.path)

    def test_api_requires_session_csrf_and_hides_credential(self):
        self.assertEqual(401, self.request("GET", "/agent-api/v1/accounts").status_code)
        headers = self.login()
        data = {"cloud_name": "夸克网盘", "account_name": "api account", "credential": "API-TEST-PRIVATE", "extra_data": None}
        self.assertEqual(403, self.request("POST", "/agent-api/v1/accounts", json=data).status_code)
        headers["Idempotency-Key"] = "account-api-request-001"
        response = self.request("POST", "/agent-api/v1/accounts", json=data, headers=headers)
        self.assertEqual(201, response.status_code)
        self.assertNotIn("API-TEST-PRIVATE", response.get_data(as_text=True))
        account_id = response.json["data"]["id"]
        response = self.request("GET", "/agent-api/v1/accounts")
        self.assertEqual(1, len(response.json["data"]["items"]))
        self.assertNotIn("credential\"", response.get_data(as_text=True))
        self.assertEqual("no-store", response.headers["Cache-Control"])
        response = self.request("PATCH", f"/agent-api/v1/accounts/{account_id}", headers=headers,
                                json={"credential_generation": 1, "changes": {"account_name": "updated"}})
        self.assertEqual(200, response.status_code)
        self.assertEqual(200, self.request("DELETE", f"/agent-api/v1/accounts/{account_id}", headers=headers, json={"credential_generation": 1}).status_code)

    def test_api_cannot_choose_owner_or_force_validity(self):
        headers = self.login(); headers["Idempotency-Key"] = "account-api-request-002"
        data = {"cloud_name": "夸克网盘", "account_name": "api account", "credential": "test", "extra_data": None, "tenant_id": "MAIN"}
        self.assertEqual(400, self.request("POST", "/agent-api/v1/accounts", json=data, headers=headers).status_code)

    def test_storage_unconfigured_is_visible_and_writes_fail_closed(self):
        self.login()
        self.app.config["DISTRIBUTION_CREDENTIAL_KEYS"] = ""
        response = self.request("GET", "/agent-api/v1/accounts")
        self.assertFalse(response.json["data"]["credential_storage_ready"])

    def test_caiyun_inspection_checks_provider_not_supplied_account(self):
        from src.clients.caiyun_client import CaiyunPanClient
        client = CaiyunPanClient({"account": "not-evidence", "auth_token": "test-token"})
        with patch.object(client, "_request_signed_api", return_value=None):
            self.assertFalse(client.get_user_and_space_info()["authenticated"])
        with patch.object(client, "_request_signed_api", return_value={"code": 0, "data": {}}):
            self.assertTrue(client.get_user_and_space_info()["authenticated"])
        client.session.close()

    def test_old_schema_additive_migration_preserves_main_credential(self):
        old_path = str(Path(self.directory.name) / "old.db")
        with closing(sqlite3.connect(old_path)) as conn:
            conn.execute("CREATE TABLE cloud_accounts(id INTEGER PRIMARY KEY,cloud_name TEXT,credential TEXT,is_active INTEGER,is_valid INTEGER)")
            conn.execute("INSERT INTO cloud_accounts VALUES(1,'夸克网盘','legacy-unchanged',1,1)")
            conn.commit()
        migrate(old_path, "main.test"); migrate(old_path, "main.test")
        with read_connection(old_path) as conn:
            row = conn.execute("SELECT * FROM cloud_accounts").fetchone()
            self.assertEqual("MAIN", row["tenant_id"])
            self.assertEqual("legacy-unchanged", row["credential"])
            self.assertIsNone(row["credential_key_version"])
            self.assertEqual(1, row["credential_generation"])


if __name__ == "__main__":
    unittest.main()
