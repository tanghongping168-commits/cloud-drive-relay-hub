"""Real spawned-worker termination at durable boundaries; simulated cloud only."""
from contextlib import closing, contextmanager, ExitStack
import json
import multiprocessing
import os
from pathlib import Path
import secrets
import sqlite3
import unittest
from unittest.mock import patch


def _provider_result():
    return {"file_id": "crash-test-file", "name": "crash-test-resource",
            "share_link": "https://pan.quark.cn/s/crashowned001", "credential_generation": 1}


def _client_context(provider, checkpoint=None):
    @contextmanager
    def factory(owner, account, *, path):
        from types import SimpleNamespace
        from src.db.distribution import transaction
        class Client:
            def store(self, source, target):
                with closing(sqlite3.connect(provider)) as remote:
                    remote.execute("INSERT INTO effects(owner,account_id,result) VALUES(?,?,?)",
                                   (owner, account, json.dumps(_provider_result())))
                    remote.commit()
                if checkpoint:
                    checkpoint("after_remote_mutation")
                result = _provider_result()
                return result["file_id"], result["name"], result["share_link"]
        with transaction(path) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)", (account, owner, "isolated-lease", 2000))
        try:
            yield SimpleNamespace(tenant_id=owner, account_id=account, generation=1, lease="isolated-lease", client=Client())
        finally:
            with transaction(path) as conn:
                conn.execute("DELETE FROM agent_account_leases WHERE account_id=? AND token='isolated-lease'", (account,))
    return factory


def _crash_worker(database, provider, phase, pipe, stopped):
    # Spawn imports this test module before entering the target. Keep all app
    # imports below the disposable environment and outbound-network guards.
    os.environ.update(SQLITE_DB_PATH=database, DISTRIBUTION_DB_PATH=database,
                      SECRET_KEY="isolated-process-crash-secret-2026", WERKZEUG_RUN_MAIN="false",
                      ADMIN_USERNAME="isolated-qa", ADMIN_PASSWORD="isolated-unused-password",
                      ADMIN_RESET_PASSWORD="", FORCE_RESET_PASSWORD="", DISTRIBUTION_ENABLED="false")
    def checkpoint(current):
        if current == phase:
            pipe.send({"checkpoint": current})
            if not stopped.wait(60):
                raise RuntimeError("Parent failed to terminate isolated worker")
            raise RuntimeError("Isolated worker checkpoint released")
    try:
        with ExitStack() as guards:
            guards.enter_context(patch("dotenv.load_dotenv"))
            guards.enter_context(patch("src.configs.logging_setup.setup_logging"))
            guards.enter_context(patch("src.services.scheduler_service.start_scheduler"))
            import requests
            guards.enter_context(patch("requests.sessions.Session.request", side_effect=requests.ConnectionError("Crash test blocks live network")))
            guards.enter_context(patch("curl_cffi.requests.Session.request", side_effect=requests.ConnectionError("Crash test blocks live network")))
            from src.db import transfer_jobs as jobs
            from src.services.transfer_worker_service import run_one
            claim, record, complete, transaction = jobs.claim_job, jobs.record_remote_result, jobs.complete_job, jobs.transaction

            def claim_boundary(*args, **kwargs):
                if phase == "claim_transaction":
                    @contextmanager
                    def blocked_claim(path=None):
                        with transaction(path) as conn:
                            conn.create_function("qa_crash_checkpoint", 0, lambda: checkpoint("claim_transaction"))
                            conn.execute("""CREATE TEMP TRIGGER qa_claim BEFORE UPDATE OF lease_token ON transfer_jobs
                                WHEN NEW.status='running' BEGIN SELECT qa_crash_checkpoint(); END""")
                            yield conn
                    with patch.object(jobs, "transaction", blocked_claim):
                        return claim(*args, **kwargs)
                return claim(*args, **kwargs)

            def record_boundary(*args, **kwargs):
                result = record(*args, **kwargs)
                checkpoint("remote_done")
                return result

            def complete_boundary(*args, **kwargs):
                if phase == "settlement_transaction":
                    @contextmanager
                    def blocked_settlement(path=None):
                        with transaction(path) as conn:
                            conn.create_function("qa_crash_checkpoint", 0, lambda: checkpoint("settlement_transaction"))
                            conn.execute("""CREATE TEMP TRIGGER qa_settle BEFORE INSERT ON distribution_outbox
                                WHEN NEW.event_type='delivery.succeeded' BEGIN SELECT qa_crash_checkpoint(); END""")
                            yield conn
                    with patch.object(jobs, "transaction", blocked_settlement):
                        return complete(*args, **kwargs)
                result = complete(*args, **kwargs)
                checkpoint("settled")
                return result

            def checker(url):
                if url != _provider_result()["share_link"]:
                    checkpoint("prepared")
                return {"state": "ok", "file_count": 1}

            guards.enter_context(patch.object(jobs, "claim_job", side_effect=claim_boundary))
            guards.enter_context(patch.object(jobs, "record_remote_result", side_effect=record_boundary))
            guards.enter_context(patch.object(jobs, "complete_job", side_effect=complete_boundary))
            worked = run_one(database, clock=lambda: 1001, client_context=_client_context(provider, checkpoint), checker=checker)
            pipe.send({"unexpected_completion": worked})
    except BaseException as exc:
        pipe.send({"error_type": type(exc).__name__})
        raise SystemExit(2)
    finally:
        pipe.close()


class ProcessCrashTests(unittest.TestCase):
    def setUp(self):
        import test_distribution_deliveries as fixtures
        self.fixture = fixtures.DistributionDeliveryTests("test_tokens_are_random_opaque_and_scoped")
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.path = self.fixture.path
        # Exercise the intended local WAL/FULL topology, not an in-memory DB.
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual("wal", conn.execute("PRAGMA journal_mode=WAL").fetchone()[0])
        self.provider = str(Path(self.fixture.directory.name) / "simulated-provider.db")
        with closing(sqlite3.connect(self.provider)) as conn:
            conn.execute("CREATE TABLE effects(id INTEGER PRIMARY KEY,owner TEXT,account_id INTEGER,result TEXT)")
            conn.commit()
        self.key = secrets.token_hex(16)
        self.receipt = self.fixture.receive(self.key)
        self.delivery_id = self.receipt["delivery_id"]
        self.job_id = self.fixture.row("deliveries", self.delivery_id)["transfer_job_id"]

    def effects(self):
        with closing(sqlite3.connect(self.provider)) as conn:
            return conn.execute("SELECT count(*) FROM effects").fetchone()[0]

    def captures(self):
        return self.fixture.count("point_journals WHERE kind='capture'")

    def audit(self):
        from src.db.distribution import read_connection
        from src.services.delivery_audit_service import audit_deliveries
        self.assertTrue(audit_deliveries(self.path)["ok"])
        with read_connection(self.path) as conn:
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())

    def work(self, now=1200):
        from src.services.transfer_worker_service import run_one
        return run_one(self.path, clock=lambda: now, client_context=_client_context(self.provider),
                       checker=lambda _: {"state": "ok", "file_count": 1})

    def kill_at(self, phase):
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        stopped = context.Event()
        process = context.Process(target=_crash_worker, args=(self.path, self.provider, phase, child, stopped),
                                  name="isolated-delivery-crash-test")
        process.start()
        child.close()
        try:
            self.assertTrue(parent.poll(25), "No checkpoint from isolated worker")
            self.assertEqual({"checkpoint": phase}, parent.recv())
            self.assertTrue(process.is_alive(), "Checkpoint must still hold a real live worker")
            # Read from a different SQLite connection while the child may hold
            # an uncommitted writer. Committed money must still be consistent.
            self.audit()
            if phase == "settled":
                self.assertEqual((9, 0), self.fixture.balance())
                self.assertEqual(1, self.captures())
            else:
                self.assertEqual((9, 1), self.fixture.balance())
                self.assertEqual(0, self.captures())
            process.kill()
            process.join(10)
            self.assertFalse(process.is_alive())
            self.assertNotEqual(0, process.exitcode)
        finally:
            if process.is_alive():
                process.kill()
                process.join(10)
            parent.close()
            if not process.is_alive():
                process.close()
        self.audit()

    def assert_completed_once(self):
        self.assertEqual(1, self.effects())
        self.assertEqual(1, self.captures())
        self.assertEqual((9, 0), self.fixture.balance())
        self.assertEqual(1, self.fixture.count("resources"))
        self.assertEqual(1, self.fixture.count("distribution_outbox WHERE event_type='delivery.succeeded'"))
        self.assertEqual("succeeded", self.fixture.row("deliveries", self.delivery_id)["status"])
        self.assertEqual("succeeded", self.fixture.row("transfer_jobs", self.job_id)["status"])
        self.assertFalse(self.work())
        self.audit()

    def test_kill_inside_claim_transaction_rolls_back_lease_and_recovers(self):
        self.kill_at("claim_transaction")
        row = self.fixture.row("transfer_jobs", self.job_id)
        self.assertEqual(("queued", None, 0), (row["status"], row["lease_token"], row["attempts"]))
        self.assertEqual(0, self.effects())
        self.assertTrue(self.work(now=1002))
        self.assert_completed_once()

    def test_kill_before_remote_reclaims_only_after_lease_expiry(self):
        self.kill_at("prepared")
        self.assertEqual(0, self.effects())
        self.assertFalse(self.work(now=1002))
        old = self.fixture.row("transfer_jobs", self.job_id)["lease_token"]
        self.assertTrue(self.work())
        from src.db import transfer_jobs as jobs
        self.fixture.assertCode("JOB_LEASE_LOST", jobs.mark_remote_started, self.job_id, old, self.path, now=1201)
        self.assert_completed_once()

    def test_kill_after_remote_effect_never_automatically_repeats_store(self):
        from src.db import transfer_jobs as jobs
        self.kill_at("after_remote_mutation")
        self.assertEqual(1, self.effects())
        self.assertFalse(self.work())
        self.assertFalse(self.work(now=1201))
        self.assertEqual("reconciliation", self.fixture.row("transfer_jobs", self.job_id)["status"])
        self.assertEqual((9, 1), self.fixture.balance())
        self.assertEqual(1, self.effects())
        with closing(sqlite3.connect(self.provider)) as conn:
            evidence = json.loads(conn.execute("SELECT result FROM effects").fetchone()[0])
        jobs.resolve_uncertain(self.job_id, "ops:isolated-proof", result=evidence, path=self.path, now=1202)
        self.assert_completed_once()

    def test_kill_after_remote_result_reuses_persisted_evidence_without_store(self):
        self.kill_at("remote_done")
        row = self.fixture.row("transfer_jobs", self.job_id)
        self.assertEqual("remote_done", row["status"])
        self.assertEqual(_provider_result(), json.loads(row["remote_result"]))
        self.assertEqual(0, self.fixture.count("resources"))
        self.assertTrue(self.work())
        self.assert_completed_once()

    def test_kill_inside_settlement_rolls_back_all_money_resource_and_outbox(self):
        self.kill_at("settlement_transaction")
        self.assertEqual("remote_done", self.fixture.row("transfer_jobs", self.job_id)["status"])
        self.assertEqual(0, self.fixture.count("resources"))
        self.assertEqual(0, self.fixture.count("distribution_outbox WHERE event_type='delivery.succeeded'"))
        self.assertTrue(self.work())
        self.assert_completed_once()

    def test_kill_after_commit_keeps_replay_and_never_charges_again(self):
        self.kill_at("settled")
        replay = self.fixture.receive(self.key, now=1002)
        self.assertEqual(self.delivery_id, replay["delivery_id"])
        self.assertEqual(_provider_result()["share_link"], replay["url"])
        self.assert_completed_once()

    def test_kill_unknown_then_deadline_releases_and_late_proof_never_charges(self):
        from src.db import transfer_jobs as jobs
        self.kill_at("after_remote_mutation")
        jobs.recover_jobs(self.path, now=1900)
        self.assertEqual((10, 0), self.fixture.balance())
        self.assertEqual(0, self.captures())
        self.assertEqual("failed", self.fixture.row("deliveries", self.delivery_id)["status"])
        jobs.resolve_uncertain(self.job_id, "ops:late-isolated-proof", result=_provider_result(), path=self.path, now=1901)
        self.assertEqual((10, 0), self.fixture.balance())
        self.assertEqual(0, self.captures())
        self.assertEqual(1, self.effects())
        self.assertEqual(1, self.fixture.count("resources"))
        self.assertFalse(self.work(now=1902))
        self.audit()


if __name__ == "__main__":
    unittest.main()
