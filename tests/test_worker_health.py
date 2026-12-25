"""Real loop receipts, exclusive process ownership, crash detection and privacy."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from src.utils.worker_health import WorkerHealth, inspect_worker

ROOT = Path(__file__).resolve().parents[1]


class WorkerHealthTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="pan-worker-health-")
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name) / "health"

    def test_disabled_worker_does_not_create_anything_or_read_configuration(self):
        with patch.dict(os.environ, {"DISTRIBUTION_WORKER_HEALTH_DIR": ""}):
            with patch("pathlib.Path.mkdir", side_effect=AssertionError("no filesystem work")):
                with WorkerHealth("delivery") as worker:
                    worker.pulse("busy")
                    worker.pulse("idle")
        self.assertFalse(self.folder.exists())

    def test_idle_busy_failure_recovery_and_stop_are_distinguished(self):
        clock = [1000]
        with WorkerHealth("delivery", directory=str(self.folder), clock=lambda: clock[0]) as worker:
            self.assertEqual("starting", inspect_worker("delivery", self.folder, now=1000)["status"])
            worker.pulse("busy")
            self.assertTrue(inspect_worker("delivery", self.folder, now=1800)["healthy"])
            self.assertEqual("stale", inspect_worker("delivery", self.folder, now=1901)["status"])
            clock[0] = 1010
            worker.pulse("degraded")
            self.assertFalse(inspect_worker("delivery", self.folder, now=1010)["healthy"])
            clock[0] = 1020
            worker.pulse("idle")
            state = inspect_worker("delivery", self.folder, now=1020)
            self.assertTrue(state["healthy"])
            self.assertEqual((1020, 1), (state["last_ok_at"], state["failures"]))
            self.assertEqual("stale", inspect_worker("delivery", self.folder, now=1051)["status"])
        self.assertEqual("stopped", inspect_worker("delivery", self.folder, now=1020)["status"])

    def test_uncaught_failure_is_redacted_and_role_lock_is_released(self):
        with self.assertRaises(RuntimeError):
            with WorkerHealth("notifications", directory=str(self.folder), clock=lambda: 1000):
                raise RuntimeError("private-cookie-and-path")
        text = (self.folder / "notifications.json").read_text()
        self.assertNotIn("private-cookie", text)
        self.assertEqual("failed", inspect_worker("notifications", self.folder, now=1000)["status"])
        with WorkerHealth("notifications", directory=str(self.folder), clock=lambda: 1001):
            pass

    def test_duplicate_role_is_rejected_without_replacing_live_owner(self):
        with WorkerHealth("delivery", directory=str(self.folder), clock=lambda: 1000) as worker:
            worker.pulse("idle")
            before = (self.folder / "delivery.json").read_bytes()
            with self.assertRaises(RuntimeError):
                with WorkerHealth("delivery", directory=str(self.folder)):
                    self.fail("duplicate process admitted")
            self.assertEqual(before, (self.folder / "delivery.json").read_bytes())

    def test_io_failure_does_not_interrupt_business_and_cleans_only_own_temporary(self):
        with WorkerHealth("cleanup", directory=str(self.folder), clock=lambda: 1000) as worker:
            unrelated = self.folder / "unrelated.tmp"
            unrelated.write_text("keep")
            with patch("src.utils.worker_health.os.replace", side_effect=OSError("secret-storage-path")):
                worker.pulse("busy")
            self.assertEqual("keep", unrelated.read_text())
            self.assertEqual([unrelated], list(self.folder.glob("*.tmp")))
            worker.pulse("idle")
            self.assertTrue(inspect_worker("cleanup", self.folder, now=1000)["healthy"])

    def test_malformed_large_and_future_receipts_never_report_healthy(self):
        with WorkerHealth("reports", directory=str(self.folder), clock=lambda: 1000) as worker:
            worker.pulse("idle")
            path = self.folder / "reports.json"
            original = json.loads(path.read_text())
            for value in ("not-json", "x"*2049, json.dumps({**original, "updated_at": 1001}),
                          json.dumps({**original, "role": "delivery"}), json.dumps({**original, "extra": "credential"}),
                          json.dumps({**original, "pid": True})):
                path.write_text(value)
                result = inspect_worker("reports", self.folder, now=1000)
                self.assertFalse(result["healthy"])
                self.assertNotIn("credential", json.dumps(result))

    def test_missing_probe_does_not_create_directory_or_load_app_or_db(self):
        env = {**os.environ, "PYTHON_DOTENV_DISABLED": "1"}
        result = subprocess.run([sys.executable, str(ROOT/"scripts/check_worker_health.py"),
                                 "--role", "delivery", "--directory", str(self.folder)],
                                cwd=self.folder.parent, env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(1, result.returncode)
        self.assertFalse(json.loads(result.stdout)["healthy"])
        self.assertFalse(self.folder.exists())

    def test_real_process_kill_expires_receipt_then_restart_obtains_lock(self):
        # Poll a file, never a multiprocessing Event lock held by a killed child.
        code = """import sys,time
sys.path.insert(0,sys.argv[1])
from src.utils.worker_health import WorkerHealth
with WorkerHealth('delivery',directory=sys.argv[2]) as worker:
 worker.pulse('idle')
 print('ready',flush=True)
 time.sleep(30)
"""
        child = subprocess.Popen([sys.executable, "-I", "-c", code, str(ROOT), str(self.folder)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic()+10
            while not (self.folder/"delivery.json").exists() and child.poll() is None and time.monotonic()<deadline:
                time.sleep(.02)
            self.assertTrue((self.folder/"delivery.json").exists())
            child.kill()
            child.communicate(timeout=10)
            record = json.loads((self.folder/"delivery.json").read_text())
            self.assertEqual("stale", inspect_worker("delivery", self.folder, now=record["updated_at"]+901)["status"])
            with WorkerHealth("delivery", directory=str(self.folder)) as replacement:
                replacement.pulse("idle")
                self.assertTrue(inspect_worker("delivery", self.folder)["healthy"])
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=10)

    def test_all_polling_entrypoints_publish_failure_and_stop_without_new_work(self):
        import run_delivery_worker, run_agent_maintenance, run_domain_worker
        import run_notification_worker, run_agent_cleanup_worker, run_report_export_worker
        modules = {"delivery": run_delivery_worker, "maintenance": run_agent_maintenance,
                   "domains": run_domain_worker, "notifications": run_notification_worker,
                   "cleanup": run_agent_cleanup_worker, "reports": run_report_export_worker}
        targets = {"delivery":"src.services.transfer_worker_service.run_one",
                   "maintenance":"src.services.agent_maintenance_service.run_one",
                   "domains":"src.services.domain_lifecycle_service.run_one",
                   "notifications":"src.services.notification_service.publish_batch",
                   "cleanup":"src.services.agent_cleanup_service.run_one",
                   "reports":"src.services.report_export_service.run_one"}
        for role, module in modules.items():
            with self.subTest(role=role), ExitStack() as stack:
                handlers = {}
                stack.enter_context(patch.dict(os.environ, {"DISTRIBUTION_ENABLED":"true",
                    "DISTRIBUTION_ACCOUNT_MAINTENANCE_ENABLED":"true", "DISTRIBUTION_DOMAIN_WORKER_ENABLED":"true",
                    "DISTRIBUTION_NOTIFICATION_WORKER_ENABLED":"true", "DISTRIBUTION_CLEANUP_ENABLED":"true",
                    "DISTRIBUTION_REPORT_EXPORT_ENABLED":"true", "DISTRIBUTION_REMOTE_RECOVERY_ENABLED":"false",
                    "DISTRIBUTION_CLEANUP_APPROVED_CLOUDS":"夸克网盘", "DISTRIBUTION_WORKER_HEALTH_DIR":str(self.folder)}))
                stack.enter_context(patch.object(module.signal, "signal", side_effect=lambda kind, fn: handlers.update({kind:fn})))
                stack.enter_context(patch("dotenv.load_dotenv"))
                stack.enter_context(patch("src.db.distribution.require_initialized"))
                stack.enter_context(patch("src.utils.sqlite_runtime.require_wal_reset_fix"))
                stack.enter_context(patch("src.services.domain_lifecycle_service.DomainPolicy.configured", return_value=object()))
                stack.enter_context(patch("src.services.notification_service.sweep_alerts", return_value={}))
                stack.enter_context(patch.object(module.sys if hasattr(module,"sys") else sys, "argv", ["worker", "--database", "unused"]))
                def work(*args, **kwargs):
                    self.assertEqual("busy", inspect_worker(role,self.folder)["status"])
                    handlers[signal.SIGTERM](None,None)
                    raise RuntimeError("private-transport-error")
                job = stack.enter_context(patch(targets[role], side_effect=work))
                if role in {"domains","notifications"}:
                    with self.assertRaises(RuntimeError): module.main()
                    self.assertEqual("failed", inspect_worker(role,self.folder)["status"])
                else:
                    module.main()
                    self.assertEqual("stopped", inspect_worker(role,self.folder)["status"])
                    self.assertEqual(1, inspect_worker(role,self.folder)["failures"])
                self.assertEqual(1,job.call_count)


if __name__ == "__main__":
    unittest.main()
