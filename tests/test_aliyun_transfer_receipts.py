"""Native copy evidence, explicit migration and real WAL process death."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
import json
import multiprocessing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.db import aliyun_transfer_receipts as receipts, transfer_jobs, transfer_remote_files
from src.db.distribution import DistributionError, migrate, read_connection, require_initialized, transaction


def _receipt_child(path, job, handle, evidence, before_commit, pipe):
    os.environ.update(PYTHON_DOTENV_DISABLED="1", SQLITE_DB_PATH=path, DISTRIBUTION_DB_PATH=path)
    original = receipts.transaction
    def wait(label):
        pipe.send(label)
        time.sleep(60)
        raise AssertionError("Parent did not stop owned process")
    @contextmanager
    def held(database):
        with original(database) as conn:
            conn.create_function("receipt_wait", 0, lambda: wait("before_commit"))
            conn.execute("CREATE TEMP TRIGGER hold_native AFTER INSERT ON aliyun_transfer_receipts BEGIN SELECT receipt_wait(); END")
            yield conn
    try:
        with patch.object(receipts, "transaction", held if before_commit else original):
            receipts.record(job["id"], job["lease_token"], "copy_planned", evidence, path, now=1002, handle=handle)
        wait("committed")
    finally:
        pipe.close()


class AliyunReceiptTests(unittest.TestCase):
    def setUp(self):
        import test_distribution_deliveries as fixtures
        self.fixture = fixtures.DistributionDeliveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path = self.fixture.path
        account = self.fixture.accounts[self.fixture.owner]
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET cloud_name='阿里云盘',provider_subject='original-subject' WHERE id=?", (account,))
        self.fixture.receive(ticket=self.fixture.ticket_for(cloud_name="阿里云盘", source_url="https://www.alipan.com/s/source"))
        self.job = transfer_jobs.claim_job(self.path, now=1001)
        transfer_jobs.mark_remote_started(self.job["id"], self.job["lease_token"], self.path, now=1001)
        self.handle = SimpleNamespace(tenant_id=self.fixture.owner, account_id=account, generation=1,
                                      lease="isolated-native-lease", client=SimpleNamespace(drive_id="original-drive"))
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)", (account, self.fixture.owner, self.handle.lease, 1300))
        transfer_remote_files.record(self.job["id"], self.job["lease_token"], "intent", path=self.path, now=1001, handle=self.handle)
        self.plan = {"drive_id":"original-drive", "parent_id":"root", "share_id":"source", "name":"isolated resource",
                     "items":[{"request_id":"0", "source_id":"source-a"}, {"request_id":"1", "source_id":"source-b"}]}

    def record(self, event, evidence, **kwargs):
        receipts.record(self.job["id"], kwargs.pop("token", self.job["lease_token"]), event, evidence,
                        self.path, now=kwargs.pop("now", 1002), handle=kwargs.pop("handle", self.handle), **kwargs)

    def state(self):
        with read_connection(self.path) as conn:
            return receipts.snapshot(conn, self.job)

    def complete_copy(self):
        self.record("copy_planned", self.plan)
        for i in range(2):
            self.record("copy_received", {"request_id":str(i), "file_id":"target-"+str(i),
                                          "task_id":None if i == 0 else "real-task"})
        self.record("copy_completed", {"request_ids":["1", "0"]})

    def error(self, code, fn, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    def test_real_sync_async_mappings_and_filtered_share_do_not_post_money(self):
        self.complete_copy()
        self.record("share_prepared", {"file_ids":["target-1"], "name":self.plan["name"]})
        self.record("share_received", {"share_id":"owned", "share_url":"https://www.alipan.com/s/owned"})
        state = self.state()
        self.assertEqual("original-drive", state["context"]["drive_id"])
        self.assertEqual(None, state["items"][0]["task_id"])
        self.assertEqual("real-task", state["items"][1]["task_id"])
        self.assertTrue(all(item["completed"] for item in state["items"]))
        self.assertEqual(["target-1"], state["share_files"])
        self.assertEqual("owned", state["share_result"]["share_id"])
        self.assertEqual((9, 1), self.fixture.balance())
        self.assertEqual(0, self.fixture.count("resources"))
        self.assertEqual(0, self.fixture.count("point_journals WHERE kind='capture'"))
        self.assertNotRegex(json.dumps(state), 'access_token|refresh_token|share_token|cookie')

    def test_identical_plan_concurrent_replay_is_noop_conflicts_roll_back(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(lambda _: self.record("copy_planned", self.plan), range(8)))
        before = self.state()
        self.record("copy_planned", self.plan, now=1003)
        self.assertEqual(before, self.state())
        changed = deepcopy(self.plan)
        changed["items"][1]["source_id"] = "foreign-source"
        self.error("INVALID_ALIYUN_RECEIPT", self.record, "copy_planned", changed)
        self.assertEqual(before, self.state())

    def test_rewriting_deleting_replacing_native_receipts_is_forbidden(self):
        self.record("copy_planned", self.plan)
        before = self.state()
        queries = ("UPDATE aliyun_transfer_receipts SET evidence='{}'", "DELETE FROM aliyun_transfer_receipts",
                   "INSERT OR REPLACE INTO aliyun_transfer_receipts SELECT * FROM aliyun_transfer_receipts")
        for query in queries:
            with self.subTest(query=query), self.assertRaises(sqlite3.IntegrityError), transaction(self.path) as conn:
                conn.execute(query)
        self.assertEqual(before, self.state())

    def test_invalid_plan_never_leaves_a_partial_header_or_item(self):
        variants = [None, [], {}, {**self.plan, "cookie":"secret"}]
        for key, values in (("drive_id", ("root", None, [], True, "../drive", "foreign-drive")),
                            ("share_id", ("foreign", None, "source/path")),
                            ("parent_id", (None, "0", [], "/folder")),
                            ("name", (None, "x"*1025, "\ud800")),
                            ("items", ([], {}, [None], [{"request_id":"1", "source_id":"s"}],
                                       [{"request_id":"0", "source_id":"root"}], self.plan["items"]*501))):
            variants.extend({**self.plan, key:value} for value in values)
        duplicate = deepcopy(self.plan)
        duplicate["items"][1]["source_id"] = duplicate["items"][0]["source_id"]
        variants.append(duplicate)
        for value in variants:
            with self.subTest(value=str(value)[:100]):
                self.error("INVALID_ALIYUN_RECEIPT", self.record, "copy_planned", value)
                self.assertIsNone(self.state())

    def test_full_thousand_item_plan_is_atomic_without_legacy_json_truncation(self):
        plan = {**self.plan, "items":[{"request_id":str(i), "source_id":str(i)+"x"*250} for i in range(1000)]}
        self.record("copy_planned", plan)
        state = self.state()
        self.assertEqual(1000, state["context"]["count"])
        self.assertEqual(plan["items"][-1]["source_id"], state["items"][-1]["source_id"])
        with read_connection(self.path) as conn:
            self.assertEqual(1001, conn.execute("SELECT count(*) FROM aliyun_transfer_receipts").fetchone()[0])
            self.assertLess(conn.execute("SELECT max(length(evidence)) FROM aliyun_transfer_receipts").fetchone()[0], 16384)

    def test_partial_batches_and_missing_or_fake_task_ids_are_not_completion(self):
        self.record("copy_planned", self.plan)
        self.record("copy_received", {"request_id":"0", "file_id":"target-0", "task_id":"real-task"})
        for value in ({"request_id":"1", "file_id":"target-0", "task_id":"second"},
                      {"request_id":"1", "file_id":"target-1", "task_id":"real-task"},
                      {"request_id":"1", "file_id":"target-1", "task_id":""},
                      {"request_id":"1", "file_id":"target-1", "task_id":False},
                      {"request_id":"8", "file_id":"foreign", "task_id":None}):
            self.error("INVALID_ALIYUN_RECEIPT", self.record, "copy_received", value)
        for keys in (["0"], ["0", "0"], ["0", "1"], [True, "1"]):
            self.error("INVALID_ALIYUN_RECEIPT", self.record, "copy_completed", {"request_ids":keys})
        self.assertEqual(1, sum("file_id" in item for item in self.state()["items"]))
        self.assertFalse(any(item["completed"] for item in self.state()["items"]))

    def test_foreign_or_reordered_share_cannot_mutate_original_preparation(self):
        self.complete_copy()
        for files in ([], ["foreign"], ["target-0", "target-0"], "target-0", [None]):
            self.error("INVALID_ALIYUN_RECEIPT", self.record, "share_prepared", {"file_ids":files, "name":self.plan["name"]})
        self.record("share_prepared", {"file_ids":["target-1", "target-0"], "name":self.plan["name"]})
        before = self.state()
        self.record("share_prepared", {"file_ids":["target-1", "target-0"], "name":self.plan["name"]})
        self.error("INVALID_ALIYUN_RECEIPT", self.record, "share_prepared", {"file_ids":["target-0", "target-1"], "name":self.plan["name"]})
        self.assertEqual(before, self.state())

    def test_missing_predecessor_original_url_and_mismatched_share_ids_are_rejected(self):
        self.error("INVALID_ALIYUN_RECEIPT", self.record, "copy_received", {"request_id":"0", "file_id":"target-0", "task_id":None})
        self.complete_copy()
        good = {"share_id":"owned", "share_url":"https://www.alipan.com/s/owned"}
        self.error("INVALID_ALIYUN_RECEIPT", self.record, "share_received", good)
        self.record("share_prepared", {"file_ids":["target-0"], "name":self.plan["name"]})
        for value in ({"share_id":"source", "share_url":"https://www.alipan.com/s/source"},
                      {**good, "share_id":"another"}, {**good, "share_url":"https://www.alipan.com.evil.test/s/owned"},
                      {**good, "share_url":"https://www.alipan.com/not-share/owned"}, {**good, "secret":"no"}):
            self.error("INVALID_ALIYUN_RECEIPT", self.record, "share_received", value)
        self.record("share_received", good)

    def test_job_and_account_leases_fence_every_event(self):
        self.error("JOB_LEASE_LOST", self.record, "copy_planned", self.plan, token="wrong")
        self.error("JOB_LEASE_LOST", self.record, "copy_planned", self.plan, now=1181)
        for handle in (None, SimpleNamespace(**{**vars(self.handle), "lease":"wrong"}),
                       SimpleNamespace(**{**vars(self.handle), "generation":2})):
            self.error("ACCOUNT_LEASE_LOST", self.record, "copy_planned", self.plan, handle=handle)
        self.assertIsNone(self.state())

    def test_account_generation_status_subject_and_platform_changes_are_fenced(self):
        self.record("copy_planned", self.plan)
        for column, value, original in (("credential_generation",2,1), ("is_active",0,1),
                                        ("is_valid",0,1), ("provider_subject","changed","original-subject")):
            with transaction(self.path) as conn:
                conn.execute("UPDATE cloud_accounts SET "+column+"=? WHERE id=?", (value, self.handle.account_id))
            code = "INVALID_ALIYUN_RECEIPT" if column == "provider_subject" else "RESOURCE_OWNER_CHANGED"
            self.error(code, self.record, "copy_received", {"request_id":"0", "file_id":"target-0", "task_id":None})
            with transaction(self.path) as conn:
                conn.execute("UPDATE cloud_accounts SET "+column+"=? WHERE id=?", (original, self.handle.account_id))
        with transaction(self.path) as conn:
            conn.execute("UPDATE transfer_jobs SET cloud_name='UC网盘' WHERE id=?", (self.job["id"],))
        self.error("INVALID_ALIYUN_RECEIPT", self.record, "copy_planned", self.plan)

    def test_v14_backup_migration_preserves_original_data_and_custom_objects(self):
        from scripts.migrate_distribution import backup_database
        backup = Path(self.path).with_name("before-native.db")
        with transaction(self.path) as conn:
            conn.execute("DROP TABLE aliyun_transfer_receipts")
            conn.execute("DELETE FROM distribution_migrations WHERE version=15")
            conn.execute("CREATE TABLE custom_native_guard(id INTEGER PRIMARY KEY,value TEXT)")
            conn.execute("INSERT INTO custom_native_guard VALUES(1,'preserve')")
            conn.execute("CREATE INDEX custom_native_index ON custom_native_guard(value)")
            before = {table:[tuple(row) for row in conn.execute("SELECT * FROM "+table+" ORDER BY rowid")]
                      for table in ("wallets", "point_journals", "point_entries", "deliveries", "transfer_jobs", "transfer_remote_intents")}
        self.error("DISTRIBUTION_NOT_INITIALIZED", require_initialized, self.path)
        backup_database(self.path, backup)
        for _ in range(2):
            migrate(self.path, "main.test")
        require_initialized(self.path)
        with read_connection(self.path) as conn:
            self.assertTrue(receipts.schema_present(conn))
            self.assertEqual("preserve", conn.execute("SELECT value FROM custom_native_guard").fetchone()[0])
            self.assertIsNotNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='custom_native_index'").fetchone())
            for table, rows in before.items():
                self.assertEqual(rows, [tuple(row) for row in conn.execute("SELECT * FROM "+table+" ORDER BY rowid")])
        with read_connection(backup) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='aliyun_transfer_receipts'").fetchone())

    def test_main_detail_is_redacted_and_native_receipts_participate_in_manual_fence(self):
        from src.services.distribution_recovery_service import case_detail, reconcile_case
        self.complete_copy()
        self.record("share_prepared", {"file_ids":["target-0"], "name":self.plan["name"]})
        transfer_jobs.mark_uncertain(self.job["id"], self.job["lease_token"], self.path, now=1003)
        secret = "s"*50
        before = case_detail("transfer", self.job["id"], secret, self.path)
        projection = before["aliyun_receipts"]
        self.assertEqual((2, 2, 2), (projection["planned"], projection["received"], projection["completed"]))
        self.assertEqual(["target-0"], projection["share_file_ids"])
        self.assertNotRegex(json.dumps(before), 'source-a|source-b|source_id|original-subject|share_url|lease_token|refresh_token')
        # Simulate additional evidence in the private database, not a remote request.
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO aliyun_transfer_receipts VALUES(?,?,?,?,?,?,?,?)", (
                self.job["id"], "share_received", "", self.fixture.owner, self.handle.account_id, 1,
                json.dumps({"share_id":"owned", "share_url":"https://www.alipan.com/s/owned"}), 1004))
        after = case_detail("transfer", self.job["id"], secret, self.path)
        self.assertNotEqual(before["expected"], after["expected"])
        self.assertEqual("owned", after["aliyun_receipts"]["share_id"])
        self.assertNotIn("https://", json.dumps(after))
        data = {"expected":before["expected"], "confirmation":self.job["id"], "reviewed":True,
                "outcome":"failure", "evidence":None, "reason":"isolated changed native evidence"}
        self.error("VERSION_CONFLICT", reconcile_case, "transfer", self.job["id"], data, secret,
                   "admin:test", "native-stale-review-key-0001", self.path, 1005)
        self.assertEqual((9, 1), self.fixture.balance())

    def test_native_preview_cli_rejects_incomplete_or_live_modes_before_startup(self):
        import tempfile
        script = Path(__file__).resolve().parents[1] / "scripts/run_distribution_admin_demo.py"
        for flags in (("--aliyun-receipts-demo",), ("--aliyun-receipts-demo", "--recovery-demo", "--qr-login-live")):
            with self.subTest(flags=flags), tempfile.TemporaryDirectory(prefix="pan-native-cli-") as folder:
                result = subprocess.run([sys.executable, "-I", "-B", str(script), *flags], cwd=folder,
                                        capture_output=True, text=True, timeout=20)
                self.assertEqual(2, result.returncode, result.stdout+result.stderr)
                self.assertIn("requires --recovery-demo and forbids live QR", result.stderr)
                self.assertEqual([], list(Path(folder).iterdir()))

    def test_explicit_native_demo_seeds_real_receipts_and_file_registry_without_network(self):
        import base64
        from flask import Flask
        from scripts.run_distribution_admin_demo import seed_recovery_demo
        app = Flask(__name__)
        app.config.update(DISTRIBUTION_DB_PATH=self.path, DISTRIBUTION_CREDENTIAL_ACTIVE_KEY="demo",
                          DISTRIBUTION_CREDENTIAL_KEYS={"demo":base64.b64encode(b"x"*32).decode()})
        with transaction(self.path) as conn:
            conn.execute("UPDATE cloud_accounts SET is_active=0 WHERE id=?", (self.handle.account_id,))
        with app.app_context():
            seed_recovery_demo(self.path, self.fixture.owner, "s"*50, aliyun=True)
        with read_connection(self.path) as conn:
            native_job = conn.execute("SELECT j.* FROM transfer_jobs j JOIN aliyun_transfer_receipts r ON r.job_id=j.id AND r.phase='context'").fetchone()
            self.assertEqual("reconciliation", native_job["status"])
            state = receipts.snapshot(conn, native_job)
            self.assertEqual("isolated-original-drive", state["context"]["drive_id"])
            self.assertEqual(2, len(state["share_files"]))
            self.assertIsNone(state["share_result"])
            self.assertEqual(2, conn.execute("SELECT count(*) FROM transfer_remote_files WHERE job_id=?", (native_job["id"],)).fetchone()[0])
            self.assertIsNone(conn.execute("SELECT 1 FROM agent_account_leases WHERE token='isolated-aliyun-seed'").fetchone())

    def kill_receipt(self, before_commit):
        with read_connection(self.path) as conn:
            conn.execute("PRAGMA query_only=OFF")
            self.assertEqual("wal", conn.execute("PRAGMA journal_mode=WAL").fetchone()[0])
        context = multiprocessing.get_context("spawn")
        receiving, sending = context.Pipe(duplex=False)
        process = context.Process(target=_receipt_child, args=(self.path, self.job, self.handle, self.plan, before_commit, sending))
        process.start()
        sending.close()
        def stop():
            if process.is_alive():process.kill()
            process.join(15)
            receiving.close()
            process.close()
        self.addCleanup(stop)
        self.assertTrue(receiving.poll(30), "Owned receipt writer did not reach checkpoint")
        self.assertEqual("before_commit" if before_commit else "committed", receiving.recv())
        self.assertTrue(process.is_alive())
        process.kill()
        process.join(15)
        self.assertFalse(process.is_alive())
        self.assertNotEqual(0, process.exitcode)
        if before_commit:
            self.assertIsNone(self.state())
        else:
            self.assertEqual(2, self.state()["context"]["count"])
        self.record("copy_planned", self.plan)
        self.assertEqual(2, len(self.state()["items"]))
        self.assertEqual((9, 1), self.fixture.balance())
        with read_connection(self.path) as conn:
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_kill_before_plan_commit_leaves_no_partial_batch(self):self.kill_receipt(True)

    def test_kill_after_plan_commit_keeps_exact_original_batch(self):self.kill_receipt(False)
