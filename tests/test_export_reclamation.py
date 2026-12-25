"""Due export artifacts must not wait behind an ever-growing audit history."""
from pathlib import Path
from contextlib import contextmanager, ExitStack
from concurrent.futures import ThreadPoolExecutor
import multiprocessing
import os
import sqlite3
import time
import unittest
from unittest.mock import patch

import test_report_exports as fixtures
from src.db.distribution import read_connection, transaction
from src.services import report_export_service as service


def _reclamation_child(database, phase, now, sending):
    os.environ.update(SQLITE_DB_PATH=database, DISTRIBUTION_DB_PATH=database,
                      PYTHON_DOTENV_DISABLED="1", WERKZEUG_RUN_MAIN="false", DISTRIBUTION_ENABLED="false")
    try:
        with ExitStack() as guards:
            guards.enter_context(patch("dotenv.load_dotenv"))
            guards.enter_context(patch("src.configs.logging_setup.setup_logging"))
            guards.enter_context(patch("src.services.scheduler_service.start_scheduler"))
            import requests
            guards.enter_context(patch("requests.sessions.Session.request", side_effect=requests.ConnectionError("Isolated reclamation")))
            guards.enter_context(patch("curl_cffi.requests.Session.request", side_effect=requests.ConnectionError("Isolated reclamation")))
            original, unlink = service._reclaim_artifacts, Path.unlink
            def checkpoint():
                sending.send({"checkpoint":phase})
                time.sleep(60)
                raise RuntimeError("Parent did not stop owned test worker")
            def claimed(*args):
                checkpoint()
                return original(*args)
            def removed(file, *args, **kwargs):
                result = unlink(file, *args, **kwargs)
                checkpoint()
                return result
            if phase == "claimed":
                guards.enter_context(patch.object(service, "_reclaim_artifacts", side_effect=claimed))
            else:
                guards.enter_context(patch.object(Path, "unlink", new=removed))
            service.cleanup(database, now=now)
            sending.send({"unexpected_completion":True})
    except BaseException as exc:
        sending.send({"error_type":type(exc).__name__})
        raise SystemExit(2)
    finally:
        sending.close()


class ExportReclamationTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ReportExportTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path = self.fixture.path
        self.now = fixtures.NOW

    def test_new_expiry_does_not_wait_for_ten_thousand_historical_attempts(self):
        history = self.fixture.create()
        service.cancel("agent", self.fixture.user, history["id"], self.path, now=self.now)
        with transaction(self.path) as conn:
            conn.executemany("INSERT INTO report_export_attempts VALUES(?,?,?)",
                [(f"{i:032x}", history["id"], self.now-2*service.RETENTION) for i in range(1, 10001)])
        job = self.fixture.create()
        self.fixture.run_export()
        file = next(service._root(self.path).glob("*.csv"))
        os.utime(file, (self.now, self.now))
        before = self.fixture.money()
        self.assertEqual(1, service.cleanup(self.path, now=self.now+service.RETENTION))
        self.assertFalse(file.exists())
        self.fixture.error("EXPORT_EXPIRED", self.fixture.download, job, now=self.now+service.RETENTION)
        self.assertEqual(before, self.fixture.money())
        with read_connection(self.path) as conn:
            self.assertEqual(10001, conn.execute("SELECT count(*) FROM report_export_attempts").fetchone()[0])
            self.assertEqual(2, conn.execute("SELECT count(*) FROM report_export_jobs").fetchone()[0])

    def test_retry_of_busy_artifact_is_not_delayed_by_history_cursor(self):
        job = self.fixture.create()
        self.fixture.run_export()
        file = next(service._root(self.path).glob("*.csv"))
        os.utime(file, (self.now, self.now))
        with transaction(self.path) as conn:
            conn.executemany("INSERT INTO report_export_attempts VALUES(?,?,?)",
                [(f"{i:032x}", job["id"], self.now-2*service.RETENTION) for i in range(1, 10001)])
        due = self.now+service.RETENTION
        with patch.object(Path, "unlink", side_effect=PermissionError("Synthetic held download")):
            self.assertEqual(0, service.cleanup(self.path, now=due))
        self.assertTrue(file.exists())
        self.assertEqual(1, service.cleanup(self.path, now=due+60))
        self.assertFalse(file.exists())

    def queue(self):
        with read_connection(self.path) as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM report_export_reclamation ORDER BY token")]

    def ready_file(self):
        job = self.fixture.create()
        self.fixture.run_export()
        file = next(service._root(self.path).glob("*.csv"))
        os.utime(file, (self.now, self.now))
        return job, file

    def test_ready_deadline_replaces_provisional_attempt_deadline_atomically(self):
        job = self.fixture.create()
        before = self.fixture.money()
        claimed = service._claim(self.path, self.now)
        self.assertEqual(self.now+service.RETENTION+service.LEASE_SECONDS, self.queue()[0]["next_check_at"])
        service.run_one(self.path, clock=lambda:self.now+service.LEASE_SECONDS+1)
        rows = self.queue()
        self.assertEqual(2, len(rows))
        with read_connection(self.path) as conn:
            current = conn.execute("SELECT * FROM report_export_jobs WHERE id=?", (job["id"],)).fetchone()
        by_token = {row["token"]:row for row in rows}
        self.assertEqual(current["expires_at"], by_token[current["lease_token"]]["next_check_at"])
        self.assertEqual(self.now+service.RETENTION+service.LEASE_SECONDS,
                         by_token[claimed["lease_token"]]["next_check_at"])
        self.assertEqual(before, self.fixture.money())

    def test_missing_artifacts_retire_only_queue_and_historical_sweep_catches_late_file(self):
        job, file = self.ready_file()
        due = self.now+service.RETENTION
        with read_connection(self.path) as conn:
            before = {table:[tuple(row) for row in conn.execute("SELECT * FROM "+table+" ORDER BY rowid")]
                      for table in ("report_export_jobs", "report_export_attempts", "distribution_audit")}
        self.assertEqual(1, service.cleanup(self.path, now=due))
        self.assertEqual([], self.queue())
        # Simulate a previously paused process writing after its original attempt
        # was swept. This is not a download or permission to publish the result.
        file.write_bytes(b"late synthetic artifact")
        os.utime(file, (due, due))
        self.assertEqual(0, service.cleanup(self.path, now=due+1))
        self.assertTrue(file.exists())
        self.assertEqual(due+service.RETENTION, self.queue()[0]["next_check_at"])
        self.assertEqual(1, service.cleanup(self.path, now=due+service.RETENTION))
        self.assertEqual([], self.queue())
        self.fixture.error("EXPORT_EXPIRED", self.fixture.download, job, now=due+service.RETENTION)
        with read_connection(self.path) as conn:
            for table, rows in before.items():
                self.assertEqual(rows, [tuple(row) for row in conn.execute("SELECT * FROM "+table+" ORDER BY rowid")])

    def test_other_claim_cannot_be_acknowledged_by_stale_cleanup(self):
        _, file = self.ready_file()
        original = service._reclaim_artifacts
        def changed(folder, attempt, now):
            result = original(folder, attempt, now)
            with transaction(self.path) as conn:
                conn.execute("UPDATE report_export_reclamation SET claim_token=?,next_check_at=? WHERE token=?",
                             ("f"*32, now+60, attempt["token"]))
            return result
        due = self.now+service.RETENTION
        with patch.object(service, "_reclaim_artifacts", side_effect=changed):
            self.assertEqual(1, service.cleanup(self.path, now=due))
        self.assertFalse(file.exists())
        self.assertEqual("f"*32, self.queue()[0]["claim_token"])
        self.assertEqual(0, service.cleanup(self.path, now=due+60))
        self.assertEqual([], self.queue())

    def test_young_fractional_mtime_and_live_attempt_keep_their_protection(self):
        job, file = self.ready_file()
        os.utime(file, (self.now+60.5, self.now+60.5))
        due = self.now+service.RETENTION
        self.assertEqual(0, service.cleanup(self.path, now=due))
        self.assertEqual(due+61, self.queue()[0]["next_check_at"])
        self.fixture.error("EXPORT_EXPIRED", self.fixture.download, job, now=due)
        self.assertEqual(0, service.cleanup(self.path, now=due+60))
        self.assertEqual(1, service.cleanup(self.path, now=due+61))
        running = self.fixture.create()
        claimed = service._claim(self.path, self.now)
        part = service._artifact(file.parent, running["id"], claimed["lease_token"], "part")
        part.write_bytes(b"live synthetic attempt")
        os.utime(part, (self.now, self.now))
        with transaction(self.path) as conn:
            conn.execute("UPDATE report_export_jobs SET lease_until=? WHERE id=?", (due+service.LEASE_SECONDS+10, running["id"]))
        self.assertEqual(0, service.cleanup(self.path, now=due+service.LEASE_SECONDS))
        self.assertTrue(part.exists())
        self.assertEqual(due+service.LEASE_SECONDS+10, self.queue()[0]["next_check_at"])

    def test_batch_bound_and_backlog_progress_preserve_all_attempt_history(self):
        history = self.fixture.create()
        service.cancel("agent", self.fixture.user, history["id"], self.path, now=self.now)
        due = self.now+service.RETENTION
        with transaction(self.path) as conn:
            tokens = [f"{i:032x}" for i in range(1, 202)]
            conn.executemany("INSERT INTO report_export_attempts VALUES(?,?,?)",
                             [(token, history["id"], self.now-2*service.RETENTION) for token in tokens])
            conn.executemany("INSERT INTO report_export_reclamation(token,next_check_at) VALUES(?,?)",
                             [(token, due-1) for token in tokens])
        _, file = self.ready_file()
        original = service._reclaim_artifacts
        counts = []
        for index in range(3):
            with patch.object(service, "_reclaim_artifacts", wraps=original) as observed:
                counts.append(service.cleanup(self.path, now=due+index*60))
                self.assertLessEqual(observed.call_count, 2*service.RECLAIM_BATCH)
        self.assertEqual([0, 0, 1], counts)
        self.assertFalse(file.exists())
        self.assertEqual([], self.queue())
        with read_connection(self.path) as conn:
            self.assertEqual(202, conn.execute("SELECT count(*) FROM report_export_attempts").fetchone()[0])

    def test_twenty_thousand_future_attempts_do_not_require_a_linear_due_query(self):
        history = self.fixture.create()
        service.cancel("agent", self.fixture.user, history["id"], self.path, now=self.now)
        due = self.now+service.RETENTION
        with transaction(self.path) as conn:
            tokens = [f"{i:032x}" for i in range(1, 20001)]
            conn.executemany("INSERT INTO report_export_attempts VALUES(?,?,?)",
                             [(token, history["id"], self.now) for token in tokens])
            conn.executemany("INSERT INTO report_export_reclamation(token,next_check_at) VALUES(?,?)",
                             [(token, due+service.RETENTION) for token in tokens])
        _, file = self.ready_file()
        original = service.transaction
        instructions = [0]
        def progress():
            instructions[0] += 1000
            return int(instructions[0] > 25000)
        @contextmanager
        def bounded(path):
            with original(path) as conn:
                conn.set_progress_handler(progress, 1000)
                try:
                    yield conn
                finally:
                    conn.set_progress_handler(None, 0)
        with patch.object(service, "transaction", side_effect=bounded):
            self.assertEqual(1, service.cleanup(self.path, now=due))
        self.assertFalse(file.exists())
        self.assertLessEqual(instructions[0], 25000)

    def test_v15_backup_backfill_is_atomic_preserves_history_and_does_not_repopulate(self):
        from scripts.migrate_distribution import backup_database
        from src.db.distribution import migrate, require_initialized
        job, file = self.ready_file()
        with transaction(self.path) as conn:
            conn.execute("DROP TABLE report_export_reclamation")
            conn.execute("DELETE FROM distribution_migrations WHERE version=16")
            conn.execute("CREATE TABLE custom_export_guard(value TEXT)")
            conn.execute("INSERT INTO custom_export_guard VALUES('preserve')")
            before = {table:[tuple(row) for row in conn.execute("SELECT * FROM "+table+" ORDER BY rowid")]
                      for table in ("report_export_jobs", "report_export_attempts", "distribution_audit")}
        backup = Path(self.path).with_name("before-reclamation.db")
        backup_database(self.path, backup)
        self.fixture.error("DISTRIBUTION_NOT_INITIALIZED", require_initialized, self.path)
        migrate(self.path, "main.test")
        require_initialized(self.path)
        self.assertEqual(self.now+service.RETENTION, self.queue()[0]["next_check_at"])
        self.assertEqual(1, service.cleanup(self.path, now=self.now+service.RETENTION))
        self.assertFalse(file.exists())
        migrate(self.path, "main.test")
        self.assertEqual([], self.queue())
        with read_connection(self.path) as conn:
            self.assertEqual("preserve", conn.execute("SELECT value FROM custom_export_guard").fetchone()[0])
            for table, rows in before.items():
                self.assertEqual(rows, [tuple(row) for row in conn.execute("SELECT * FROM "+table+" ORDER BY rowid")])
        with read_connection(backup) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='report_export_reclamation'").fetchone())

    def test_failed_backfill_rolls_back_new_schema_and_version_marker(self):
        from src.db.distribution import migrate
        self.ready_file()
        with transaction(self.path) as conn:
            conn.execute("DROP TABLE report_export_reclamation")
            conn.execute("DELETE FROM distribution_migrations WHERE version=16")
            conn.execute("CREATE TABLE report_export_reclamation(token TEXT PRIMARY KEY,next_check_at INTEGER,claim_token TEXT)")
            conn.execute("CREATE TRIGGER synthetic_reclamation_failure BEFORE INSERT ON report_export_reclamation BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        with read_connection(self.path) as conn:
            before = list(conn.iterdump())
        self.assertRaises(sqlite3.IntegrityError, migrate, self.path, "main.test")
        with read_connection(self.path) as conn:
            self.assertEqual(before, list(conn.iterdump()))

    def test_filesystem_io_is_outside_write_lock_and_database_failure_keeps_retry(self):
        _, file = self.ready_file()
        original = service._reclaim_artifacts
        observed = []
        def inspect(folder, attempt, now):
            # A second writer is actually acquired while files are inspected.
            with transaction(self.path) as conn:
                observed.append(conn.execute("SELECT count(*) FROM point_journals").fetchone()[0])
            return original(folder, attempt, now)
        original_transaction, calls = service.transaction, [0]
        @contextmanager
        def failing(path):
            calls[0] += 1
            with original_transaction(path) as conn:
                if calls[0] == 2:
                    raise sqlite3.OperationalError("Synthetic acknowledgement failure")
                yield conn
        due = self.now+service.RETENTION
        with patch.object(service, "transaction", side_effect=failing), patch.object(service, "_reclaim_artifacts", side_effect=inspect):
            self.assertRaises(sqlite3.OperationalError, service.cleanup, self.path, now=due)
        self.assertEqual([1], observed)
        self.assertFalse(file.exists())
        self.assertEqual(due+service.RECLAIM_RETRY_SECONDS, self.queue()[0]["next_check_at"])
        self.assertIsNotNone(self.queue()[0]["claim_token"])
        self.assertEqual(0, service.cleanup(self.path, now=due+service.RECLAIM_RETRY_SECONDS))
        self.assertEqual([], self.queue())

    def test_queue_registration_failure_rolls_back_claim_before_any_file_is_created(self):
        job = self.fixture.create()
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER synthetic_queue_failure BEFORE INSERT ON report_export_reclamation BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        with patch.object(service.os, "open", side_effect=AssertionError("Must not start file write")):
            self.assertRaises(sqlite3.IntegrityError, self.fixture.run_export)
        self.assertEqual("queued", self.fixture.detail(job)["status"])
        with read_connection(self.path) as conn:
            self.assertEqual((0, None, None), tuple(conn.execute("SELECT attempts,lease_token,lease_until FROM report_export_jobs WHERE id=?", (job["id"],)).fetchone()))
            self.assertEqual(0, conn.execute("SELECT count(*) FROM report_export_attempts").fetchone()[0])
        self.assertEqual([], self.queue())

    def test_ready_queue_update_failure_never_publishes_a_download(self):
        job = self.fixture.create()
        with transaction(self.path) as conn:
            conn.execute("CREATE TRIGGER synthetic_ready_queue_failure BEFORE UPDATE ON report_export_reclamation BEGIN SELECT RAISE(ABORT,'synthetic'); END")
        self.assertTrue(self.fixture.run_export())
        self.assertEqual("failed", self.fixture.detail(job)["status"])
        self.fixture.error("EXPORT_NOT_READY", self.fixture.download, job)
        self.assertEqual(self.now+service.RETENTION+service.LEASE_SECONDS, self.queue()[0]["next_check_at"])
        with read_connection(self.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='report.export_ready'").fetchone()[0])
            self.assertIsNone(conn.execute("SELECT ready_at FROM report_export_jobs WHERE id=?", (job["id"],)).fetchone()[0])

    def test_four_concurrent_cleaners_remove_once_and_keep_other_live_artifacts(self):
        old, old_file = self.ready_file()
        live = self.fixture.create()
        due = self.now+service.RETENTION
        service.run_one(self.path, clock=lambda:due-60)
        before = self.fixture.money()
        with ThreadPoolExecutor(max_workers=4) as executor:
            counts = list(executor.map(lambda _:service.cleanup(self.path, now=due), range(4)))
        self.assertEqual(1, sum(counts))
        self.assertFalse(old_file.exists())
        self.fixture.error("EXPORT_EXPIRED", self.fixture.download, old, now=due)
        self.assertIn("available_delta", self.fixture.download(live, now=due))
        self.assertEqual(before, self.fixture.money())
        with read_connection(self.path) as conn:
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())


class ExportReclamationCrashTests(unittest.TestCase):
    def recover(self, phase):
        fixture = fixtures.ReportExportTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        history = fixture.create()
        service.cancel("agent", fixture.user, history["id"], fixture.path, now=fixtures.NOW)
        with transaction(fixture.path) as conn:
            conn.executemany("INSERT INTO report_export_attempts VALUES(?,?,?)",
                [(f"{i:032x}", history["id"], fixtures.NOW-2*service.RETENTION) for i in range(1, 1001)])
        job = fixture.create()
        fixture.run_export()
        file = next(service._root(fixture.path).glob("*.csv"))
        os.utime(file, (fixtures.NOW, fixtures.NOW))
        before = fixture.money()
        due = fixtures.NOW+service.RETENTION
        context = multiprocessing.get_context("spawn")
        receiving, sending = context.Pipe(duplex=False)
        process = context.Process(target=_reclamation_child, args=(fixture.path, phase, due, sending))
        process.start()
        sending.close()
        def stop():
            if process.is_alive():
                process.kill()
            process.join(15)
            receiving.close()
            process.close()
        self.addCleanup(stop)
        self.assertTrue(receiving.poll(30), "Reclamation checkpoint not reached")
        self.assertEqual({"checkpoint":phase}, receiving.recv())
        self.assertTrue(process.is_alive())
        self.assertEqual(phase == "claimed", file.exists())
        with read_connection(fixture.path) as conn:
            queued = conn.execute("SELECT * FROM report_export_reclamation").fetchone()
            self.assertEqual(due+service.RECLAIM_RETRY_SECONDS, queued["next_check_at"])
            self.assertIsNotNone(queued["claim_token"])
        process.kill()
        process.join(15)
        self.assertFalse(process.is_alive())
        self.assertNotEqual(0, process.exitcode)
        fixture.error("EXPORT_EXPIRED", fixture.download, job, now=due)
        self.assertEqual(int(phase == "claimed"), service.cleanup(fixture.path, now=due+service.RECLAIM_RETRY_SECONDS))
        self.assertFalse(file.exists())
        self.assertEqual(before, fixture.money())
        with read_connection(fixture.path) as conn:
            self.assertEqual(0, conn.execute("SELECT count(*) FROM report_export_reclamation").fetchone()[0])
            self.assertEqual(1001, conn.execute("SELECT count(*) FROM report_export_attempts").fetchone()[0])
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_kill_after_due_claim_before_file_removal(self):
        self.recover("claimed")

    def test_kill_after_file_removal_before_database_acknowledgement(self):
        self.recover("removed")
