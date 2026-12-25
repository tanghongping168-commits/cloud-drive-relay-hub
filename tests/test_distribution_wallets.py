from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import multiprocessing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from src.db.distribution import DistributionError, migrate, read_connection, transaction
from src.db.wallets import (credit_points, reserve_points, finalize_points, reverse_capture,
                            wallet_summary, ledger_entries, publish_pricing, reconcile_points, audit_wallets, _post)
from src.models.point_posting import MAX_POINTS, validate_posting
from src.services.tenant_service import register_agent


def _process_reserve(args):
    path, tenant_id, ref = args
    try:
        reserve_points(tenant_id, ref, "a" * 64, path=path)
        return "reserved", ref
    except DistributionError as exc:
        return exc.code, ref


class DistributionWalletTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="pan-wallet-")
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "ledger.db")
        sqlite3.connect(self.path).close()
        migrate(self.path, "main.test")
        with patch("src.services.tenant_service.generate_password_hash", side_effect=lambda p: generate_password_hash(p, method="pbkdf2:sha256:1000")):
            self.user = register_agent("wallet.agent", "test-password-2026", "registration-key-123456", "shops.test", "a" * 64, path=self.path)
            self.other = register_agent("wallet.other", "test-password-2026", "registration-key-654321", "shops.test", "a" * 64, path=self.path)
        self.tenant = self.user["tenant_id"]

    def credit(self, amount=10, ref="order-1", **kwargs):
        return credit_points(self.tenant, amount, ref, "test-provider", path=self.path, **kwargs)

    def reserve(self, ref="delivery-1", **kwargs):
        return reserve_points(self.tenant, ref, "a" * 64, path=self.path, **kwargs)

    def capture(self, ref="delivery-1", **kwargs):
        return finalize_points(self.tenant, ref, capture=True, beneficiary_tenant_id=self.tenant, path=self.path, **kwargs)

    def release(self, ref="delivery-1", **kwargs):
        return finalize_points(self.tenant, ref, capture=False, path=self.path, **kwargs)

    def summary(self, **kwargs):
        return wallet_summary(self.tenant, self.path, **kwargs)

    def assertCode(self, code, function, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            function(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    def assertBalances(self, available, reserved):
        state = self.summary()
        self.assertEqual((available, reserved), (state["available"], state["reserved"]))
        self.assertTrue(reconcile_points(self.path)["ok"])

    def test_initial_zero_wallet_and_no_hidden_credit(self):
        self.assertBalances(0, 0)
        self.assertIsNotNone(self.summary()["depleted_since"])
        self.assertEqual([], ledger_entries(self.tenant, path=self.path))

    def test_recharge_reserve_capture_and_reversal(self):
        self.credit(1000)
        self.assertBalances(1000, 0)
        self.reserve()
        self.assertBalances(999, 1)
        self.capture()
        self.assertBalances(999, 0)
        reverse_capture(self.tenant, "delivery-1", "test-admin", path=self.path)
        self.assertBalances(1000, 0)
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT balance_points FROM point_accounts WHERE id='MAIN:service'").fetchone()[0])

    def test_release_does_not_charge(self):
        self.credit(1)
        self.reserve()
        self.release()
        self.assertBalances(1, 0)
        self.assertEqual(["release", "reserve", "recharge"], [r["kind"] for r in ledger_entries(self.tenant, path=self.path)])

    def test_no_points_no_reservation_or_journal(self):
        self.assertCode("INSUFFICIENT_POINTS", self.reserve)
        self.assertBalances(0, 0)
        self.assertEqual([], ledger_entries(self.tenant, path=self.path))
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM point_reservations").fetchone()[0])

    def test_credit_idempotence_and_mismatched_amount(self):
        first = self.credit(10)
        self.assertEqual(first, self.credit(10))
        self.assertCode("IDEMPOTENCY_CONFLICT", self.credit, 20)
        self.assertBalances(10, 0)

    def test_concurrent_same_recharge_only_once(self):
        with ThreadPoolExecutor(max_workers=5) as executor:
            ids = list(executor.map(lambda _: self.credit(10), range(15)))
        self.assertEqual(1, len(set(ids)))
        self.assertBalances(10, 0)

    def test_reserve_and_capture_idempotent(self):
        self.credit(5)
        reservation = self.reserve()
        self.assertEqual(reservation, self.reserve())
        first = self.capture()
        self.assertEqual(first, self.capture())
        self.assertBalances(4, 0)
        self.assertCode("INVALID_TRANSITION", self.release)

    def test_different_deliveries_each_charge(self):
        self.credit(5)
        for ref in ("same-link-delivery-a", "same-link-delivery-b"):
            self.reserve(ref)
            self.capture(ref)
        self.assertBalances(3, 0)

    def test_released_reservation_cannot_be_captured(self):
        self.credit(1)
        self.reserve()
        self.release()
        self.assertCode("INVALID_TRANSITION", self.capture)
        self.assertEqual("released", self.reserve()["status"])
        self.assertBalances(1, 0)

    def test_changed_request_digest_conflicts(self):
        self.credit(1)
        self.reserve()
        self.assertCode("IDEMPOTENCY_CONFLICT", reserve_points, self.tenant, "delivery-1", "b" * 64, path=self.path)
        self.assertBalances(0, 1)

    def test_non_agent_beneficiary_cannot_capture(self):
        self.credit(1)
        self.reserve()
        self.assertCode("FORBIDDEN", finalize_points, self.tenant, "delivery-1", capture=True, beneficiary_tenant_id="MAIN", path=self.path)
        self.assertBalances(0, 1)
        self.release()
        self.assertBalances(1, 0)

    def test_cross_tenant_reservation_lookup_denied(self):
        self.credit(1)
        self.reserve()
        self.assertCode("NOT_FOUND", finalize_points, self.other["tenant_id"], "delivery-1", capture=False, path=self.path)
        self.assertBalances(0, 1)

    def test_real_multi_process_no_negative_balance(self):
        self.credit(1)
        context = multiprocessing.get_context("spawn")
        with context.Pool(4) as pool:
            results = pool.map(_process_reserve, [(self.path, self.tenant, "parallel-" + str(i)) for i in range(20)])
        successes = [ref for state, ref in results if state == "reserved"]
        self.assertEqual(1, len(successes), results)
        self.assertEqual(19, sum(state == "INSUFFICIENT_POINTS" for state, _ in results))
        self.capture(successes[0])
        self.assertBalances(0, 0)

    def test_invalid_points_rejected_before_quantization(self):
        for value in (True, False, 1.0, Decimal("1"), Decimal("0.5"), float("nan"), Decimal("Infinity"), 0, -1, MAX_POINTS + 1, "1"):
            with self.subTest(value=repr(value)):
                self.assertCode("INVALID_POINTS", self.credit, value)
        self.assertBalances(0, 0)

    def test_max_balance_overflow_rolls_back(self):
        self.credit(MAX_POINTS)
        self.assertCode("BALANCE_LIMIT", self.credit, 1, "order-2")
        self.assertBalances(MAX_POINTS, 0)
        self.assertEqual(1, len(ledger_entries(self.tenant, path=self.path)))

    def test_unbalanced_and_empty_postings_rejected(self):
        self.assertCode("UNBALANCED_POSTING", validate_posting, "journal", {}, 100)
        self.assertCode("UNBALANCED_POSTING", validate_posting, "journal", {"a": 1, "b": -2}, 100)
        self.assertCode("INVALID_POINTS", validate_posting, "journal", {"a": 0, "b": 0}, 100)

    def test_post_requires_transaction_and_checks_owner(self):
        with read_connection(self.path) as conn:
            with self.assertRaises(RuntimeError):
                _post(conn, self.tenant, "adjustment", "ref", {"MAIN:adjustment": -1, self.tenant + ":available": 1}, "admin", 100)
        with transaction(self.path) as conn:
            self.assertCode("FORBIDDEN", _post, conn, self.tenant, "adjustment", "ref", {"MAIN:adjustment": -1, self.other["tenant_id"] + ":available": 1}, "admin", 100)
        self.assertBalances(0, 0)

    def test_shared_connection_error_cannot_leave_orphan_freeze(self):
        self.credit(1)
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_reservation BEFORE INSERT ON point_reservations BEGIN SELECT RAISE(ABORT,'injected'); END")
        with transaction(self.path) as conn:
            try:
                reserve_points(self.tenant, "delivery-1", "a" * 64, conn=conn)
            except sqlite3.IntegrityError:
                pass
            conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES('test',?,'test.after_failure','test')", (self.tenant,))
        self.assertBalances(1, 0)
        self.assertEqual(1, len(ledger_entries(self.tenant, path=self.path)))

    def test_caller_transaction_rollback_reverts_everything(self):
        with self.assertRaises(RuntimeError), transaction(self.path) as conn:
            credit_points(self.tenant, 10, "order-1", "test", conn=conn)
            raise RuntimeError("simulated failure after credit")
        self.assertBalances(0, 0)
        self.assertEqual([], ledger_entries(self.tenant, path=self.path))

    def test_immutable_entries_and_prices(self):
        self.credit()
        for sql in ("UPDATE point_entries SET delta_points=1", "DELETE FROM point_entries", "DELETE FROM point_journals", "UPDATE point_journals SET actor='other'", "UPDATE pricing_rules SET delivery_cost_points=0", "DELETE FROM pricing_rules"):
            with self.subTest(sql=sql), self.assertRaises(sqlite3.IntegrityError), transaction(self.path) as conn:
                conn.execute(sql)
        self.assertBalances(10, 0)

    def test_price_changes_do_not_reprice_existing_reservation(self):
        self.credit(10)
        first = self.reserve()
        version = publish_pricing(200, 3, "admin", self.path, now=100)
        self.assertEqual(1, first["cost_points"])
        self.assertEqual(first, self.reserve())
        self.capture()
        second = self.reserve("delivery-2")
        self.assertEqual((3, version), (second["cost_points"], second["price_version"]))
        self.capture("delivery-2")
        self.assertBalances(6, 0)

    def test_held_points_do_not_start_depletion(self):
        self.credit(1)
        self.reserve(now=100)
        self.assertIsNone(self.summary(now=100 + 168 * 3600)["depleted_since"])
        self.assertFalse(self.summary(now=100 + 168 * 3600)["show_main_entry"])

    def test_depletion_exact_boundary_and_recharge_restore(self):
        self.credit(1)
        self.reserve(now=100)
        self.capture(now=101)
        self.assertEqual(101, self.summary()["depleted_since"])
        self.assertFalse(self.summary(now=101 + 168 * 3600 - 1)["show_main_entry"])
        self.assertTrue(self.summary(now=101 + 168 * 3600)["show_main_entry"])
        self.credit(1, "order-2", now=101 + 168 * 3600 + 1)
        self.assertIsNone(self.summary()["depleted_since"])
        self.assertFalse(self.summary()["show_main_entry"])

    def test_partial_recharge_does_not_reset_depletion(self):
        publish_pricing(100, 3, "admin", self.path, now=100)
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenants SET depleted_since=0 WHERE id=?", (self.tenant,))
        self.credit(1, now=100)
        self.assertEqual(0, self.summary()["depleted_since"])
        self.assertTrue(self.summary(now=168 * 3600)["show_main_entry"])
        self.credit(2, "order-2", now=168 * 3600 + 1)
        self.assertIsNone(self.summary()["depleted_since"])

    def test_suspended_shop_can_receive_credit_but_not_capture(self):
        self.credit(1)
        self.reserve()
        with transaction(self.path) as conn:
            conn.execute("UPDATE tenants SET status='suspended' WHERE id=?", (self.tenant,))
        self.assertCode("TENANT_SUSPENDED", self.capture)
        self.release()
        self.credit(1, "order-2")
        self.assertCode("TENANT_SUSPENDED", self.reserve, "delivery-2")
        self.assertBalances(2, 0)

    def test_reversal_is_idempotent(self):
        self.credit(1)
        self.reserve()
        self.capture()
        first = reverse_capture(self.tenant, "delivery-1", "admin", path=self.path)
        self.assertEqual(first, reverse_capture(self.tenant, "delivery-1", "admin", path=self.path))
        self.assertBalances(1, 0)

    def test_ledger_tenant_scope_and_pagination(self):
        self.credit(10)
        self.reserve()
        self.capture()
        first = ledger_entries(self.tenant, 2, path=self.path)
        second = ledger_entries(self.tenant, 2, before=first[-1]["sequence"], path=self.path)
        self.assertEqual(["capture", "reserve"], [r["kind"] for r in first])
        self.assertEqual(["recharge"], [r["kind"] for r in second])
        self.assertEqual([], ledger_entries(self.other["tenant_id"], path=self.path))
        self.assertCode("INVALID_ARGUMENT", ledger_entries, self.tenant, 1000, path=self.path)

    def test_reconciliation_detects_out_of_band_balance_tampering(self):
        self.credit(10)
        with transaction(self.path) as conn:
            conn.execute("UPDATE point_accounts SET balance_points=9 WHERE id=?", (self.tenant + ":available",))
        self.assertFalse(reconcile_points(self.path)["ok"])

    def test_review_audit_locks_tampered_wallet(self):
        self.credit(10)
        with transaction(self.path) as conn:
            conn.execute("UPDATE point_accounts SET balance_points=9 WHERE id=?", (self.tenant + ":available",))
        report = audit_wallets(self.path)
        self.assertEqual([self.tenant], report["affected_tenants"])
        self.assertTrue(self.summary()["locked"])
        self.assertCode("LEDGER_LOCKED", self.reserve)
        self.assertCode("LEDGER_LOCKED", self.credit, 1, "order-2")
        self.assertFalse(wallet_summary(self.other["tenant_id"], self.path)["locked"])

    def test_review_control_account_corruption_locks_all_wallets(self):
        self.credit(10)
        with transaction(self.path) as conn:
            conn.execute("UPDATE point_accounts SET balance_points=0 WHERE id='MAIN:issuance'")
        report = audit_wallets(self.path)
        self.assertEqual({self.tenant, self.other["tenant_id"]}, set(report["affected_tenants"]))

    def test_review_cross_tenant_delivery_id_collision_does_not_freeze(self):
        self.credit(1)
        self.reserve()
        credit_points(self.other["tenant_id"], 1, "order-2", "test", path=self.path)
        self.assertCode("NOT_FOUND", reserve_points, self.other["tenant_id"], "delivery-1", "a" * 64, path=self.path)
        self.assertEqual(1, wallet_summary(self.other["tenant_id"], self.path)["available"])
        self.assertTrue(reconcile_points(self.path)["ok"])

    def test_review_request_digest_type_and_capture_mode(self):
        self.credit(1)
        self.assertCode("INVALID_ARGUMENT", reserve_points, self.tenant, "delivery-1", "é" * 64, path=self.path)
        self.reserve()
        self.assertCode("INVALID_ARGUMENT", finalize_points, self.tenant, "delivery-1", capture="false", path=self.path)
        self.assertBalances(0, 1)

    def test_review_owned_connection_requires_real_transaction(self):
        with read_connection(self.path) as conn:
            with self.assertRaises(RuntimeError):
                credit_points(self.tenant, 1, "order", "test", conn=conn)


if __name__ == "__main__":
    unittest.main()
