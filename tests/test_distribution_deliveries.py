"""Delivery accounting and recovery, using isolated SQLite and no cloud I/O."""
from contextlib import closing
from concurrent.futures import ProcessPoolExecutor
import json
from pathlib import Path
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from src.db.distribution import DistributionError, migrate, read_connection, transaction
from src.db import tenant_resources as registry, transfer_jobs as jobs
from src.db.wallets import credit_points, wallet_summary, reconcile_points, publish_pricing
from src.services import delivery_service as service
from src.services.shop_ticket_service import create_visitor, issue_tickets
from src.services.tenant_service import register_agent

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "https://pan.quark.cn/s/source001?pwd=abcd"
SHARE = "https://pan.quark.cn/s/owned001"
MAIN_SHARE = "https://pan.quark.cn/s/main001"
CLOUD = "夸克网盘"


def _process_receive(args):
    path, owner, visitor, ticket, key = args
    return service.request_delivery(owner, visitor, ticket, key, path, now=1000)


class DistributionDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pan-delivery-")
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "test.db")
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript((ROOT / "schema_sqlite.sql").read_text(encoding="utf-8"))
        migrate(self.path, "main.test")
        with patch("src.services.tenant_service.generate_password_hash", return_value="unused"):
            self.users = [register_agent(f"delivery.{i}", "isolated-password-2026", secrets.token_hex(16),
                                        "shops.test", "secret-" + "s" * 40, path=self.path) for i in range(2)]
        self.owner, self.other = [u["tenant_id"] for u in self.users]
        self.visitor = create_visitor(self.owner, self.path, now=1000)
        self.other_visitor = create_visitor(self.other, self.path, now=1000)
        self.ticket = self.ticket_for()
        with transaction(self.path) as conn:
            self.accounts = {owner: conn.execute("INSERT INTO cloud_accounts(tenant_id,cloud_name,account_name,credential) VALUES(?,?,'test','isolated')",
                                                 (owner, CLOUD)).lastrowid for owner in ("MAIN", self.owner, self.other)}
        credit_points(self.owner, 10, "setup", "test", path=self.path, now=1000)

    def ticket_for(self, owner=None, visitor=None, **changes):
        data = {"source_url": SOURCE, "title": "test", "cloud_name": CLOUD, **changes}
        return issue_tickets(owner or self.owner, visitor or self.visitor, [data], self.path, now=1000)[0]["result_id"]

    def receive(self, key=None, *, owner=None, visitor=None, ticket=None, now=1000):
        return service.request_delivery(owner or self.owner, visitor or self.visitor, ticket or self.ticket,
                                        key or secrets.token_hex(16), self.path, now=now)

    def assertCode(self, code, function, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            function(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    def register(self, owner=None, share=SHARE):
        owner = owner or self.owner
        with transaction(self.path) as conn:
            return registry.register_resource(conn, owner, self.accounts[owner], 1, SOURCE, CLOUD, "file", share, "test", now=1000)

    def balance(self):
        result = wallet_summary(self.owner, self.path, now=1000)
        return result["available"], result["reserved"]

    def row(self, table, identity):
        with read_connection(self.path) as conn:
            return dict(conn.execute(f"SELECT * FROM {table} WHERE id=?", (identity,)).fetchone())

    def count(self, table):
        with read_connection(self.path) as conn:
            return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def result(self, share=SHARE, generation=1):
        return {"file_id": "file", "share_link": share, "name": "test", "credential_generation": generation}

    def finish(self, *, share=SHARE, now=1001):
        job = jobs.claim_job(self.path, now=now)
        jobs.mark_remote_started(job["id"], job["lease_token"], self.path, now=now)
        jobs.record_remote_result(job["id"], job["lease_token"], self.result(share), self.path, now=now)
        resource_id = jobs.complete_job(job["id"], job["lease_token"], self.path, now=now)
        return job, resource_id

    def test_tokens_are_random_opaque_and_scoped(self):
        public = issue_tickets(self.owner, self.visitor, [{"source_url": SOURCE, "title": "test"}], self.path, now=1000)[0]
        self.assertEqual({"result_id", "title", "cloud_name", "expires_at"}, set(public))
        self.assertNotIn("pan.quark", json.dumps(public))
        self.assertEqual(64, len(public["result_id"]))
        self.assertCode("RESULT_NOT_FOUND", self.receive, owner=self.other, visitor=self.other_visitor)
        stranger = create_visitor(self.owner, self.path, now=1000)
        self.assertCode("RESULT_NOT_FOUND", self.receive, visitor=stranger)
        self.assertEqual(0, self.count("deliveries"))

    def test_expired_ticket_cannot_create_or_charge(self):
        self.assertCode("RESULT_EXPIRED", self.receive, now=1900)
        self.assertEqual((10, 0), self.balance())
        self.assertEqual(0, self.count("transfer_jobs"))

    def test_expired_or_cross_shop_visitor_rejected(self):
        self.assertCode("VISITOR_EXPIRED", self.receive, visitor=self.other_visitor)
        self.assertCode("VISITOR_EXPIRED", self.receive, now=87400)
        self.assertCode("INVALID_TOKEN", self.receive, visitor="x" * 64)

    def test_cached_new_delivery_always_charged_but_same_key_replays(self):
        self.register()
        key = secrets.token_hex(16)
        first = self.receive(key)
        self.assertEqual("succeeded", first["status"])
        self.assertEqual(first, self.receive(key, now=1001))
        second = self.receive()
        self.assertNotEqual(first["delivery_id"], second["delivery_id"])
        self.assertEqual((8, 0), self.balance())
        self.assertEqual(0, self.count("transfer_jobs"))
        self.assertEqual(2, self.count("distribution_outbox WHERE event_type LIKE 'delivery.%'"))
        self.assertTrue(reconcile_points(self.path)["ok"])

    def test_replay_conflict_and_expiry_never_create_new_charge(self):
        self.register()
        key = secrets.token_hex(16)
        first = self.receive(key)
        another = self.ticket_for()
        self.assertCode("IDEMPOTENCY_CONFLICT", self.receive, key, ticket=another)
        self.assertCode("DELIVERY_EXPIRED", self.receive, key, now=1300)
        self.assertCode("DELIVERY_EXPIRED", service.get_delivery, self.owner, self.visitor, first["delivery_id"], self.path, now=1300)
        self.assertEqual((9, 0), self.balance())

    def test_cache_settlement_and_outbox_fail_atomically(self):
        self.register()
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_outbox BEFORE INSERT ON distribution_outbox BEGIN SELECT RAISE(ABORT,'injected'); END")
        self.assertRaises(sqlite3.IntegrityError, self.receive)
        self.assertEqual((10, 0), self.balance())
        self.assertEqual(0, self.count("deliveries"))
        self.assertEqual(0, self.count("point_reservations"))

    def test_pending_requests_share_job_not_bill(self):
        first = self.receive()
        second = self.receive()
        self.assertEqual("pending", first["status"])
        self.assertNotIn("url", first)
        self.assertEqual(1, self.count("transfer_jobs"))
        self.assertEqual((8, 2), self.balance())
        self.finish()
        self.assertEqual((8, 0), self.balance())
        for delivery in (first, second):
            self.assertEqual(SHARE, service.get_delivery(self.owner, self.visitor, delivery["delivery_id"], self.path, now=1002)["url"])
        self.assertTrue(reconcile_points(self.path)["ok"])

    def test_pending_same_key_is_stable(self):
        key = secrets.token_hex(16)
        first = self.receive(key)
        self.assertEqual(first, self.receive(key))
        self.assertEqual((9, 1), self.balance())
        self.assertEqual(1, self.count("deliveries"))

    def test_zero_balance_does_not_return_old_agent_cache(self):
        self.register()
        self.register("MAIN", MAIN_SHARE)
        publish_pricing(100, 11, "test", path=self.path, now=1000)
        result = self.receive()
        self.assertEqual(MAIN_SHARE, result["url"])
        row = self.row("deliveries", result["delivery_id"])
        self.assertEqual(("platform", None, 0), (row["mode"], row["payer_tenant_id"], row["cost_points"]))
        self.assertEqual((10, 0), self.balance())

    def test_missing_disabled_invalid_full_agent_uses_main_no_fee(self):
        self.register("MAIN", MAIN_SHARE)
        for field in ("is_active=0", "is_valid=0", "total_space_bytes=10,left_space_bytes=0"):
            with self.subTest(field=field):
                with transaction(self.path) as conn:
                    conn.execute(f"UPDATE cloud_accounts SET is_active=1,is_valid=1,total_space_bytes=0,left_space_bytes=0,{field} WHERE id=?", (self.accounts[self.owner],))
                result = self.receive()
                self.assertEqual(MAIN_SHARE, result["url"])
                self.assertEqual((10, 0), self.balance())

    def test_main_without_account_returns_original_without_origin_label(self):
        with transaction(self.path) as conn:
            conn.execute("DELETE FROM cloud_accounts")
        result = self.receive()
        self.assertEqual(SOURCE, result["url"])
        self.assertNotIn("mode", result)
        self.assertNotIn("reason", result)
        self.assertEqual("original", self.row("deliveries", result["delivery_id"])["mode"])
        self.assertEqual((10, 0), self.balance())

    def test_known_bad_or_locked_source_never_delivered(self):
        for state in ("bad", "locked"):
            result = self.receive(ticket=self.ticket_for(source_state=state))
            self.assertEqual("failed", result["status"])
            self.assertNotIn("url", result)
        self.assertEqual((10, 0), self.balance())
        self.assertEqual(0, self.count("transfer_jobs"))

    def test_poll_cannot_read_other_shop_or_visitor(self):
        first = self.receive()
        self.assertCode("NOT_FOUND", service.get_delivery, self.other, self.other_visitor, first["delivery_id"], self.path, now=1000)
        stranger = create_visitor(self.owner, self.path, now=1000)
        self.assertCode("NOT_FOUND", service.get_delivery, self.owner, stranger, first["delivery_id"], self.path, now=1000)

    def test_price_snapshot_survives_change_while_pending(self):
        first = self.receive()
        publish_pricing(100, 3, "test", path=self.path, now=1000)
        self.finish()
        row = self.row("deliveries", first["delivery_id"])
        self.assertEqual((1, 1), (row["cost_points"], row["price_version"]))
        self.receive(now=1002)
        self.assertEqual((6, 0), self.balance())

    def test_insufficient_frozen_balance_is_not_negative_or_depleted(self):
        publish_pricing(100, 10, "test", path=self.path, now=1000)
        first = self.receive()
        second = self.receive()
        self.assertEqual((0, 10), self.balance())
        self.assertEqual(2, self.count("transfer_jobs"))
        self.assertEqual("pending", second["status"])
        self.assertIsNone(wallet_summary(self.owner, self.path, now=1001)["depleted_since"])
        self.assertNotEqual(self.row("deliveries", first["delivery_id"])["transfer_job_id"], self.row("deliveries", second["delivery_id"])["transfer_job_id"])

    def test_claim_is_fenced_and_before_remote_can_retry_after_crash(self):
        self.receive()
        first = jobs.claim_job(self.path, now=1000, lease_seconds=15)
        self.assertIsNone(jobs.claim_job(self.path, now=1001))
        second = jobs.claim_job(self.path, now=1015)
        self.assertEqual(first["id"], second["id"])
        self.assertNotEqual(first["lease_token"], second["lease_token"])
        self.assertCode("JOB_LEASE_LOST", jobs.mark_remote_started, first["id"], first["lease_token"], self.path, now=1016)

    def test_remote_started_expired_lease_never_repeats_side_effect(self):
        first = self.receive()
        job = jobs.claim_job(self.path, now=1000, lease_seconds=15)
        jobs.mark_remote_started(job["id"], job["lease_token"], self.path, now=1000)
        self.assertIsNone(jobs.claim_job(self.path, now=1015))
        self.assertEqual("reconciliation", self.row("transfer_jobs", job["id"])["status"])
        self.assertEqual("reconciliation", self.row("deliveries", first["delivery_id"])["status"])
        self.assertEqual((9, 1), self.balance())
        self.assertCode("JOB_LEASE_LOST", jobs.record_remote_result, job["id"], job["lease_token"], self.result(), self.path, now=1015)

    def test_deadline_releases_unknown_hold_and_late_result_cannot_charge(self):
        first = self.receive()
        job = jobs.claim_job(self.path, now=1000)
        jobs.mark_remote_started(job["id"], job["lease_token"], self.path, now=1000)
        jobs.mark_uncertain(job["id"], job["lease_token"], self.path, now=1001)
        jobs.recover_jobs(self.path, now=1900)
        self.assertEqual((10, 0), self.balance())
        self.assertEqual("failed", self.row("deliveries", first["delivery_id"])["status"])
        jobs.resolve_uncertain(job["id"], "ops:test", result=self.result(), path=self.path, now=1901)
        self.assertEqual((10, 0), self.balance())
        self.assertEqual("failed", self.row("deliveries", first["delivery_id"])["status"])
        self.assertEqual(1, self.count("resources"))

    def test_confirmed_failure_releases_and_switches_to_main(self):
        first = self.receive()
        job = jobs.claim_job(self.path, now=1000)
        jobs.fail_before_remote(job["id"], job["lease_token"], path=self.path, now=1001)
        self.assertEqual((10, 0), self.balance())
        self.assertNotEqual(job["id"], self.row("deliveries", first["delivery_id"])["transfer_job_id"])
        self.finish(share=MAIN_SHARE)
        row = self.row("deliveries", first["delivery_id"])
        self.assertEqual(("platform", 0, MAIN_SHARE), (row["mode"], row["cost_points"], row["result_url"]))

    def test_failure_after_side_effect_requires_reconciliation(self):
        self.receive()
        job = jobs.claim_job(self.path, now=1000)
        jobs.mark_remote_started(job["id"], job["lease_token"], self.path, now=1000)
        self.assertCode("INVALID_TRANSITION", jobs.fail_before_remote, job["id"], job["lease_token"], path=self.path, now=1001)
        jobs.mark_uncertain(job["id"], job["lease_token"], self.path, now=1001)
        jobs.resolve_uncertain(job["id"], "ops:test", confirmed_failure=True, path=self.path, now=1002)
        self.assertEqual((10, 0), self.balance())

    def test_remote_evidence_survives_settlement_rollback_and_is_recovered_without_transfer(self):
        first = self.receive()
        job = jobs.claim_job(self.path, now=1000, lease_seconds=15)
        jobs.mark_remote_started(job["id"], job["lease_token"], self.path, now=1000)
        jobs.record_remote_result(job["id"], job["lease_token"], self.result(), self.path, now=1001)
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_outbox BEFORE INSERT ON distribution_outbox BEGIN SELECT RAISE(ABORT,'injected'); END")
        self.assertRaises(sqlite3.IntegrityError, jobs.complete_job, job["id"], job["lease_token"], self.path, now=1002)
        self.assertEqual("remote_done", self.row("transfer_jobs", job["id"])["status"])
        self.assertEqual(0, self.count("resources"))
        self.assertEqual((9, 1), self.balance())
        with transaction(self.path) as conn:
            conn.execute("DROP TRIGGER fail_outbox")
        recovered = jobs.claim_job(self.path, now=1015)
        self.assertEqual("remote_done", recovered["status"])
        jobs.complete_job(recovered["id"], recovered["lease_token"], self.path, now=1016)
        self.assertEqual("succeeded", self.row("deliveries", first["delivery_id"])["status"])
        self.assertEqual((9, 0), self.balance())

    def test_source_bad_during_worker_releases_not_fallback(self):
        first = self.receive()
        job = jobs.claim_job(self.path, now=1000)
        jobs.fail_before_remote(job["id"], job["lease_token"], source_bad=True, path=self.path, now=1001)
        self.assertEqual((10, 0), self.balance())
        self.assertEqual("failed", self.row("deliveries", first["delivery_id"])["status"])
        self.assertEqual(1, self.count("transfer_jobs"))

    def test_account_change_fences_old_job_and_new_requests_do_not_duplicate_unknown(self):
        self.receive()
        job = jobs.claim_job(self.path, now=1000)
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET credential_generation=2 WHERE id=?", (self.accounts[self.owner],))
        self.assertCode("RESOURCE_OWNER_CHANGED", jobs.mark_remote_started, job["id"], job["lease_token"], self.path, now=1001)
        second = self.receive()
        self.assertNotEqual(job["id"], self.row("deliveries", second["delivery_id"])["transfer_job_id"])
        self.assertEqual((9, 1), self.balance())

    def test_returning_source_url_is_not_paid_agent_success(self):
        self.receive()
        job = jobs.claim_job(self.path, now=1000)
        jobs.mark_remote_started(job["id"], job["lease_token"], self.path, now=1000)
        self.assertCode("INVALID_REMOTE_RESULT", jobs.record_remote_result, job["id"], job["lease_token"], self.result(SOURCE), self.path, now=1001)
        self.assertEqual((9, 1), self.balance())

    def test_suspended_shop_cannot_create_or_receive_paid_result(self):
        first = self.receive()
        job = jobs.claim_job(self.path, now=1000)
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenants SET status='suspended' WHERE id=?", (self.owner,))
        self.assertCode("SHOP_UNAVAILABLE", self.receive)
        # The owner check prevents writing a seemingly valid new owned resource.
        self.assertIsNone(jobs.claim_job(self.path, now=1000))
        self.assertCode("RESOURCE_OWNER_CHANGED", jobs.mark_remote_started, job["id"], job["lease_token"], self.path, now=1000)
        jobs.fail_before_remote(job["id"], job["lease_token"], path=self.path, now=1001)
        self.assertEqual("failed", self.row("deliveries", first["delivery_id"])["status"])
        self.assertEqual((10, 0), self.balance())

    def test_locked_wallet_does_not_silently_issue_free_agent_link(self):
        self.register()
        with transaction(self.path) as conn:
            conn.execute("UPDATE wallets SET locked_reason='test' WHERE tenant_id=?", (self.owner,))
        self.assertCode("LEDGER_LOCKED", self.receive)
        self.assertEqual(0, self.count("deliveries"))

    def test_one_locked_wallet_waiter_not_half_settled(self):
        first = self.receive()
        with transaction(self.path) as conn:
            conn.execute("UPDATE wallets SET locked_reason='test' WHERE tenant_id=?", (self.owner,))
        job, _ = self.finish()
        self.assertEqual("reconciliation", self.row("deliveries", first["delivery_id"])["status"])
        self.assertEqual("succeeded", self.row("transfer_jobs", job["id"])["status"])
        self.assertEqual((9, 1), self.balance())
        self.assertEqual(0, self.row("deliveries", first["delivery_id"])["cost_points"])

    def test_invalid_arguments_and_empty_result_no_persistent_state(self):
        for key in (None, "", "x", "a b" * 10, "中" * 16):
            self.assertCode("INVALID_ARGUMENT", service.request_delivery, self.owner, self.visitor, self.ticket, key, self.path, now=1000)
        self.assertCode("INVALID_ARGUMENT", issue_tickets, self.owner, self.visitor, [{"source_url": SOURCE, "credential": "secret"}], self.path, now=1000)
        self.assertEqual(0, self.count("deliveries"))

    def test_late_failure_confirmation_does_not_restart_expired_delivery(self):
        receipt = self.receive()
        job = jobs.claim_job(self.path, now=1000)
        jobs.mark_remote_started(job["id"], job["lease_token"], self.path, now=1000)
        jobs.mark_uncertain(job["id"], job["lease_token"], self.path, now=1001)
        jobs.resolve_uncertain(job["id"], "ops:test", confirmed_failure=True, path=self.path, now=1901)
        self.assertEqual(1, self.count("transfer_jobs"))
        self.assertEqual("failed", self.row("deliveries", receipt["delivery_id"])["status"])
        self.assertEqual((10, 0), self.balance())

    def test_main_legacy_edit_invalidates_distribution_generation(self):
        from src.db.connection import SQLiteConnectionWrapper
        from src.db import accounts, credentials
        factory = lambda: SQLiteConnectionWrapper(sqlite3.connect(self.path))
        account = self.accounts["MAIN"]
        with patch("src.db.accounts.get_db_connection", side_effect=factory):
            self.assertTrue(accounts.update_account(account, {"credential": "new-value"}))
            self.assertEqual(2, self.row("cloud_accounts", account)["credential_generation"])
            self.assertTrue(accounts.update_account(account, {"credential": "new-value", "extra_data": None}))
            self.assertEqual(2, self.row("cloud_accounts", account)["credential_generation"])
            self.assertTrue(credentials.save_cookie(CLOUD, "another-value")[0])
            self.assertEqual(3, self.row("cloud_accounts", account)["credential_generation"])

    def test_real_process_duplicate_requests_charge_once(self):
        self.register()
        key = secrets.token_hex(16)
        args = (self.path, self.owner, self.visitor, self.ticket, key)
        with ProcessPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_process_receive, [args] * 50))
        self.assertEqual(1, len({r["delivery_id"] for r in results}))
        self.assertEqual((9, 0), self.balance())
        self.assertEqual(1, self.count("distribution_outbox WHERE event_type LIKE 'delivery.%'"))
        self.assertTrue(reconcile_points(self.path)["ok"])

    def test_real_process_distinct_receipts_cannot_overdraw(self):
        self.register()
        self.register("MAIN", MAIN_SHARE)
        publish_pricing(100, 10, "test", path=self.path, now=1000)
        args = [(self.path, self.owner, self.visitor, self.ticket, secrets.token_hex(16)) for _ in range(16)]
        with ProcessPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_process_receive, args))
        self.assertEqual(1, sum(r["url"] == SHARE for r in results))
        self.assertEqual(15, sum(r["url"] == MAIN_SHARE for r in results))
        self.assertEqual((0, 0), self.balance())
        self.assertTrue(reconcile_points(self.path)["ok"])

    def test_fifty_receipts_compete_for_last_single_point(self):
        self.register()
        self.register("MAIN", MAIN_SHARE)
        for _ in range(9):
            self.receive()
        self.assertEqual((1, 0), self.balance())
        self.assertEqual(9, self.count("point_journals WHERE kind='capture'"))
        args = [(self.path, self.owner, self.visitor, self.ticket, secrets.token_hex(16)) for _ in range(50)]
        with ProcessPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_process_receive, args))
        self.assertEqual(50, len({r["delivery_id"] for r in results}))
        self.assertEqual(1, sum(r["url"] == SHARE for r in results))
        self.assertEqual(49, sum(r["url"] == MAIN_SHARE for r in results))
        self.assertEqual((0, 0), self.balance())
        self.assertEqual(10, self.count("point_journals WHERE kind='capture'"))
        self.assertTrue(reconcile_points(self.path)["ok"])


if __name__ == "__main__":
    unittest.main()
