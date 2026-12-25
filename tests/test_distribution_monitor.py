"""Monitoring must be read-only, bounded, redacted and MAIN administrator only."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from flask import Flask

from src.db.distribution import migrate, transaction
from src.routes.agent_routes import init_distribution
from src.services.distribution_monitor_service import inspect_operations
from src.services import distribution_admin_service as admin
from src.utils.worker_health import WorkerHealth

ROOT = Path(__file__).resolve().parents[1]


class MonitorTests(unittest.TestCase):
    def setUp(self):
        # A unit fixture must not assume its developer's physical disk is healthy.
        # The low-storage test overrides this sample and keeps the real threshold.
        disk = patch("src.services.distribution_monitor_service.shutil.disk_usage",
                     return_value=SimpleNamespace(free=32*1024**3,total=128*1024**3))
        disk.start()
        self.addCleanup(disk.stop)
        folder = tempfile.TemporaryDirectory(prefix="pan-monitor-")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.database = self.folder / "test.db"
        with closing(sqlite3.connect(self.database)) as conn:
            conn.executescript((ROOT/"schema_sqlite.sql").read_text(encoding="utf-8"))
        migrate(self.database, "main.test")
        self.settings = {"DISTRIBUTION_ENABLED": "true", "DISTRIBUTION_WORKER_HEALTH_DIR":str(self.folder/"health")}

    def test_loop_healthy_does_not_imply_release_approval_and_never_changes_db(self):
        before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        with WorkerHealth("delivery", directory=self.settings["DISTRIBUTION_WORKER_HEALTH_DIR"], clock=lambda: 1000) as health:
            health.pulse("idle")
            with patch("src.utils.sqlite_runtime.wal_reset_fixed", return_value=True):
                report = inspect_operations(self.database, self.settings, now=1000)
            self.assertEqual("ok", report["status"], report)
            self.assertFalse(report["release_approved"])
            self.assertEqual(7,len(report["workers"]))
            self.assertEqual(0,report["metrics"]["transfer_queue"]["count"])
        self.assertEqual(before, hashlib.sha256(self.database.read_bytes()).hexdigest())

    def test_enabled_missing_stale_and_failed_worker_block_operational_health(self):
        for settings in (self.settings,{**self.settings,"DISTRIBUTION_REPORT_EXPORT_ENABLED":"true"}):
            report=inspect_operations(self.database,settings,now=1000)
            self.assertEqual("critical",report["status"])
            roles={a.get("role") for a in report["alerts"] if a["code"]=="WORKER_UNHEALTHY"}
            self.assertIn("delivery",roles)
            if settings.get("DISTRIBUTION_REPORT_EXPORT_ENABLED"):self.assertIn("reports",roles)
        with WorkerHealth("delivery",directory=self.settings["DISTRIBUTION_WORKER_HEALTH_DIR"],clock=lambda:1000) as health:
            health.pulse("idle")
            report=inspect_operations(self.database,self.settings,now=1031)
            self.assertEqual("stale",report["workers"][0]["status"])

    def test_live_heartbeat_written_after_snapshot_start_is_healthy_without_accepting_future_clocks(self):
        with WorkerHealth("delivery", directory=self.settings["DISTRIBUTION_WORKER_HEALTH_DIR"], clock=lambda: 1001) as health:
            health.pulse("idle")
            with patch("src.utils.sqlite_runtime.wal_reset_fixed", return_value=True):
                with patch("src.services.distribution_monitor_service.time.time", side_effect=[1000]+[1001]*10):
                    report = inspect_operations(self.database, self.settings)
                self.assertEqual(1000, report["as_of"])
                self.assertEqual("ok", report["status"], report)
                self.assertEqual(0, report["workers"][0]["age_seconds"])
                # An explicit historical observation and a genuinely future
                # receipt remain invalid, rather than allowing clock skew.
                historical = inspect_operations(self.database, self.settings, now=1000)
                with patch("src.services.distribution_monitor_service.time.time", return_value=1000):
                    future = inspect_operations(self.database, self.settings)
            self.assertEqual("critical", historical["status"])
            self.assertEqual("critical", future["status"])

    def test_unknown_or_malformed_switches_cannot_silently_report_all_workers_disabled(self):
        for settings in ({},{"DISTRIBUTION_ENABLED":"TRUE"},{"DISTRIBUTION_ENABLED":0},
                         {"DISTRIBUTION_ENABLED":"false","DISTRIBUTION_REPORT_EXPORT_ENABLED":"yes"}):
            report=inspect_operations(self.database,settings,now=1000)
            self.assertEqual("critical",report["status"])
            self.assertIn("MONITOR_CONFIGURATION_MISSING",{a["code"] for a in report["alerts"]})

    def test_outbox_age_and_quarantine_are_separate_without_leaking_payload(self):
        with transaction(self.database) as conn:
            for event in ("pending","quarantined"):
                conn.execute("INSERT INTO distribution_outbox(id,tenant_id,event_type,aggregate_id,payload,created_at) VALUES(?,'MAIN','test.event',?,? ,1000)",
                             (event,event,'{"secret":"private-cookie-source-url"}'))
            conn.execute("INSERT INTO distribution_outbox_failures(event_id,error_code,next_attempt_at,quarantined) VALUES('quarantined','PRIVATE_DIAGNOSTIC',0,1)")
        report=inspect_operations(self.database,{},now=1400)
        self.assertEqual({"count":1,"oldest_age_seconds":400},report["metrics"]["outbox_pending"])
        self.assertEqual(1,report["metrics"]["outbox_quarantined"]["count"])
        codes={a["code"] for a in report["alerts"]}
        self.assertTrue({"OUTBOX_AGED","OUTBOX_QUARANTINED"}<=codes)
        text=json.dumps(report)
        for private in ("private-cookie","PRIVATE_DIAGNOSTIC",str(self.database),"source_url","payload"):
            self.assertNotIn(private,text)

    def test_export_queue_and_abandoned_lease_are_observed_without_restarting(self):
        with transaction(self.database) as conn:
            for name,status,lease in (("queued","queued",None),("expired","running",1100)):
                conn.execute("""INSERT INTO report_export_jobs(id,creator_kind,creator_id,dataset,options,request_key,request_digest,status,
                    snapshot_sequence,lease_token,lease_until,created_at,updated_at) VALUES(?,'admin','review','actions','{}',?,?,?,0,?,?,1000,1000)""",
                    (name,name,name,status,"test-lease" if lease else None,lease))
        before=hashlib.sha256(self.database.read_bytes()).hexdigest()
        report=inspect_operations(self.database,{},now=1200)
        self.assertEqual(1,report["metrics"]["export_queue"]["count"])
        self.assertEqual(1,report["metrics"]["export_expired_leases"]["count"])
        self.assertEqual(before,hashlib.sha256(self.database.read_bytes()).hexdigest())

    def test_missing_wrong_schema_and_unreadable_db_are_redacted_and_not_created(self):
        missing=self.folder/"absent.db"
        result=inspect_operations(missing,{},now=1000)
        self.assertEqual("unavailable",result["status"])
        self.assertFalse(missing.exists())
        with transaction(self.database) as conn:
            conn.execute("DELETE FROM distribution_migrations WHERE version=13")
        self.assertEqual("unavailable",inspect_operations(self.database,{},now=1000)["status"])

    def test_progress_budget_interrupts_large_query_and_returns_no_partial_counts(self):
        with patch("src.services.distribution_monitor_service.time.monotonic",side_effect=[0]+[5]*200):
            result=inspect_operations(self.database,{},now=1000)
        self.assertEqual("unavailable",result["status"])
        self.assertEqual({},result["metrics"])

    def test_low_storage_and_unsafe_native_runtime_raise_critical_alerts(self):
        usage=SimpleNamespace(free=1024,total=1024*1024*1024)
        with patch("src.services.distribution_monitor_service.shutil.disk_usage",return_value=usage),patch("src.utils.sqlite_runtime.wal_reset_fixed",return_value=False):
            result=inspect_operations(self.database,{},now=1000)
        codes={a["code"] for a in result["alerts"]}
        self.assertTrue({"STORAGE_LOW","SQLITE_RUNTIME_UNSAFE"}<=codes)
        self.assertEqual("critical",result["status"])

    def test_monitoring_endpoint_requires_original_main_admin_and_is_not_public(self):
        import jwt
        def validate(token):
            if token!="valid-test-admin":raise jwt.InvalidTokenError()
            return {"sub":"review-admin"}
        app=Flask(__name__)
        app.config.update(TESTING=True,DISTRIBUTION_ENABLED=True,DISTRIBUTION_DB_PATH=str(self.database),
                          DISTRIBUTION_SECRET=secrets.token_hex(32),DISTRIBUTION_COOKIE_SECURE=False)
        init_distribution(app)
        client=app.test_client()
        with patch.dict(sys.modules,{"src.utils.auth_utils":SimpleNamespace(validate_jwt_token=validate)}):
            url="https://main.test"
            self.assertEqual(401,client.get("/admin/api/distribution/operations",base_url=url).status_code)
            client.set_cookie("token","valid-test-admin",domain="main.test")
            response=client.get("/admin/api/distribution/operations",base_url=url)
            self.assertEqual(200,response.status_code)
            self.assertIn("monitoring",response.json["data"])
            self.assertNotIn(str(self.database),response.text)

    def test_cli_blocks_implicit_dotenv_and_never_reads_configuration_secrets(self):
        env={**os.environ,"PYTHON_DOTENV_DISABLED":"1","DISTRIBUTION_ENABLED":"false","PYTHONIOENCODING":"utf-8"}
        result=subprocess.run([sys.executable,str(ROOT/"scripts/distribution_monitor.py"),"--database",str(self.database)],
                              cwd=self.folder,env=env,capture_output=True,text=True,encoding="utf-8",timeout=20)
        self.assertIn(result.returncode,(0,1,2))
        self.assertFalse(json.loads(result.stdout)["release_approved"])
        self.assertNotIn(str(self.database),result.stdout)


if __name__=="__main__":unittest.main()
