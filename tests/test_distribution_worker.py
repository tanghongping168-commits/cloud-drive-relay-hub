"""Worker transport contract: real ledger, fake isolated cloud transport."""
from contextlib import contextmanager
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_distribution_deliveries as fixtures
from test_distribution_deliveries import SOURCE, SHARE, MAIN_SHARE
from src.db.distribution import DistributionError, transaction
from src.db import transfer_jobs as jobs
from src.services.transfer_worker_service import run_one, _root
from src.services.agent_account_service import transfer_account_client, _rotate_token


class DistributionWorkerTests(unittest.TestCase):
    setUp = fixtures.DistributionDeliveryTests.setUp
    ticket_for = fixtures.DistributionDeliveryTests.ticket_for
    receive = fixtures.DistributionDeliveryTests.receive
    row = fixtures.DistributionDeliveryTests.row
    count = fixtures.DistributionDeliveryTests.count
    balance = fixtures.DistributionDeliveryTests.balance
    result = fixtures.DistributionDeliveryTests.result
    assertCode = fixtures.DistributionDeliveryTests.assertCode

    def context(self, client, *, generation=1, exit_error=False):
        @contextmanager
        def factory(owner, account, *, path):
            handle = SimpleNamespace(tenant_id=owner, account_id=account, generation=generation, lease="test-lease", client=client)
            with transaction(path) as conn:
                conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)", (account, owner, handle.lease, 2000))
            try:
                yield handle
                if exit_error:
                    raise RuntimeError("sensitive-session-close-error")
            finally:
                with transaction(path) as conn:
                    conn.execute("DELETE FROM agent_account_leases WHERE account_id=? AND token=?", (account, handle.lease))
        return factory

    def work(self, context, checker=None):
        return run_one(self.path, clock=lambda: 1001, client_context=context, checker=checker or (lambda _: {"state": "ok"}))

    def test_complete_transport_to_resource_bill_and_response(self):
        receipt = self.receive()
        client = Mock()
        client.store.return_value = ("file", "test", SHARE)
        checker = Mock(return_value={"state": "ok", "file_count": 1})
        self.assertTrue(self.work(self.context(client), checker))
        self.assertEqual("succeeded", self.row("deliveries", receipt["delivery_id"])["status"])
        self.assertEqual((9, 0), self.balance())
        client.store.assert_called_once_with(SOURCE, "0")
        self.assertEqual([SOURCE, SHARE], [c.args[0] for c in checker.call_args_list])
        self.assertFalse(self.work(self.context(client)))

    def test_known_bad_or_empty_source_never_calls_store(self):
        for health in ({"state": "bad"}, {"state": "locked"}, {"state": "ok", "file_count": 0}):
            with self.subTest(health=health):
                receipt = self.receive()
                client = Mock()
                self.work(self.context(client), lambda _: health)
                client.store.assert_not_called()
                self.assertEqual("failed", self.row("deliveries", receipt["delivery_id"])["status"])
                self.assertEqual((10, 0), self.balance())

    def test_bad_generated_share_never_captured(self):
        receipt = self.receive()
        client = Mock()
        client.store.return_value = ("file", "test", SHARE)
        checker = lambda url: {"state": "ok" if url == SOURCE else "bad"}
        self.work(self.context(client), checker)
        row = self.row("deliveries", receipt["delivery_id"])
        self.assertEqual("reconciliation", row["status"])
        self.assertIsNone(row["result_url"])
        self.assertEqual((9, 1), self.balance())
        self.assertIn(SHARE, self.row("transfer_jobs", row["transfer_job_id"])["remote_result"])

    def test_ambiguous_none_partial_and_exception_not_automatic_retry(self):
        for value in (None, (None, None, None), ("file", "test", ""), RuntimeError("cookie=secret")):
            with self.subTest(value=type(value).__name__):
                # A distinct source gives each ambiguous job its own recovery key.
                ticket = self.ticket_for(source_url=SOURCE.replace("source001", "source" + str(self.count("deliveries"))))
                receipt = self.receive(ticket=ticket)
                client = Mock()
                if isinstance(value, Exception):
                    client.store.side_effect = value
                else:
                    client.store.return_value = value
                self.work(self.context(client))
                self.assertEqual("reconciliation", self.row("deliveries", receipt["delivery_id"])["status"])
                client.store.assert_called_once()
        self.assertEqual((6, 4), self.balance())

    def test_session_close_failure_does_not_lose_persisted_success(self):
        receipt = self.receive()
        client = Mock()
        client.store.return_value = ("file", "test", SHARE)
        self.work(self.context(client, exit_error=True))
        self.assertEqual("succeeded", self.row("deliveries", receipt["delivery_id"])["status"])
        self.assertEqual((9, 0), self.balance())

    def traced_client(self, *, mutation=False, error=False):
        client = SimpleNamespace(distribution_transfer_trace_version=1)
        def begin():
            client.distribution_mutation_started = False
        def store(*args):
            if mutation:
                client.distribution_mutation_started = True
            if error:
                raise RuntimeError("isolated preflight/transport error")
            return None, None, None
        client.begin_transfer_trace = begin
        client.store = Mock(side_effect=store)
        return client

    def test_audited_preflight_failure_immediately_falls_back_without_fee(self):
        receipt = self.receive()
        self.work(self.context(self.traced_client()))
        row = self.row("deliveries", receipt["delivery_id"])
        self.assertEqual("MAIN", self.row("transfer_jobs", row["transfer_job_id"])["owner_tenant_id"])
        self.assertEqual((10, 0), self.balance())
        self.assertEqual(1, self.count("distribution_audit WHERE action='job.no_mutation_v1'"))
        main = Mock()
        main.store.return_value = ("file-main", "test", MAIN_SHARE)
        self.work(self.context(main))
        self.assertEqual("succeeded", self.row("deliveries", receipt["delivery_id"])["status"])
        self.assertEqual((10, 0), self.balance())

    def test_audited_preflight_exception_also_falls_back_without_fee(self):
        receipt = self.receive()
        self.work(self.context(self.traced_client(error=True)))
        row = self.row("deliveries", receipt["delivery_id"])
        self.assertEqual("MAIN", self.row("transfer_jobs", row["transfer_job_id"])["owner_tenant_id"])
        self.assertEqual((10, 0), self.balance())

    def test_started_mutation_never_uses_preflight_fallback(self):
        receipt = self.receive()
        self.work(self.context(self.traced_client(mutation=True, error=True)))
        self.assertEqual("reconciliation", self.row("deliveries", receipt["delivery_id"])["status"])
        self.assertEqual((9, 1), self.balance())
        self.assertEqual(0, self.count("distribution_audit WHERE action='job.no_mutation_v1'"))

    def test_stale_generation_is_known_preflight_failure_not_cloud_copy(self):
        receipt = self.receive()
        client = Mock()
        self.work(self.context(client, generation=2))
        client.store.assert_not_called()
        self.assertEqual((10, 0), self.balance())
        row = self.row("deliveries", receipt["delivery_id"])
        self.assertEqual("MAIN", self.row("transfer_jobs", row["transfer_job_id"])["owner_tenant_id"])

    def test_busy_account_defers_without_release_or_remote_operation(self):
        receipt = self.receive()
        @contextmanager
        def busy(*args, **kwargs):
            raise DistributionError("ACCOUNT_BUSY", "busy", 409)
            yield
        self.work(busy)
        job = self.row("transfer_jobs", self.row("deliveries", receipt["delivery_id"])["transfer_job_id"])
        self.assertEqual(("queued", "prepared"), (job["status"], job["stage"]))
        self.assertEqual((9, 1), self.balance())

    def test_recovered_remote_done_only_checks_and_settles_never_store(self):
        receipt = self.receive()
        job = jobs.claim_job(self.path, now=1000, lease_seconds=15)
        jobs.mark_remote_started(job["id"], job["lease_token"], self.path, now=1000)
        jobs.record_remote_result(job["id"], job["lease_token"], self.result(), self.path, now=1001)
        context = Mock(side_effect=AssertionError("must not open cloud client"))
        run_one(self.path, clock=lambda: 1015, client_context=context, checker=lambda _: {"state": "ok"})
        self.assertEqual("succeeded", self.row("deliveries", receipt["delivery_id"])["status"])
        context.assert_not_called()

    def test_unverified_share_is_not_charged_or_cached_and_retries_read_only(self):
        receipt = self.receive()
        client = Mock()
        client.store.return_value = ("file", "test", SHARE)
        self.work(self.context(client), lambda _: {"state": "uncertain"})
        self.assertEqual("pending", self.row("deliveries", receipt["delivery_id"])["status"])
        self.assertEqual((9, 1), self.balance())
        self.assertEqual(0, self.count("resources"))
        second = self.receive(now=1002)
        self.assertEqual("pending", second["status"])
        self.assertEqual((8, 2), self.balance())
        unused = Mock(side_effect=AssertionError("saved share must not be created again"))
        self.assertFalse(run_one(self.path, clock=lambda: 1015, client_context=unused))
        self.assertTrue(run_one(self.path, clock=lambda: 1016, client_context=unused,
                                checker=lambda _: {"state": "ok", "file_count": 1}))
        self.assertEqual("succeeded", self.row("deliveries", receipt["delivery_id"])["status"])
        self.assertEqual("succeeded", self.row("deliveries", second["delivery_id"])["status"])
        self.assertEqual((8, 0), self.balance())
        client.store.assert_called_once()
        unused.assert_not_called()

    def test_provider_pause_falls_back_without_a_charge_or_remote_write(self):
        receipt = self.receive()
        client_factory = Mock(side_effect=AssertionError("paused provider must not write"))
        with patch.dict("os.environ", DISTRIBUTION_TRANSFER_APPROVED_CLOUDS="UC网盘"):
            self.assertTrue(self.work(client_factory))
            second = self.receive(now=1002)
        self.assertEqual("original", self.row("deliveries", receipt["delivery_id"])["mode"])
        self.assertEqual("succeeded", second["status"])
        self.assertEqual((10, 0), self.balance())
        client_factory.assert_not_called()

    def test_committed_remote_receipt_times_out_to_review_without_charging(self):
        receipt = self.receive()
        job = jobs.claim_job(self.path, now=1000)
        jobs.mark_remote_started(job["id"], job["lease_token"], self.path, now=1000)
        jobs.record_remote_result(job["id"], job["lease_token"], self.result(), self.path, now=1001)
        jobs.recover_jobs(self.path, now=job["deadline"])
        persisted = self.row("transfer_jobs", job["id"])
        self.assertEqual(("reconciliation", "remote_done", "TRANSFER_DEADLINE"),
                         (persisted["status"], persisted["stage"], persisted["error_code"]))
        self.assertIn(SHARE, persisted["remote_result"])
        self.assertEqual("failed", self.row("deliveries", receipt["delivery_id"])["status"])
        self.assertEqual((10, 0), self.balance())

    def test_main_transport_uses_explicit_main_owner_and_never_agent_fee(self):
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET is_valid=0 WHERE tenant_id=?", (self.owner,))
        receipt = self.receive()
        client = Mock()
        client.store.return_value = ("file", "test", MAIN_SHARE)
        captured = []
        base = self.context(client)
        def factory(owner, account, **kwargs):
            captured.append((owner, account))
            return base(owner, account, **kwargs)
        self.work(factory)
        self.assertEqual([("MAIN", self.accounts["MAIN"])], captured)
        self.assertEqual((10, 0), self.balance())
        self.assertEqual("platform", self.row("deliveries", receipt["delivery_id"])["mode"])

    def test_actual_main_context_is_leased_without_agent_encryption(self):
        client = Mock()
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client) as factory:
            with transfer_account_client("MAIN", self.accounts["MAIN"], path=self.path) as handle:
                self.assertEqual("MAIN", handle.tenant_id)
                self.assertEqual("isolated", factory.call_args.args[0]["credential"])
                self.assertEqual(1, self.count("agent_account_leases"))
                self.assertEqual("MAIN", client.tenant_id)
        self.assertEqual(0, self.count("agent_account_leases"))
        client.session.close.assert_called_once()

    def test_main_refresh_token_cas_stays_in_same_database_and_owner(self):
        account = self.accounts["MAIN"]
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET cloud_name='迅雷网盘',credential='old-token' WHERE id=?", (account,))
        client = Mock()
        with patch("src.services.account_pool_manager.AccountPoolManager.create_client_for_account", return_value=client):
            with transfer_account_client("MAIN", account, path=self.path) as handle:
                self.assertFalse(_rotate_token(handle, "new-token", "wrong"))
                self.assertTrue(_rotate_token(handle, "new-token", "old-token"))
                self.assertEqual(1, handle.generation)
                self.assertFalse(_rotate_token(handle, "stale-new-token", "old-token"))
        row = self.row("cloud_accounts", account)
        self.assertIn("new-token", row["credential"])
        self.assertEqual(1, row["credential_generation"])
        self.assertIsNone(row["credential_key_version"])
        self.assertEqual("isolated", self.row("cloud_accounts", self.accounts[self.owner])["credential"])

    def test_platform_root_contracts(self):
        self.assertEqual("", _root("迅雷网盘"))
        self.assertEqual("/", _root("百度网盘"))
        self.assertEqual("root", _root("阿里云盘"))
        self.assertEqual("root", _root("移动云盘"))
        self.assertEqual("0", _root("夸克网盘"))


if __name__ == "__main__":
    unittest.main()
