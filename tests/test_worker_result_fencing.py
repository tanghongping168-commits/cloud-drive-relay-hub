"""Real worker/ledger tests for the account lease at result publication.

Only cloud transport is synthetic. A successful return is not authority to
publish a result after the exclusive account lease has expired or changed.
"""
from contextlib import contextmanager
import multiprocessing
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import test_distribution_deliveries as fixtures
from src.db.distribution import read_connection, transaction
from src.db import transfer_jobs as jobs
from src.services.transfer_worker_service import run_one


def _paused_return_worker(path, pipe, resume):
    """Pause a real spawned worker after its one synthetic cloud mutation."""
    client = SimpleNamespace(distribution_transfer_trace_version=1)
    client.begin_transfer_trace = lambda: setattr(client, "distribution_mutation_started", False)

    def store(*args):
        client.distribution_mutation_started = True
        pipe.send("cloud-result-received")
        if not resume.wait(25):
            raise RuntimeError("Isolated test worker was not resumed")
        return "owned-file", "resource", fixtures.SHARE

    client.store = Mock(side_effect=store)

    @contextmanager
    def context(owner, account, *, path):
        with transaction(path) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",
                         (account, owner, "original-lease", 2000))
        try:
            yield SimpleNamespace(tenant_id=owner, account_id=account, generation=1,
                                  lease="original-lease", client=client)
        finally:
            with transaction(path) as conn:
                conn.execute("DELETE FROM agent_account_leases WHERE account_id=? AND token=?",
                             (account, "original-lease"))

    try:
        worked = run_one(path, clock=lambda: 1001, checker=lambda _: {"state": "ok"}, client_context=context)
        pipe.send({"worked": worked, "cloud_calls": client.store.call_count})
    finally:
        pipe.close()


class WorkerResultFencingTests(unittest.TestCase):
    def scenario(self, change=None):
        fixture = fixtures.DistributionDeliveryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        receipt = fixture.receive()
        client = SimpleNamespace(distribution_transfer_trace_version=1)
        client.begin_transfer_trace = lambda: setattr(client, "distribution_mutation_started", False)

        def store(*args):
            client.distribution_mutation_started = True
            if change:
                with transaction(fixture.path) as conn:
                    change(conn, fixture.accounts[fixture.owner])
            return "owned-file", "resource", fixtures.SHARE

        client.store = Mock(side_effect=store)

        @contextmanager
        def context(owner, account, *, path):
            with transaction(path) as conn:
                conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)",
                             (account, owner, "original-lease", 2000))
            try:
                yield SimpleNamespace(tenant_id=owner, account_id=account, generation=1,
                                      lease="original-lease", client=client)
            finally:
                with transaction(path) as conn:
                    conn.execute("DELETE FROM agent_account_leases WHERE account_id=? AND token=?",
                                 (account, "original-lease"))

        run_one(fixture.path, clock=lambda: 1001, checker=lambda _: {"state": "ok"},
                client_context=context)
        delivery = fixture.row("deliveries", receipt["delivery_id"])
        job = fixture.row("transfer_jobs", delivery["transfer_job_id"])
        return fixture, client, delivery, job

    def test_current_account_lease_allows_the_original_successful_delivery(self):
        fixture, client, delivery, job = self.scenario()
        self.assertEqual(("succeeded", "succeeded"), (delivery["status"], job["status"]))
        self.assertEqual((9, 0), fixture.balance())
        self.assertEqual(1, fixture.count("point_journals WHERE kind='capture'"))
        self.assertEqual(1, fixture.count("resources WHERE tenant_id<>'MAIN'"))
        client.store.assert_called_once()

    def test_expired_replaced_or_missing_account_lease_cannot_publish_or_capture(self):
        changes = {
            "expired": lambda conn, account: conn.execute(
                "UPDATE agent_account_leases SET expires_at=1001 WHERE account_id=?", (account,)),
            "replaced": lambda conn, account: conn.execute(
                "UPDATE agent_account_leases SET token='replacement-lease' WHERE account_id=?", (account,)),
            "missing": lambda conn, account: conn.execute(
                "DELETE FROM agent_account_leases WHERE account_id=?", (account,)),
        }
        for label, change in changes.items():
            with self.subTest(lease=label):
                fixture, client, delivery, job = self.scenario(change)
                self.assertEqual(("reconciliation", "remote_started"), (job["status"], job["stage"]))
                self.assertEqual("reconciliation", delivery["status"])
                self.assertIsNone(job["remote_result"])
                self.assertIsNone(delivery["result_url"])
                self.assertEqual((9, 1), fixture.balance())
                self.assertEqual(0, fixture.count("point_journals WHERE kind='capture'"))
                self.assertEqual(0, fixture.count("resources"))
                no_cloud = Mock(side_effect=AssertionError("An uncertain write must not be replayed"))
                self.assertFalse(run_one(fixture.path, clock=lambda: 1002, client_context=no_cloud))
                no_cloud.assert_not_called()
                client.store.assert_called_once()
                with read_connection(fixture.path) as conn:
                    lease = conn.execute("SELECT token FROM agent_account_leases WHERE account_id=?",
                                         (fixture.accounts[fixture.owner],)).fetchone()
                if label == "replaced":
                    self.assertEqual("replacement-lease", lease[0])
                else:
                    self.assertIsNone(lease)
                jobs.recover_jobs(fixture.path, now=1901)
                self.assertEqual((10, 0), fixture.balance())
                self.assertEqual(0, fixture.count("point_journals WHERE kind='capture'"))

    def test_another_process_taking_the_lease_fences_the_paused_worker(self):
        fixture = fixtures.DistributionDeliveryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        receipt = fixture.receive()
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe()
        resume = context.Event()
        process = context.Process(target=_paused_return_worker, args=(fixture.path, child, resume))
        process.start()
        child.close()
        try:
            self.assertTrue(parent.poll(25), "Worker must reach the actual result return boundary")
            self.assertEqual("cloud-result-received", parent.recv())
            with transaction(fixture.path) as conn:
                self.assertEqual(1, conn.execute("""UPDATE agent_account_leases SET token='replacement-lease'
                    WHERE account_id=? AND token='original-lease'""",
                    (fixture.accounts[fixture.owner],)).rowcount)
            resume.set()
            self.assertTrue(parent.poll(25), "Worker must finish after losing the account lease")
            self.assertEqual({"worked": True, "cloud_calls": 1}, parent.recv())
            process.join(10)
            self.assertEqual(0, process.exitcode)
        finally:
            resume.set()
            if process.is_alive():
                process.terminate()
            process.join(10)
            parent.close()
        self.assertFalse(process.is_alive())
        delivery = fixture.row("deliveries", receipt["delivery_id"])
        job = fixture.row("transfer_jobs", delivery["transfer_job_id"])
        self.assertEqual(("reconciliation", "remote_started"), (job["status"], job["stage"]))
        self.assertIsNone(job["remote_result"])
        self.assertIsNone(delivery["result_url"])
        self.assertEqual((9, 1), fixture.balance())
        self.assertEqual(0, fixture.count("resources"))
        self.assertEqual(0, fixture.count("point_journals WHERE kind='capture'"))
        with read_connection(fixture.path) as conn:
            self.assertEqual("replacement-lease", conn.execute(
                "SELECT token FROM agent_account_leases WHERE account_id=?", (fixture.accounts[fixture.owner],)).fetchone()[0])
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())
