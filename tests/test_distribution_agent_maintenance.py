"""Periodic checks are isolated, bounded, persistent and fenced after crashes."""
from concurrent.futures import ProcessPoolExecutor
import json
import os
import unittest
from unittest.mock import Mock, patch

import test_distribution_accounts as fixtures
from src.db.distribution import DistributionError, migrate, read_connection, require_initialized, transaction
from src.services.agent_maintenance_service import _claim, run_one
from src.services.agent_account_service import delete_account


def _process_claim(path):
    return _claim(path, 1000)


class DistributionAgentMaintenanceTests(unittest.TestCase):
    setUp = fixtures.DistributionAccountTests.setUp
    create = fixtures.DistributionAccountTests.create
    raw = fixtures.DistributionAccountTests.raw
    assertCode = fixtures.DistributionAccountTests.assertCode

    def metadata(self, account):
        with read_connection(self.path) as conn:
            return dict(conn.execute("SELECT * FROM agent_account_maintenance WHERE account_id=?", (account["id"],)).fetchone())

    def work(self, now=1000, inspector=None):
        return run_one(self.path, clock=lambda: now, inspector=inspector or Mock(return_value={"verified": True}))

    def test_check_uses_owner_and_account_not_credentials_and_persists_interval(self):
        account = self.create()
        inspector = Mock(return_value={"verified": True})
        result = self.work(inspector=inspector)
        inspector.assert_called_once_with(self.tenant, account["id"], None, path=self.path)
        self.assertEqual("verified", result["result"])
        self.assertEqual(22600, result["next_check_at"])
        self.assertEqual(0, self.metadata(account)["failures"])
        self.assertIsNone(self.work(now=22599, inspector=inspector))
        self.assertEqual("verified", self.work(now=22600)["result"])
        self.assertNotIn("secret-test-cookie", json.dumps(result))

    def test_inspection_runs_without_database_writer_lock(self):
        account = self.create()
        def inspect(*args, **kwargs):
            with transaction(self.path) as conn:
                conn.execute("UPDATE cloud_accounts SET account_name='concurrent business write' WHERE id=?", (account["id"],))
            return {"verified": True}
        self.assertEqual("verified", self.work(inspector=inspect)["result"])
        self.assertEqual("concurrent business write", self.raw(account["id"])["account_name"])

    def test_main_disabled_and_suspended_accounts_are_not_checked(self):
        account = self.create()
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET is_active=0 WHERE id=?", (account["id"],))
            conn.execute("INSERT INTO cloud_accounts(tenant_id,cloud_name,account_name,credential) VALUES('MAIN','夸克网盘','main','private')")
        self.assertIsNone(self.work())
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET is_active=1 WHERE id=?", (account["id"],))
            conn.execute("UPDATE tenants SET status='suspended' WHERE id=?", (self.tenant,))
        self.assertIsNone(self.work())

    def test_in_use_account_is_not_claimed(self):
        account = self.create()
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)", (account["id"], self.tenant, "active-token", 1300))
        self.assertIsNone(self.work())
        self.assertEqual("verified", self.work(now=1300)["result"])

    def test_pending_and_uncertain_transfers_take_priority(self):
        account = self.create()
        with transaction(self.path) as conn:
            conn.execute("""INSERT INTO transfer_jobs(id,owner_tenant_id,source_key,source_url,cloud_name,title,
                account_id,credential_generation,status,deadline,created_at,updated_at)
                VALUES('job',?,'key','https://pan.quark.cn/s/source','夸克网盘','test',?,1,'queued',2000,1000,1000)""",
                (self.tenant, account["id"]))
        self.assertIsNone(self.work())
        with transaction(self.path) as conn:
            conn.execute("UPDATE transfer_jobs SET status='reconciliation'")
        self.assertIsNone(self.work())
        with transaction(self.path) as conn:
            conn.execute("UPDATE transfer_jobs SET status='failed'")
        self.assertEqual("verified", self.work()["result"])

    def test_invalid_backoff_survives_restarts_and_has_upper_bound(self):
        account = self.create()
        now = 1000
        for delay in (300, 600, 1200, 2400, 3600, 3600):
            result = self.work(now=now, inspector=Mock(return_value={"verified": False}))
            self.assertEqual(now + delay, result["next_check_at"])
            self.assertIsNone(self.work(now=now + delay - 1))
            now += delay
        self.assertEqual(6, self.metadata(account)["failures"])
        self.work(now=now)
        self.assertEqual(0, self.metadata(account)["failures"])

    def test_account_race_defers_without_counting_authentication_failure(self):
        account = self.create()
        inspector = Mock(side_effect=DistributionError("ACCOUNT_BUSY", "private ignored", 409))
        result = self.work(inspector=inspector)
        self.assertEqual({"account_id": account["id"], "result": "deferred", "next_check_at": 1060}, result)
        self.assertEqual(0, self.metadata(account)["failures"])

    def test_provider_exception_is_never_reflected_or_persisted(self):
        account = self.create()
        result = self.work(inspector=Mock(side_effect=RuntimeError("Cookie=secret-refresh-token")))
        self.assertEqual("error", result["result"])
        self.assertNotIn("secret-refresh-token", json.dumps([result, self.metadata(account)]))

    def test_crashed_claim_can_be_reclaimed_with_new_fence(self):
        account = self.create()
        first = _claim(self.path, 1000)
        self.assertIsNone(_claim(self.path, 1299))
        second = _claim(self.path, 1300)
        self.assertNotEqual(first["token"], second["token"])
        self.assertEqual(2, self.metadata(account)["attempts"])

    def test_late_result_does_not_overwrite_new_claim(self):
        account = self.create()
        def inspector(*args, **kwargs):
            self.assertIsNotNone(_claim(self.path, 1300))
            return {"verified": True}
        clock = iter([1000, 1301])
        result = run_one(self.path, clock=lambda: next(clock), inspector=inspector)
        self.assertEqual("lease_lost", result["result"])
        self.assertIsNone(self.metadata(account)["last_result"])

    def test_maintenance_concurrency_cap_is_cross_process(self):
        for _ in range(4):
            self.create()
        with patch.dict(os.environ, DISTRIBUTION_MAINTENANCE_RUNNING="1"):
            with ProcessPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(_process_claim, [self.path] * 12))
        self.assertEqual(1, len([r for r in results if r]))

    def test_existing_authenticated_inspector_is_reused_and_updates_real_health(self):
        account = self.create()
        client = Mock()
        client.get_user_and_space_info.return_value = {"username": "verified", "total_space_bytes": 100, "used_space_bytes": 10}
        with self.app.app_context(), patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client):
            result = run_one(self.path)
        self.assertEqual("verified", result["result"])
        self.assertEqual(1, self.raw(account["id"])["is_valid"])
        self.assertEqual(90, self.raw(account["id"])["left_space_bytes"])
        client.session.close.assert_called_once()

    def test_interval_configuration_is_validated_before_claim(self):
        self.create()
        with patch.dict(os.environ, DISTRIBUTION_ACCOUNT_CHECK_SECONDS="1"):
            self.assertCode("INSECURE_CONFIGURATION", self.work)
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM agent_account_maintenance").fetchone()[0])

    def test_deleting_unused_account_cleans_only_its_maintenance_metadata(self):
        account = self.create()
        self.work()
        delete_account(self.tenant, account["id"], 1, self.actor, self.path)
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM agent_account_maintenance").fetchone()[0])

    def test_explicit_v4_migration_preserves_accounts_and_is_required(self):
        account = self.create()
        before = self.raw(account["id"])
        with transaction(self.path) as conn:
            conn.execute("DELETE FROM distribution_migrations WHERE version=4")
        self.assertCode("DISTRIBUTION_NOT_INITIALIZED", require_initialized, self.path)
        migrate(self.path, "main.test")
        require_initialized(self.path)
        self.assertEqual(before, self.raw(account["id"]))


if __name__ == "__main__":
    unittest.main()
