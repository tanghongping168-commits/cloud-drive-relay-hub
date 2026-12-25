"""Kill only owned spawned workers; private CSV attempts are never financial replay."""
from contextlib import ExitStack
import multiprocessing
import os
import time
import unittest
from unittest.mock import patch


def _export_child(database, phase, now, pipe):
    os.environ.update(SQLITE_DB_PATH=database, DISTRIBUTION_DB_PATH=database,
                      WERKZEUG_RUN_MAIN="false", DISTRIBUTION_ENABLED="false")
    try:
        with ExitStack() as guards:
            guards.enter_context(patch("dotenv.load_dotenv"))
            guards.enter_context(patch("src.configs.logging_setup.setup_logging"))
            guards.enter_context(patch("src.services.scheduler_service.start_scheduler"))
            import requests
            guards.enter_context(patch("requests.sessions.Session.request", side_effect=requests.ConnectionError("Isolated export test")))
            guards.enter_context(patch("curl_cffi.requests.Session.request", side_effect=requests.ConnectionError("Isolated export test")))
            from src.services import report_export_service as service
            from src.services import distribution_report_service as reports
            replace, write = service.os.replace, reports.write_csv_rows
            def checkpoint():
                pipe.send({"checkpoint":phase})
                time.sleep(60)
                raise RuntimeError("Parent did not terminate export worker")
            def renamed(*args):
                replace(*args)
                checkpoint()
            def written(*args):
                write(*args)
                checkpoint()
            if phase == "renamed": guards.enter_context(patch.object(service.os, "replace", side_effect=renamed))
            else: guards.enter_context(patch.object(reports, "write_csv_rows", side_effect=written))
            service.run_one(database, clock=lambda:now)
            pipe.send({"unexpected_completion":True})
    except BaseException as exc:
        pipe.send({"error_type":type(exc).__name__})
        raise SystemExit(2)
    finally:
        pipe.close()


class ExportProcessCrashTests(unittest.TestCase):
    def setUp(self):
        import test_report_exports as fixtures
        self.fixture = fixtures.ReportExportTests("test_end_to_end_real_ledger_csv_creator_only_no_billing")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.now = fixtures.NOW

    def recover_after_kill(self, phase):
        from src.db.distribution import read_connection
        from src.services import report_export_service as service
        job = self.fixture.create()
        before = self.fixture.money()
        context = multiprocessing.get_context("spawn")
        receiving, sending = context.Pipe(duplex=False)
        process = context.Process(target=_export_child, args=(self.fixture.path,phase,self.now,sending))
        process.start()
        sending.close()
        def stop():
            if process.is_alive():
                process.kill()
            process.join(15)
            receiving.close()
            process.close()
        self.addCleanup(stop)
        self.assertTrue(receiving.poll(30), "Export checkpoint not reached")
        self.assertEqual({"checkpoint":phase}, receiving.recv())
        self.assertTrue(process.is_alive())
        self.assertEqual("running", self.fixture.detail(job)["status"])
        self.assertEqual(before, self.fixture.money())
        with read_connection(self.fixture.path) as conn:
            old = conn.execute("SELECT lease_token FROM report_export_jobs WHERE id=?", (job["id"],)).fetchone()[0]
        process.kill()
        process.join(15)
        self.assertFalse(process.is_alive())
        self.assertNotEqual(0, process.exitcode)
        self.fixture.error("EXPORT_NOT_READY", self.fixture.download, job)
        self.assertFalse(service.run_one(self.fixture.path, clock=lambda:self.now+1))
        self.assertTrue(service.run_one(self.fixture.path, clock=lambda:self.now+301))
        self.assertEqual("ready", self.fixture.detail(job, now=self.now+301)["status"])
        self.assertIn("available_delta", self.fixture.download(job, now=self.now+301))
        self.assertEqual(before, self.fixture.money())
        with read_connection(self.fixture.path) as conn:
            token, attempts = conn.execute("SELECT lease_token,attempts FROM report_export_jobs WHERE id=?", (job["id"],)).fetchone()
            self.assertNotEqual(old, token)
            self.assertEqual(2, attempts)
            self.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
            self.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())

    def test_kill_during_csv_write_never_downloads_partial_artifact(self):
        self.recover_after_kill("writing")

    def test_kill_after_atomic_rename_before_db_publish_reclaims_with_new_attempt(self):
        self.recover_after_kill("renamed")
