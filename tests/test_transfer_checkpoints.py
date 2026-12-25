"""Durable receipts and real process death; no production/provider operations."""
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import time
import unittest
from unittest.mock import patch

_MISSING = object()

def _writer(path, job, phase, evidence, before_commit, pipe):
    os.environ.update(PYTHON_DOTENV_DISABLED="1", SQLITE_DB_PATH=path,
                      DISTRIBUTION_DB_PATH=path, WERKZEUG_RUN_MAIN="false")
    from src.db import transfer_checkpoints as receipts
    transaction = receipts.transaction

    def wait(label):
        pipe.send(label)
        time.sleep(30)
        raise RuntimeError("Parent did not stop isolated writer")

    @contextmanager
    def held_transaction(database):
        with transaction(database) as conn:
            conn.create_function("test_receipt_wait", 0, lambda: wait("before_commit"))
            conn.execute("""CREATE TEMP TRIGGER hold_receipt AFTER INSERT ON transfer_checkpoints
                BEGIN SELECT test_receipt_wait(); END""")
            yield conn

    try:
        with patch.object(receipts, "transaction", held_transaction if before_commit else transaction):
            receipts.record(job["id"], job["lease_token"], phase, evidence, path, now=1002)
        wait("committed")
    finally:
        pipe.close()


class TransferCheckpointTests(unittest.TestCase):
    def setUp(self):
        import test_distribution_deliveries as fixtures
        from src.db import transfer_checkpoints, transfer_jobs
        from src.db.distribution import read_connection, transaction
        self.receipts, self.jobs = transfer_checkpoints, transfer_jobs
        self.read, self.transaction = read_connection, transaction
        self.fixture = fixtures.DistributionDeliveryTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.path = self.fixture.path
        self.receipt = self.fixture.receive()
        self.job = self.jobs.claim_job(self.path, now=1001)
        self.jobs.mark_remote_started(self.job["id"], self.job["lease_token"], self.path, now=1001)

    def evidence(self, phase):
        return {"task_id": None if phase == "share_prepared" else "save-task" if phase in {"save_submitted", "saved"} else "share-task",
                "file_ids": None if phase == "save_submitted" else ["owned-one", "owned-two"],
                "name": "isolated resource", "share_id": "owned-share" if phase == "share_completed" else None}

    def record(self, phase, evidence=_MISSING, *, now=1002, token=None):
        self.receipts.record(self.job["id"], token or self.job["lease_token"], phase,
                             self.evidence(phase) if evidence is _MISSING else evidence, self.path, now=now)

    def history(self):
        with self.read(self.path) as conn:
            return self.receipts.listing(conn, self.job["id"])

    def error(self, code, fn, *args, **kwargs):
        from src.db.distribution import DistributionError
        with self.assertRaises(DistributionError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    def test_all_five_phases_are_ordered_scoped_and_not_money_operations(self):
        for phase in self.receipts.PHASES:
            self.record(phase)
        rows = self.history()
        self.assertEqual(list(self.receipts.PHASES), [row["phase"] for row in rows])
        for row in rows:
            self.assertEqual((self.fixture.owner, self.fixture.accounts[self.fixture.owner], 1),
                             (row["owner_tenant_id"], row["account_id"], row["credential_generation"]))
            self.assertEqual(self.evidence(row["phase"]), row["evidence"])
        self.assertEqual((9, 1), self.fixture.balance())
        self.assertEqual(0, self.fixture.count("resources"))
        self.assertEqual(0, self.fixture.count("point_journals WHERE kind='capture'"))

    def test_identical_replay_is_noop_conflicts_and_rewriting_are_rejected(self):
        self.record("save_submitted")
        before = self.history()
        self.record("save_submitted", now=1003)
        self.assertEqual(before, self.history())
        self.error("INVALID_REMOTE_CHECKPOINT", self.record, "save_submitted",
                   {**self.evidence("save_submitted"), "task_id": "another"})
        for query in ("UPDATE transfer_checkpoints SET evidence='{}'", "DELETE FROM transfer_checkpoints",
                      "INSERT OR REPLACE INTO transfer_checkpoints SELECT job_id,phase,owner_tenant_id,account_id,credential_generation,'{}',created_at FROM transfer_checkpoints"):
            with self.assertRaises(sqlite3.IntegrityError), self.transaction(self.path) as conn:
                conn.execute(query)
        self.assertEqual(before, self.history())

    def test_concurrent_same_receipt_creates_one_immutable_row(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.record("save_submitted"), range(8)))
        self.assertEqual(1, len(self.history()))
        self.assertEqual((9, 1), self.fixture.balance())

    def test_invalid_phases_types_secrets_and_encoding_never_persist(self):
        invalid = [None, [], {}, {**self.evidence("save_submitted"), "cookie": "secret"}]
        invalid += [{**self.evidence("save_submitted"), "task_id": value}
                    for value in (None, 1, True, "", "https://provider.test/task", "x"*257)]
        invalid += [{**self.evidence("save_submitted"), "name": value} for value in (None, [], "x"*1025, "\ud800")]
        invalid += [{**self.evidence("save_submitted"), "file_ids": ["early"]},
                    {**self.evidence("save_submitted"), "share_id": "early"}]
        for evidence in invalid:
            with self.subTest(evidence=evidence):
                self.error("INVALID_REMOTE_CHECKPOINT", self.record, "save_submitted", evidence)
        for phase in (None, [], {}, "unknown"):
            self.error("INVALID_REMOTE_CHECKPOINT", self.record, phase, self.evidence("save_submitted"))
        self.assertEqual([], self.history())

    def test_invalid_file_ids_and_oversized_receipts_are_rejected(self):
        self.record("save_submitted")
        for files in ([], "id", [None], [[]], [1], ["0"], ["root"], ["/file"], ["one", "one"],
                      ["f"+str(i) for i in range(1001)], [str(i)+"x"*250 for i in range(40)]):
            with self.subTest(files=files):
                self.error("INVALID_REMOTE_CHECKPOINT", self.record, "saved", {**self.evidence("saved"), "file_ids": files})
        self.assertEqual(1, len(self.history()))

    def test_missing_predecessor_and_foreign_task_or_files_are_rejected(self):
        self.error("INVALID_REMOTE_CHECKPOINT", self.record, "saved")
        self.record("save_submitted")
        self.error("INVALID_REMOTE_CHECKPOINT", self.record, "saved", {**self.evidence("saved"), "task_id": "different"})
        self.record("saved")
        self.error("INVALID_REMOTE_CHECKPOINT", self.record, "share_prepared",
                   {**self.evidence("share_prepared"), "file_ids": ["foreign"]})
        self.record("share_prepared")
        self.error("INVALID_REMOTE_CHECKPOINT", self.record, "share_submitted",
                   {**self.evidence("share_submitted"), "file_ids": ["owned-two", "owned-one"]})
        self.record("share_submitted")
        self.error("INVALID_REMOTE_CHECKPOINT", self.record, "share_completed",
                   {**self.evidence("share_completed"), "task_id": "another"})
        self.assertEqual(4, len(self.history()))

    def test_cleaned_subset_is_allowed_but_not_changed_after_share_preparation(self):
        self.record("save_submitted")
        self.record("saved")
        for phase in self.receipts.PHASES[2:]:
            self.record(phase, {**self.evidence(phase), "file_ids": ["owned-two"]})
        self.assertEqual(["owned-two"], self.history()[-1]["evidence"]["file_ids"])

    def test_lost_expired_or_finalized_job_lease_cannot_append(self):
        self.error("JOB_LEASE_LOST", self.record, "save_submitted", token="other-worker")
        self.error("JOB_LEASE_LOST", self.record, "save_submitted", now=1181)
        self.jobs.mark_uncertain(self.job["id"], self.job["lease_token"], self.path, now=1002)
        self.error("JOB_LEASE_LOST", self.record, "save_submitted")
        self.assertEqual([], self.history())

    def test_changed_generation_owner_or_disabled_account_cannot_append(self):
        for column, value in (("credential_generation", 2), ("is_active", 0), ("is_valid", 0),
                              ("tenant_id", self.fixture.other)):
            with self.subTest(column=column), self.transaction(self.path) as conn:
                conn.execute("UPDATE cloud_accounts SET "+column+"=? WHERE id=?", (value, self.job["account_id"]))
            self.error("RESOURCE_OWNER_CHANGED", self.record, "save_submitted")
            with self.transaction(self.path) as conn:
                conn.execute("UPDATE cloud_accounts SET credential_generation=1,is_active=1,is_valid=1,tenant_id=? WHERE id=?",
                             (self.fixture.owner, self.job["account_id"]))
        self.assertEqual([], self.history())

    def test_non_checkpoint_cloud_and_prepared_job_are_rejected(self):
        for column, value, original in (("cloud_name", "百度网盘", "夸克网盘"), ("stage", "prepared", "remote_started")):
            with self.transaction(self.path) as conn:
                conn.execute("UPDATE transfer_jobs SET "+column+"=? WHERE id=?", (value, self.job["id"]))
            self.error("INVALID_REMOTE_CHECKPOINT", self.record, "save_submitted")
            with self.transaction(self.path) as conn:
                conn.execute("UPDATE transfer_jobs SET "+column+"=? WHERE id=?", (original, self.job["id"]))

    def test_write_error_is_atomic_and_does_not_change_frozen_points(self):
        with self.transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER refuse_receipt AFTER INSERT ON transfer_checkpoints BEGIN SELECT RAISE(ABORT,'isolated'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.record("save_submitted")
        self.assertEqual([], self.history())
        self.assertEqual((9, 1), self.fixture.balance())

    def test_explicit_v11_upgrade_preserves_rows_custom_schema_and_backup(self):
        from scripts.migrate_distribution import backup_database
        from src.db.distribution import migrate, require_initialized
        with self.transaction(self.path) as conn:
            conn.execute("DROP TABLE transfer_recovery_checks")
            conn.execute("DROP TABLE transfer_checkpoints")
            conn.execute("DELETE FROM distribution_migrations WHERE version>=12")
            conn.execute("CREATE TABLE custom_data(value TEXT)")
            conn.execute("INSERT INTO custom_data VALUES('keep')")
            before = list(conn.iterdump())
        backup = Path(self.fixture.directory.name) / "before-v12.db"
        backup_database(self.path, backup)
        self.error("DISTRIBUTION_NOT_INITIALIZED", require_initialized, self.path)
        migrate(self.path, "main.test")
        migrate(self.path, "main.test")
        require_initialized(self.path)
        self.assertEqual((9, 1), self.fixture.balance())
        with self.read(self.path) as conn, self.read(backup) as old:
            self.assertEqual(before, list(old.iterdump()))
            self.assertEqual("keep", conn.execute("SELECT value FROM custom_data").fetchone()[0])
            self.assertEqual(0, conn.execute("SELECT count(*) FROM transfer_checkpoints").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())
        self.record("save_submitted")

    def test_failed_migration_rolls_back_new_table_and_marker(self):
        from src.db.distribution import migrate
        with self.transaction(self.path) as conn:
            conn.execute("DROP TABLE transfer_recovery_checks")
            conn.execute("DROP TABLE transfer_checkpoints")
            conn.execute("DELETE FROM distribution_migrations WHERE version>=12")
            before = list(conn.iterdump())
        self.error("MAIN_DOMAIN_CONFLICT", migrate, self.path, "different.test")
        with self.read(self.path) as conn:
            self.assertEqual(before, list(conn.iterdump()))

    def test_admin_detail_exposes_only_whitelisted_receipts_without_settling(self):
        from flask import Flask
        from src.routes.agent_routes import init_distribution
        self.record("save_submitted")
        self.jobs.mark_uncertain(self.job["id"], self.job["lease_token"], self.path, now=1003)
        app = Flask(__name__)
        app.config.update(TESTING=True, DISTRIBUTION_ENABLED=True, DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET="receipt-secret-"+"s"*40, DISTRIBUTION_COOKIE_SECURE=False)
        init_distribution(app)
        client = app.test_client()
        endpoint = "/admin/api/distribution/recovery/transfer/"+self.job["id"]
        self.assertEqual(401, client.get(endpoint, base_url="http://main.test").status_code)
        client.set_cookie("token", "isolated-token", domain="main.test")
        with patch("src.utils.auth_utils.validate_jwt_token", return_value={"sub": "admin"}):
            response = client.get(endpoint, base_url="http://main.test")
        self.assertEqual(200, response.status_code)
        self.assertEqual("no-store", response.headers["Cache-Control"])
        self.assertEqual(self.history(), response.json["data"]["remote_checkpoints"])
        self.assertNotRegex(response.get_data(as_text=True), "cookie|credential_key|source_url|source001|lease_token|stoken")
        self.assertEqual(404, client.get("/agent-api/v1/recovery/transfer/"+self.job["id"], base_url="http://main.test").status_code)
        self.assertEqual((9, 1), self.fixture.balance())

    def test_receipts_survive_account_deletion_and_do_not_authorize_current_generation(self):
        self.record("save_submitted")
        with self.transaction(self.path) as conn:
            conn.execute("DELETE FROM cloud_accounts WHERE id=?", (self.job["account_id"],))
        self.assertEqual(1, len(self.history()))
        self.error("RESOURCE_OWNER_CHANGED", self.record, "saved")

    def test_nested_recorder_context_restores_previous_callback_after_failure(self):
        from src.clients.quark_client import QuarkPanClient
        client = object.__new__(QuarkPanClient)
        client.begin_transfer_trace()
        events = []
        def outer(*args): events.append(args[0])
        def broken(*args): raise OSError("isolated receipt failure")
        with client._transfer_checkpoints(outer):
            with self.assertRaises(OSError), client._transfer_checkpoints(broken):
                client._checkpoint_transfer("saved", "task")
            client._checkpoint_transfer("after", "task")
        client._checkpoint_transfer("outside", "task")
        self.assertEqual(["after"], events)

    def test_generic_delete_task_does_not_become_a_transfer_receipt(self):
        from src.clients.quark_client import QuarkPanClient
        from src.clients.uc_client import UcPanClient
        from unittest.mock import Mock
        for cls in (QuarkPanClient, UcPanClient):
            with self.subTest(client=cls.__name__):
                client = object.__new__(cls)
                client._request = Mock(side_effect=[{"status": 200, "data": {"task_id": "delete-task"}},
                                                   {"status": 200, "data": {"status": 2}}])
                recorder = Mock()
                client.begin_transfer_trace()
                with client._transfer_checkpoints(recorder), patch("time.sleep"):
                    self.assertTrue(client.delete_owned_files(["owned-file"]))
                recorder.assert_not_called()

    def _kill_writer(self, before_commit):
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual("wal", conn.execute("PRAGMA journal_mode=WAL").fetchone()[0])
        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        process = context.Process(target=_writer, args=(self.path, self.job, "save_submitted",
            self.evidence("save_submitted"), before_commit, child), name="isolated-receipt-writer")
        process.start()
        child.close()
        try:
            self.assertTrue(parent.poll(20), "No signal from isolated receipt writer")
            self.assertEqual("before_commit" if before_commit else "committed", parent.recv())
            self.assertTrue(process.is_alive())
            process.kill()
            process.join(15)
            self.assertFalse(process.is_alive())
            self.assertEqual(0 if before_commit else 1, len(self.history()))
            self.jobs.recover_jobs(self.path, now=1182)
            self.assertEqual("reconciliation", self.fixture.row("transfer_jobs", self.job["id"])["status"])
            self.assertEqual((9, 1), self.fixture.balance())
            with self.read(self.path) as conn:
                self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
                self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())
        finally:
            if process.is_alive():
                process.kill()
                process.join(15)
            parent.close()
            process.close()

    def test_process_killed_inside_receipt_transaction_leaves_no_half_proof(self):
        self._kill_writer(True)

    def test_process_killed_after_receipt_commit_keeps_queryable_task_id(self):
        self._kill_writer(False)
