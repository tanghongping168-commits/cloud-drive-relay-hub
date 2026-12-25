"""Retention, bounded progress and worker integration on disposable databases."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import secrets
import sqlite3
import threading
import unittest
from unittest.mock import patch

import test_distribution_deliveries as fixtures
from src.db.distribution import DistributionError, SCHEMA_VERSION, migrate, rate_limit, rate_limit_many, read_connection, transaction
from src.db.wallets import reconcile_points
from src.services import shop_metadata_service as service
from src.services.shop_ticket_service import token_hash, renew_visitor

NOW = 200000
CUTOFF = NOW - service.GRACE_SECONDS


class ShopMetadataTests(unittest.TestCase):
    def setUp(self):
        fixtures.DistributionDeliveryTests.setUp(self)
        with transaction(self.path) as conn:
            conn.execute("UPDATE shop_visitors SET expires_at=?", (NOW + 86400,))
            conn.execute("UPDATE search_tickets SET expires_at=?", (NOW + 900,))

    ticket_for = fixtures.DistributionDeliveryTests.ticket_for
    receive = fixtures.DistributionDeliveryTests.receive
    register = fixtures.DistributionDeliveryTests.register
    balance = fixtures.DistributionDeliveryTests.balance

    def visitor_row(self, expiry=CUTOFF, owner=None):
        token = secrets.token_hex(32)
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO shop_visitors VALUES(?,?,?,?)",
                         (token_hash(token), owner or self.owner, expiry, 1000))
        return token

    def ticket_row(self, visitor=None, expiry=CUTOFF, owner=None):
        token = secrets.token_hex(32)
        with transaction(self.path) as conn:
            conn.execute("""INSERT INTO search_tickets SELECT ?,?,?,source_url,source_key,
                cloud_name,title,source_state,?,created_at FROM search_tickets
                WHERE token_hash=?""", (token_hash(token), owner or self.owner,
                    token_hash(visitor or self.visitor), expiry, token_hash(self.ticket)))
        return token

    def present(self, table, token):
        with read_connection(self.path) as conn:
            return bool(conn.execute(f"SELECT 1 FROM {table} WHERE token_hash=?",
                                     (token_hash(token),)).fetchone())

    @staticmethod
    def table_rows(conn, name):
        # Compound-key tables have no rowid. Their first two fields give a
        # stable ordering, including the unique recovery-code owner field.
        order = "1,2" if name in {"shop_visitor_days", "agent_password_recovery"} else "rowid"
        return [tuple(row) for row in conn.execute(f'SELECT * FROM "{name}" ORDER BY {order}')]

    def snapshot(self):
        with read_connection(self.path) as conn:
            return {name: self.table_rows(conn, name)
                    for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                    if name not in {"shop_visitors", "search_tickets", "shop_metadata_scan"}}

    def assert_consistent(self):
        with read_connection(self.path) as conn:
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())
        self.assertTrue(reconcile_points(self.path)["ok"])

    def test_ticket_exact_grace_boundary_and_live_rows(self):
        tokens = [self.ticket_row(expiry=expiry) for expiry in (CUTOFF-1, CUTOFF, CUTOFF+1, NOW+1)]
        before = self.snapshot()
        result = service.prune_expired(self.path, now=NOW)
        self.assertEqual(2, result["tickets_deleted"])
        self.assertEqual([False, False, True, True], [self.present("search_tickets", t) for t in tokens])
        self.assertEqual(before, self.snapshot())
        self.assert_consistent()

    def test_visitor_exact_grace_boundary_and_live_rows(self):
        tokens = [self.visitor_row(expiry=expiry) for expiry in (CUTOFF-1, CUTOFF, CUTOFF+1, NOW+1)]
        result = service.prune_expired(self.path, now=NOW)
        self.assertEqual(2, result["visitors_deleted"])
        self.assertEqual([False, False, True, True], [self.present("shop_visitors", t) for t in tokens])
        self.assert_consistent()

    def test_rejected_request_spends_no_other_budget_and_sweep_is_bounded(self):
        rate_limit("ip", "fixture-ip", 1, 60, NOW, self.path)
        with self.assertRaises(DistributionError) as limited:
            rate_limit_many((("tenant", self.owner, 6), ("ip", "fixture-ip", 1)), 60, NOW, self.path)
        self.assertEqual("RATE_LIMITED", limited.exception.code)
        for number in range(2):
            rate_limit("ip", str(number), 1, 60, NOW - 120, self.path)
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM distribution_limits WHERE scope='tenant'").fetchone()[0])
        service.prune_expired(self.path, now=NOW, batch_size=1)
        with read_connection(self.path) as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM distribution_limits WHERE expires_at<?", (NOW,)).fetchone()[0])
            self.assertEqual(1, conn.execute("SELECT hits FROM distribution_limits WHERE identity='fixture-ip'").fetchone()[0])

    def test_ticket_and_visitor_can_be_reclaimed_in_same_transaction(self):
        visitor = self.visitor_row()
        ticket = self.ticket_row(visitor)
        result = service.prune_expired(self.path, now=NOW)
        self.assertEqual((1, 1), (result["tickets_deleted"], result["visitors_deleted"]))
        self.assertFalse(self.present("search_tickets", ticket))
        self.assertFalse(self.present("shop_visitors", visitor))
        self.assert_consistent()

    def test_any_remaining_ticket_protects_expired_visitor(self):
        for expiry in (CUTOFF+1, NOW+1):
            visitor = self.visitor_row()
            ticket = self.ticket_row(visitor, expiry)
            service.prune_expired(self.path, now=NOW)
            self.assertTrue(self.present("shop_visitors", visitor))
            self.assertTrue(self.present("search_tickets", ticket))

    def test_all_historical_delivery_statuses_protect_both_references(self):
        self.register()
        receipt = self.receive()
        with transaction(self.path) as conn:
            conn.execute("UPDATE search_tickets SET expires_at=?", (CUTOFF,))
            conn.execute("UPDATE shop_visitors SET expires_at=? WHERE token_hash=?",
                         (CUTOFF, token_hash(self.visitor)))
        for status in ("succeeded", "pending", "failed", "reconciliation"):
            with transaction(self.path) as conn:
                conn.execute("UPDATE deliveries SET status=?,replay_until=0 WHERE id=?",
                             (status, receipt["delivery_id"]))
            before = self.snapshot()
            service.prune_expired(self.path, now=NOW)
            self.assertTrue(self.present("search_tickets", self.ticket))
            self.assertTrue(self.present("shop_visitors", self.visitor))
            self.assertEqual(before, self.snapshot())
        # Restore the valid business status before the accounting audit.
        with transaction(self.path) as conn:
            conn.execute("UPDATE deliveries SET status='succeeded' WHERE id=?", (receipt["delivery_id"],))
        self.assert_consistent()

    def test_reference_protection_does_not_infer_ticket_owner(self):
        receipt = self.receive()
        visitor = self.visitor_row(owner=self.other)
        ticket = self.ticket_row(visitor, owner=self.other)
        with transaction(self.path) as conn:
            # FK-legal but not generated by the application: still never delete it.
            conn.execute("UPDATE deliveries SET result_ref=? WHERE id=?",
                         (token_hash(ticket), receipt["delivery_id"]))
        service.prune_expired(self.path, now=NOW)
        self.assertTrue(self.present("search_tickets", ticket))
        self.assertTrue(self.present("shop_visitors", visitor))

    def test_bounded_cursor_progresses_past_protected_prefix_and_survives_migration(self):
        self.receive()
        with transaction(self.path) as conn:
            conn.execute("UPDATE search_tickets SET expires_at=?", (CUTOFF,))
        later = [self.ticket_row() for _ in range(5)]
        for _ in range(7):
            result = service.prune_expired(self.path, now=NOW, batch_size=1)
            self.assertLessEqual(result["tickets_scanned"], 1)
            self.assertLessEqual(result["visitors_scanned"], 1)
            with read_connection(self.path) as conn:
                before = tuple(conn.execute("SELECT * FROM shop_metadata_scan").fetchone())
            migrate(self.path, "main.test")
            with read_connection(self.path) as conn:
                self.assertEqual(before, tuple(conn.execute("SELECT * FROM shop_metadata_scan").fetchone()))
        self.assertTrue(self.present("search_tickets", self.ticket))
        self.assertFalse(any(self.present("search_tickets", token) for token in later))
        self.assert_consistent()

    def test_newly_expired_or_inserted_lower_rowid_is_seen_on_next_sweep(self):
        service.prune_expired(self.path, now=NOW, batch_size=1)
        with transaction(self.path) as conn:
            conn.execute("UPDATE search_tickets SET expires_at=?", (CUTOFF,))
        for _ in range(3):
            service.prune_expired(self.path, now=NOW, batch_size=1)
        self.assertFalse(self.present("search_tickets", self.ticket))

    def test_batch_failure_rolls_back_deletions_and_cursor(self):
        visitor = self.visitor_row()
        ticket = self.ticket_row(visitor)
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER fail_metadata BEFORE DELETE ON shop_visitors BEGIN SELECT RAISE(ABORT,'injected'); END")
        with read_connection(self.path) as conn:
            before = list(conn.iterdump())
        with self.assertRaises(sqlite3.IntegrityError):
            service.prune_expired(self.path, now=NOW)
        with read_connection(self.path) as conn:
            self.assertEqual(before, list(conn.iterdump()))
        self.assertTrue(self.present("search_tickets", ticket))
        self.assertTrue(self.present("shop_visitors", visitor))

    def test_concurrent_batches_share_atomic_persisted_cursor(self):
        for _ in range(50):
            self.ticket_row()
        before = self.snapshot()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: service.prune_expired(self.path, now=NOW, batch_size=10), range(8)))
        self.assertEqual(50, sum(r["tickets_deleted"] for r in results))
        self.assertTrue(all(r["tickets_scanned"] <= 10 for r in results))
        self.assertEqual(before, self.snapshot())
        self.assert_consistent()

    def test_live_receive_and_metadata_sweeps_do_not_lose_references_or_double_bill(self):
        with transaction(self.path) as conn:
            fixtures.registry.register_resource(conn, self.owner, self.accounts[self.owner], 1,
                fixtures.SOURCE, fixtures.CLOUD, "file", fixtures.SHARE, "test", now=NOW)
        for _ in range(20):
            self.ticket_row()
        key = secrets.token_hex(16)

        def operation(index):
            if index % 2:
                return self.receive(key, now=NOW)
            return service.prune_expired(self.path, now=NOW, batch_size=5)

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(operation, range(16)))
        receipts = results[1::2]
        self.assertTrue(all(r == receipts[0] for r in receipts))
        self.assertEqual((9, 0), self.balance())
        self.assertTrue(self.present("search_tickets", self.ticket))
        self.assertTrue(self.present("shop_visitors", self.visitor))
        self.assert_consistent()

    def test_v9_to_current_is_additive_explicit_and_idempotent(self):
        self.receive()
        with transaction(self.path) as conn:
            conn.execute("DROP TABLE shop_metadata_scan")
            conn.execute("DROP INDEX idx_metadata_delivery_result")
            conn.execute("DROP INDEX idx_metadata_ticket_visitor")
            conn.execute("DELETE FROM distribution_migrations WHERE version>=10")
            before = {name: self.table_rows(conn, name)
                      for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                      if name != "distribution_migrations"}
        with self.assertRaises(sqlite3.OperationalError):
            service.prune_expired(self.path, now=NOW)
        for _ in range(2):
            migrate(self.path, "main.test")
            with read_connection(self.path) as conn:
                for name, rows in before.items():
                    self.assertEqual(rows, self.table_rows(conn, name))
                self.assertEqual((1, 0, 0), tuple(conn.execute("SELECT * FROM shop_metadata_scan").fetchone()))
                self.assertEqual(SCHEMA_VERSION, conn.execute("SELECT MAX(version) FROM distribution_migrations").fetchone()[0])
        self.assert_consistent()

    def test_renewal_committed_before_prune_is_retained(self):
        renew_visitor(self.owner, self.visitor, self.path, now=NOW)
        service.prune_expired(self.path, now=NOW+86400)
        self.assertTrue(self.present("shop_visitors", self.visitor))

    def test_pruned_ticket_is_not_found_and_cannot_charge_or_create_job(self):
        with transaction(self.path) as conn:
            conn.execute("UPDATE search_tickets SET expires_at=?", (CUTOFF,))
        before = self.snapshot()
        service.prune_expired(self.path, now=NOW)
        with self.assertRaises(DistributionError) as caught:
            self.receive(now=NOW)
        self.assertEqual(("RESULT_NOT_FOUND", 404), (caught.exception.code, caught.exception.status))
        self.assertEqual(before, self.snapshot())
        self.assertEqual((10, 0), self.balance())

    def test_missing_scan_state_does_not_initialize_or_change_business_data(self):
        with transaction(self.path) as conn:
            conn.execute("DELETE FROM shop_metadata_scan")
        before = self.snapshot()
        with self.assertRaises(RuntimeError):
            service.prune_expired(self.path, now=NOW)
        self.assertEqual(before, self.snapshot())
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM shop_metadata_scan").fetchone()[0])

    def test_batch_limits_reject_coercions_and_oversize_before_opening_database(self):
        with patch.object(service, "transaction", side_effect=AssertionError("must not open")):
            for size in (True, False, 0, -1, 201, 1.5, "10", None):
                with self.subTest(size=size), self.assertRaises(ValueError):
                    service.prune_expired(self.path, now=NOW, batch_size=size)

    def test_reference_checks_use_indexes_not_full_history_scans(self):
        with read_connection(self.path) as conn:
            queries = (("SELECT 1 FROM deliveries WHERE result_ref=?", ("hash",), "idx_metadata_delivery_result"),
                       ("SELECT 1 FROM search_tickets WHERE tenant_id=? AND visitor_ref=?", (self.owner, "hash"), "idx_metadata_ticket_visitor"),
                       ("SELECT 1 FROM deliveries WHERE request_tenant_id=? AND visitor_ref=?", (self.owner, "hash"), "sqlite_autoindex_deliveries"),
                       ("SELECT rowid FROM search_tickets WHERE rowid>? ORDER BY rowid LIMIT ?", (20, 10), "INTEGER PRIMARY KEY"))
            for sql, values, index in queries:
                plan = " ".join(row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, values))
                self.assertIn(index, plan)
                self.assertNotIn("SCAN deliveries", plan)
                self.assertNotIn("SCAN search_tickets", plan)


class MetadataWorkerTests(unittest.TestCase):
    def run_worker(self, *, metadata_failure=False, stop_during_job=False):
        import run_delivery_worker as worker
        event = threading.Event()
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                event.set()

        def run_one():
            if stop_during_job:
                event.set()
            return False

        event.wait = wait
        with ExitStack() as stack:
            stack.enter_context(patch.dict("os.environ", {"DISTRIBUTION_ENABLED": "true"}))
            stack.enter_context(patch("dotenv.load_dotenv"))
            stack.enter_context(patch("src.db.distribution.require_initialized"))
            job = stack.enter_context(patch("src.services.transfer_worker_service.run_one", side_effect=run_one))
            prune = stack.enter_context(patch.object(service, "prune_expired",
                side_effect=sqlite3.OperationalError("private-db-detail") if metadata_failure else None,
                return_value={"tickets_deleted": 1, "visitors_deleted": 1}))
            stack.enter_context(patch.object(worker.threading, "Event", return_value=event))
            stack.enter_context(patch.object(worker.signal, "signal"))
            stack.enter_context(patch.object(worker.time, "monotonic", side_effect=[0, 61, 61, 62]))
            worker.main()
        return job, prune, waits

    def test_worker_uses_existing_loop_once_per_interval_not_every_job(self):
        job, prune, waits = self.run_worker()
        self.assertEqual(2, job.call_count)
        self.assertEqual(1, prune.call_count)
        self.assertEqual([3, 3], waits)

    def test_metadata_failure_does_not_stop_delivery_processing(self):
        job, prune, _ = self.run_worker(metadata_failure=True)
        self.assertEqual(2, job.call_count)
        self.assertEqual(1, prune.call_count)

    def test_shutdown_does_not_start_metadata_batch_after_current_job(self):
        job, prune, _ = self.run_worker(stop_during_job=True)
        self.assertEqual(1, job.call_count)
        prune.assert_not_called()
