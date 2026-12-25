"""Runtime MAIN policy boundaries, CAS, atomicity and cross-consumer behavior."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask

from src.db.distribution import DistributionError, read_connection, transaction
from src.db.wallets import credit_points, finalize_points, reserve_points, wallet_summary
from src.routes.agent_routes import init_distribution
from src.routes.distribution_admin_routes import admin_csrf
from src.services import distribution_policy_service as policy
from src.services.distribution_admin_service import adjust_points
from src.services.notification_service import sweep_alerts
import test_distribution_deliveries as fixtures


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DistributionDeliveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path, self.owner = self.fixture.path, self.fixture.owner

    def publish(self, hours=24, expected=1, key=None, **kwargs):
        return policy.publish_policy(expected, hours, "isolated policy review", "admin:test", key or secrets.token_hex(16), self.path, now=1000, **kwargs)

    def assert_code(self, code, fn, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    def deplete(self):
        adjust_points(self.owner, -10, "isolated drain", "admin:test", secrets.token_hex(16), self.path, 1000)

    def summary(self, now):
        return wallet_summary(self.owner, self.path, now=now)

    def test_missing_policy_default_is_read_only_and_legacy_boundary_unchanged(self):
        self.deplete()
        self.assertEqual({"version":1,"depleted_notice_hours":168}, policy.current_policy(self.path))
        self.assertFalse(self.summary(1000 + 168*3600 - 1)["show_main_entry"])
        self.assertTrue(self.summary(1000 + 168*3600)["show_main_entry"])
        with read_connection(self.path) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM system_config WHERE config_key=?", (policy.CONFIG_KEY,)).fetchone())

    def test_minimal_distribution_db_reads_default_without_creating_global_table(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder)/"minimal.db")
            sqlite3.connect(path).close()
            self.assertEqual(168, policy.current_policy(path)["depleted_notice_hours"])
            with read_connection(path) as conn:
                self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='system_config'").fetchone())

    def test_policy_changes_recompute_notice_but_never_reset_depletion(self):
        self.deplete()
        self.publish(1)
        self.assertFalse(self.summary(4599)["show_main_entry"])
        self.assertTrue(self.summary(4600)["show_main_entry"])
        self.publish(2, expected=2)
        self.assertFalse(self.summary(4600)["show_main_entry"])
        self.assertTrue(self.summary(8200)["show_main_entry"])
        self.assertEqual(1000, self.summary(8200)["depleted_since"])

    def test_policy_and_sweep_consume_same_threshold_and_episode_dedupe(self):
        self.deplete()
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenants SET depleted_since=100000 WHERE id<>? AND kind='agent'", (self.owner,))
        self.publish(1)
        self.assertEqual(0, sweep_alerts(self.path, now=4599)["depleted"])
        self.assertEqual(1, sweep_alerts(self.path, now=4600)["depleted"])
        self.assertEqual(0, sweep_alerts(self.path, now=4601)["depleted"])
        self.publish(2, expected=2)
        self.assertEqual(0, sweep_alerts(self.path, now=8200)["depleted"])
        credit_points(self.owner, 1, "restore", "test", path=self.path, now=9000)
        adjust_points(self.owner, -1, "isolated drain", "admin:test", secrets.token_hex(16), self.path, 9100)
        self.assertEqual(1, sweep_alerts(self.path, now=16300)["depleted"])

    def test_sufficient_credit_and_frozen_funds_keep_recovery_semantics(self):
        self.deplete()
        self.publish(1)
        self.assertTrue(self.summary(4600)["show_main_entry"])
        credit_points(self.owner, 1, "restore", "test", path=self.path, now=4601)
        reserve_points(self.owner, "policy-hold", "a"*64, path=self.path, now=4602)
        state = self.summary(100000)
        self.assertFalse(state["show_main_entry"])
        self.assertIsNone(state["depleted_since"])
        self.assertEqual((0,1), (state["available"], state["reserved"]))
        finalize_points(self.owner, "policy-hold", capture=True, beneficiary_tenant_id=self.owner, path=self.path, now=100001)
        self.assertEqual(100001, self.summary(100002)["depleted_since"])

    def test_policy_does_not_change_fallback_points_or_cleanup_retention(self):
        self.deplete()
        self.publish(1)
        self.fixture.register(owner="MAIN", share=fixtures.MAIN_SHARE)
        response = self.fixture.receive()
        self.assertEqual("platform", self.fixture.row("deliveries", response["delivery_id"])["mode"])
        self.assertEqual(fixtures.MAIN_SHARE, response["url"])
        self.assertEqual((0,0), self.fixture.balance())
        from src.services.agent_cleanup_service import RETENTION_SECONDS
        self.assertEqual(7*86400, RETENTION_SECONDS)

    def test_invalid_numbers_and_versions_do_not_write(self):
        for value in (0, -1, True, 1.5, "24", 8761, [], None):
            self.assert_code("INVALID_ARGUMENT", self.publish, value)
        for expected in (0, True, "1", 2**53):
            self.assert_code("INVALID_ARGUMENT", self.publish, expected=expected)
        self.assertEqual(1, policy.current_policy(self.path)["version"])

    def test_idempotency_conflict_and_no_duplicate_versions(self):
        key = secrets.token_hex(16)
        first = self.publish(key=key)
        self.assertEqual(first, self.publish(key=key))
        self.assert_code("IDEMPOTENCY_CONFLICT", self.publish, 48, key=key)
        self.assert_code("VERSION_CONFLICT", self.publish, 48)
        self.assertEqual(2, policy.current_policy(self.path)["version"])

    def test_concurrent_publish_cas_accepts_one(self):
        def work(hours):
            try:
                return self.publish(hours)["version"]
            except DistributionError as exc:
                return exc.code
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(work, (24,48)))
        self.assertCountEqual([2, "VERSION_CONFLICT"], results)

    def test_admin_receipt_failure_rolls_back_policy_and_audit(self):
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_policy BEFORE INSERT ON distribution_admin_actions BEGIN SELECT RAISE(ABORT,'injected'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.publish()
        self.assertEqual(1, policy.current_policy(self.path)["version"])
        with read_connection(self.path) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM distribution_audit WHERE action='policy.published'").fetchone())

    def test_corrupt_policy_fails_closed_without_exposing_content(self):
        for value in ("private-DO-NOT-PRINT", "[]", '{"version":1,"depleted_notice_hours":true}',
                      '{"version":1,"depleted_notice_hours":0}', '{"version":1,"depleted_notice_hours":24,"unexpected":1}'):
            with transaction(self.path) as conn:
                conn.execute("INSERT OR REPLACE INTO system_config(config_key,config_value) VALUES(?,?)", (policy.CONFIG_KEY,value))
            for fn in (lambda:policy.current_policy(self.path), lambda:self.summary(1000), lambda:sweep_alerts(self.path,1000)):
                self.assert_code("POLICY_INVALID", fn)
            with self.assertRaises(DistributionError) as caught:
                policy.current_policy(self.path)
            self.assertNotIn("DO-NOT-PRINT", str(caught.exception))

    def test_existing_main_auth_csrf_whitelist_and_agent_denial(self):
        app = Flask(__name__)
        app.config.update(TESTING=True,DISTRIBUTION_ENABLED=True,DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET="s"*50,DISTRIBUTION_COOKIE_SECURE=False,DISTRIBUTION_MANAGED_DOMAIN="shops.test")
        init_distribution(app)
        client = app.test_client()
        url = "/admin/api/distribution/policy"
        self.assertEqual(401, client.get(url,base_url="http://main.test").status_code)
        client.set_cookie("token","isolated-admin",domain="main.test")
        data = {"expected":1,"depleted_notice_hours":24,"reason":"isolated review"}
        with app.app_context(), patch("src.utils.auth_utils.validate_jwt_token",return_value={"sub":"admin"}):
            self.assertEqual(200,client.get(url,base_url="http://main.test").status_code)
            self.assertEqual(403,client.post(url,json=data,base_url="http://main.test").status_code)
            headers={"X-Distribution-Admin-CSRF":admin_csrf("isolated-admin"),"Idempotency-Key":secrets.token_hex(16)}
            self.assertEqual(400,client.post(url,json={**data,"tenant_id":self.owner},headers=headers,base_url="http://main.test").status_code)
            self.assertEqual(403,client.post(url,json=data,headers={**headers,"Origin":"https://other.test"},base_url="http://main.test").status_code)
            response=client.post(url,json=data,headers=headers,base_url="http://main.test")
            self.assertEqual(200,response.status_code,response.data)
            self.assertEqual(2,response.json["data"]["version"])
            self.assertEqual(404,client.get("/agent-api/v1/policy",base_url="http://main.test").status_code)


if __name__ == "__main__":
    unittest.main()
