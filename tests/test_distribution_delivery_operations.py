"""Queue limits and operational recovery use real temporary SQLite transactions."""
from concurrent.futures import ProcessPoolExecutor
from contextlib import redirect_stdout
import io
import json
import os
import unittest
from unittest.mock import patch

import test_distribution_deliveries as fixtures
from test_distribution_deliveries import SOURCE, CLOUD, MAIN_SHARE
from src.db.distribution import transaction
from src.db import transfer_jobs as jobs
from src.db.wallets import credit_points, reverse_capture
from src.services.delivery_audit_service import audit_deliveries
from src.services.distribution_limits_service import limit
from src.services.shop_ticket_service import issue_tickets
from scripts.distribution_delivery_ops import main as ops


def _claim_process(path):
    row = jobs.claim_job(path, now=1001)
    return row["id"] if row else None


class DistributionDeliveryOperationsTests(unittest.TestCase):
    setUp = fixtures.DistributionDeliveryTests.setUp
    ticket_for = fixtures.DistributionDeliveryTests.ticket_for
    receive = fixtures.DistributionDeliveryTests.receive
    row = fixtures.DistributionDeliveryTests.row
    count = fixtures.DistributionDeliveryTests.count
    balance = fixtures.DistributionDeliveryTests.balance
    result = fixtures.DistributionDeliveryTests.result
    finish = fixtures.DistributionDeliveryTests.finish
    assertCode = fixtures.DistributionDeliveryTests.assertCode

    def distinct(self, suffix, **kwargs):
        return self.ticket_for(source_url=SOURCE.replace("source001", "source" + suffix), **kwargs)

    def test_pending_limit_rolls_back_and_allows_idempotent_replay(self):
        with patch.dict(os.environ, DISTRIBUTION_PENDING_PER_SHOP="1"):
            first = self.receive("k" * 32)
            self.assertEqual(first, self.receive("k" * 32))
            self.assertCode("SHOP_BUSY", self.receive)
            self.assertEqual(1, self.count("deliveries"))
            self.assertEqual((9, 1), self.balance())
            self.finish()
            self.receive(now=1002)
            self.assertEqual((8, 0), self.balance())

    def test_global_queue_limit_refuses_new_job_without_freezing_points(self):
        with patch.dict(os.environ, DISTRIBUTION_QUEUED_GLOBAL="1"):
            self.receive()
            self.assertCode("QUEUE_FULL", self.receive, ticket=self.distinct("two"))
            self.assertEqual((9, 1), self.balance())
            self.assertEqual(1, self.count("deliveries"))
            self.assertEqual(1, self.count("transfer_jobs"))
            self.receive()  # Joining an existing job does not consume another queue slot.
            self.assertEqual((8, 2), self.balance())
            self.assertEqual(1, self.count("transfer_jobs"))

    def disable_agent_accounts(self):
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET is_valid=0 WHERE tenant_id<>'MAIN'")

    def test_main_daily_budget_applies_across_all_shops_and_keeps_cache_free(self):
        self.disable_agent_accounts()
        with patch.dict(os.environ, DISTRIBUTION_MAIN_JOBS_PER_UTC_DAY="1"):
            self.receive()
            self.finish(share=MAIN_SHARE)
            cached = self.receive(now=1002)
            self.assertEqual(MAIN_SHARE, cached["url"])
            ticket = self.distinct("second", owner=self.other, visitor=self.other_visitor)
            second = self.receive(owner=self.other, visitor=self.other_visitor, ticket=ticket)
            self.assertEqual("original", self.row("deliveries", second["delivery_id"])["mode"])
            self.assertEqual("PLATFORM_BUDGET_EXHAUSTED", self.row("deliveries", second["delivery_id"])["reason"])
            self.assertEqual(1, self.count("transfer_jobs"))
            self.assertEqual((10, 0), self.balance())
            # Budget resets at UTC midnight, not per process or per visitor.
            ticket = issue_tickets(self.owner, self.visitor, [{"source_url": SOURCE.replace("source001", "newday"),
                                   "title": "new day", "cloud_name": CLOUD}], self.path, now=86400)[0]["result_id"]
            self.assertEqual("pending", self.receive(ticket=ticket, now=86400)["status"])
            self.assertEqual(2, self.count("transfer_jobs"))

    def test_main_queue_saturation_returns_original_without_charge(self):
        self.disable_agent_accounts()
        with patch.dict(os.environ, DISTRIBUTION_QUEUED_GLOBAL="1"):
            self.receive()
            second = self.receive(ticket=self.distinct("second"))
            self.assertEqual("original", self.row("deliveries", second["delivery_id"])["mode"])
            self.assertEqual((10, 0), self.balance())

    def test_owner_cloud_limit_serializes_different_sources(self):
        self.receive()
        self.receive(ticket=self.distinct("second"))
        first = jobs.claim_job(self.path, now=1000)
        self.assertIsNone(jobs.claim_job(self.path, now=1001))
        jobs.fail_before_remote(first["id"], first["lease_token"], source_bad=True, path=self.path, now=1001)
        self.assertIsNotNone(jobs.claim_job(self.path, now=1001))

    def test_global_running_limit_is_enforced_across_processes(self):
        credit_points(self.other, 5, "other-setup", "test", path=self.path, now=1000)
        self.receive()
        ticket = self.distinct("other", owner=self.other, visitor=self.other_visitor)
        self.receive(owner=self.other, visitor=self.other_visitor, ticket=ticket)
        with patch.dict(os.environ, DISTRIBUTION_RUNNING_GLOBAL="1"):
            with ProcessPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(_claim_process, [self.path] * 12))
        self.assertEqual(1, len([r for r in results if r]))

    def test_per_cloud_limit_across_owners(self):
        credit_points(self.other, 5, "other-setup", "test", path=self.path, now=1000)
        self.receive()
        ticket = self.distinct("other", owner=self.other, visitor=self.other_visitor)
        self.receive(owner=self.other, visitor=self.other_visitor, ticket=ticket)
        with patch.dict(os.environ, DISTRIBUTION_RUNNING_PER_CLOUD="1"):
            self.assertIsNotNone(jobs.claim_job(self.path, now=1000))
            self.assertIsNone(jobs.claim_job(self.path, now=1001))

    def test_capacity_configuration_is_fail_closed(self):
        for value in ("0", "-1", "100001", "true", "1.5", "", "１"):
            with self.subTest(value=value), patch.dict(os.environ, DISTRIBUTION_RUNNING_GLOBAL=value):
                self.assertCode("INSECURE_CONFIGURATION", limit, "RUNNING_GLOBAL")

    def test_audit_accepts_all_normal_receipt_states_and_reversal(self):
        receipt = self.receive()
        self.assertTrue(audit_deliveries(self.path)["ok"])
        self.finish()
        self.assertTrue(audit_deliveries(self.path)["ok"])
        reverse_capture(self.owner, receipt["delivery_id"], "ops:test", path=self.path, now=1002)
        self.assertTrue(audit_deliveries(self.path)["ok"])
        self.disable_agent_accounts()
        self.receive(ticket=self.distinct("fallback"))
        self.assertTrue(audit_deliveries(self.path)["ok"])

    def test_audit_detects_receipt_tampering_even_with_balanced_ledger(self):
        receipt = self.receive()
        self.finish()
        with transaction(self.path) as conn:
            conn.execute("UPDATE deliveries SET cost_points=cost_points+1 WHERE id=?", (receipt["delivery_id"],))
            conn.execute("DELETE FROM distribution_outbox WHERE aggregate_id=?", (receipt["delivery_id"],))
        report = audit_deliveries(self.path)
        self.assertFalse(report["ok"])
        self.assertTrue(report["ledger"]["ok"])
        self.assertEqual({"AGENT_CAPTURE_MISMATCH", "MISSING_OUTBOX"}, set(report["delivery_issues"][0]["codes"]))
        self.assertEqual((9, 0), self.balance())  # Audit never repairs or rewrites money.

    def test_ops_list_redacts_urls_and_explicit_recovery_releases_timeout(self):
        receipt = self.receive()
        job = jobs.claim_job(self.path, now=1000)
        jobs.mark_remote_started(job["id"], job["lease_token"], self.path, now=1000)
        jobs.mark_uncertain(job["id"], job["lease_token"], self.path, now=1001)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(0, ops(["--database", self.path, "list"]))
        self.assertNotIn("quark.cn", output.getvalue())
        self.assertNotIn("isolated", output.getvalue())
        self.assertEqual(job["id"], json.loads(output.getvalue())["items"][0]["id"])
        with redirect_stdout(io.StringIO()), patch("src.db.transfer_jobs.time.time", return_value=1900):
            self.assertEqual(0, ops(["--database", self.path, "recover", "--apply"]))
        self.assertEqual("failed", self.row("deliveries", receipt["delivery_id"])["status"])
        self.assertEqual((10, 0), self.balance())
        self.assertTrue(audit_deliveries(self.path)["ok"])

    def test_ops_mutation_requires_explicit_apply(self):
        with redirect_stdout(io.StringIO()), patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(SystemExit):
                ops(["--database", self.path, "recover"])


if __name__ == "__main__":
    unittest.main()
