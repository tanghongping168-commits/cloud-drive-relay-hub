"""Release checks fail closed, redact secrets and never initialize the app/DB."""
import base64
from contextlib import closing
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

from src.db.distribution import migrate,transaction
from src.services.distribution_preflight_service import inspect_release

ROOT=Path(__file__).resolve().parents[1]


class PreflightTests(unittest.TestCase):
    def setUp(self):
        native = patch("src.utils.sqlite_runtime.wal_reset_fixed", return_value=True)
        native.start()
        self.addCleanup(native.stop)
        self.directory=tempfile.TemporaryDirectory(prefix="pan-preflight-");self.addCleanup(self.directory.cleanup)
        self.path=str(Path(self.directory.name)/"test.db")
        with closing(sqlite3.connect(self.path)) as conn:
            conn.executescript((ROOT/"schema_sqlite.sql").read_text(encoding="utf-8"))
        migrate(self.path,"main.customer.net")
        self.config={"SECRET_KEY":secrets.token_hex(32),"DISTRIBUTION_SECRET":secrets.token_hex(32),
            "DISTRIBUTION_MANAGED_DOMAIN":"shops.customer.net","DISTRIBUTION_INGRESS_IPS":"8.8.8.8",
            "DISTRIBUTION_CREDENTIAL_KEYS":json.dumps({"v1":base64.b64encode(secrets.token_bytes(32)).decode()}),
            "DISTRIBUTION_CREDENTIAL_ACTIVE_KEY":"v1",
            "DISTRIBUTION_ENABLED":"true","DISTRIBUTION_SHOPS_READY":"true",
            "DISTRIBUTION_DOMAIN_WORKER_ENABLED":"true","DISTRIBUTION_NOTIFICATION_WORKER_ENABLED":"true",
            "DISTRIBUTION_ACCOUNT_MAINTENANCE_ENABLED":"true"}
        self.admin={"username":"operator","password_hash":generate_password_hash("isolated-pass-2026",method="pbkdf2:sha256:1000"),"is_default_password":False,"auth_version":secrets.token_hex(16)}
        self.set_admin(self.admin)

    def set_admin(self,value):
        with transaction(self.path) as conn:
            conn.execute("INSERT OR REPLACE INTO system_config(config_key,config_value) VALUES('admin_auth_config',?)",(json.dumps(value),))

    def report(self,**settings):
        return inspect_release(self.path,"main.customer.net",{**self.config,**settings},1000)

    def failed(self,report):
        return [c["check"] for c in report["checks"] if c["status"]=="FAIL"]

    def test_static_pass_never_claims_production_acceptance(self):
        report=self.report()
        self.assertTrue(report["static_ok"],report)
        self.assertFalse(report["release_approved"])
        self.assertTrue(all(g["status"]=="UNVERIFIED" for g in report["manual_gates"]))

    def test_missing_remote_receipt_table_fails_without_recreating_it(self):
        with transaction(self.path) as conn:
            conn.execute("DROP TABLE transfer_checkpoints")
        self.assertIn("transfer_checkpoint_schema",self.failed(self.report()))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertIsNone(conn.execute("SELECT name FROM sqlite_master WHERE name='transfer_checkpoints'").fetchone())

    def test_missing_remote_receipt_immutability_trigger_fails_without_repair(self):
        with transaction(self.path) as conn:
            conn.execute("DROP TRIGGER transfer_checkpoints_no_update")
        self.assertIn("transfer_checkpoint_schema",self.failed(self.report()))

    def test_missing_aliyun_immutability_guard_fails_without_implicit_repair(self):
        with transaction(self.path) as conn:
            conn.execute("DROP TRIGGER aliyun_receipts_no_replace")
        self.assertIn("aliyun_receipt_schema", self.failed(self.report()))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='aliyun_receipts_no_replace'").fetchone())

    def test_export_reclamation_missing_or_wrong_index_fails_without_repair(self):
        with transaction(self.path) as conn:
            conn.execute("DROP INDEX idx_report_reclamation_due")
            conn.execute("CREATE INDEX idx_report_reclamation_due ON report_export_reclamation(token)")
        self.assertIn("export_reclamation_schema", self.failed(self.report()))
        with transaction(self.path) as conn:
            conn.execute("DROP TABLE report_export_reclamation")
        self.assertIn("export_reclamation_schema", self.failed(self.report()))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='report_export_reclamation'").fetchone())

    def test_recovery_schema_and_switch_fail_closed_without_creating_or_fixing_data(self):
        self.assertIn("remote_recovery_switch",self.failed(self.report(DISTRIBUTION_REMOTE_RECOVERY_ENABLED="yes")))
        self.assertTrue(self.report(DISTRIBUTION_REMOTE_RECOVERY_ENABLED="false")["static_ok"])
        with transaction(self.path) as conn:
            conn.execute("DROP TABLE transfer_recovery_checks")
        self.assertIn("transfer_recovery_schema",self.failed(self.report()))

    def test_unpatched_sqlite_blocks_preflight_even_when_other_gates_pass(self):
        with patch("src.utils.sqlite_runtime.wal_reset_fixed", return_value=False):
            result = self.report()
        self.assertIn("sqlite_wal_reset_fix", self.failed(result))
        self.assertFalse(result["static_ok"])

    def test_export_flag_and_wal_are_checked_without_implicit_conversion(self):
        self.assertIn("report_export_wal",self.failed(self.report(DISTRIBUTION_REPORT_EXPORT_ENABLED="true")))
        self.assertIn("report_export_wal",self.failed(self.report(DISTRIBUTION_REPORT_EXPORT_ENABLED="yes")))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual("delete",conn.execute("PRAGMA journal_mode").fetchone()[0])
            conn.execute("PRAGMA journal_mode=WAL")
        self.assertTrue(self.report(DISTRIBUTION_REPORT_EXPORT_ENABLED="true")["static_ok"])

    def test_no_network_no_app_import_no_data_changes(self):
        before=hashlib.sha256(Path(self.path).read_bytes()).hexdigest()
        with patch("socket.create_connection",side_effect=AssertionError("network forbidden")):
            self.assertTrue(self.report()["static_ok"])
        self.assertEqual(before,hashlib.sha256(Path(self.path).read_bytes()).hexdigest())

    def test_missing_db_not_created_and_schema_not_migrated(self):
        absent=Path(self.directory.name)/"absent.db"
        report=inspect_release(absent,"main.customer.net",self.config)
        self.assertFalse(report["static_ok"]);self.assertFalse(absent.exists())
        with transaction(self.path) as conn:
            conn.execute("DELETE FROM distribution_migrations WHERE version=4")
        self.assertIn("schema_current",self.failed(self.report()))

    def test_unknown_private_local_main_domain_rejected(self):
        for host in ("127.0.0.1","localhost","main.test","other.customer.net"):
            self.assertIn("main_public_domain",self.failed(inspect_release(self.path,host,self.config,1000)))
        self.assertIn("ingress_policy",self.failed(self.report(DISTRIBUTION_INGRESS_IPS="127.0.0.1")))

    def test_non_unicast_or_scoped_ingress_cannot_pass_preflight(self):
        for address in ("224.0.0.1", "ff02::1", "::ffff:8.8.8.8", "fec0::1", "2606:4700:4700::1111%eth0", "192.88.99.2"):
            with self.subTest(address=address):
                self.assertIn("ingress_policy", self.failed(self.report(DISTRIBUTION_INGRESS_IPS=address)))

    def test_secrets_secure_cookie_debug_and_reset_gate(self):
        report=self.report(SECRET_KEY="pan-relay-secret-key-default",DISTRIBUTION_COOKIE_SECURE="false",FLASK_DEBUG="1",ADMIN_RESET_PASSWORD="REDACT-ME")
        self.assertTrue({"jwt_secret","secure_cookies","debug_disabled","reset_password_disabled"}<=set(self.failed(report)))
        self.assertNotIn("REDACT-ME",json.dumps(report))
        self.assertIn("distribution_secret",self.failed(self.report(DISTRIBUTION_SECRET=self.config["SECRET_KEY"])))

    def test_admin_malformed_plaintext_or_default_not_accepted(self):
        for value in (["bad"],{"password_hash":"plaintext"},{**self.admin,"is_default_password":True},
                      {**self.admin,"password_hash":generate_password_hash("admin123",method="pbkdf2:sha256:1000")}):
            self.set_admin(value)
            self.assertIn("admin_initialized_nondefault",self.failed(self.report()))

    def test_keyring_and_limits_and_worker_flags(self):
        report=self.report(DISTRIBUTION_CREDENTIAL_KEYS="invalid-secret",DISTRIBUTION_RUNNING_GLOBAL="0",DISTRIBUTION_DOMAIN_WORKER_ENABLED="false")
        self.assertTrue({"agent_credentials_authenticated","capacity_limits","distribution_domain_worker_enabled"}<=set(self.failed(report)))
        self.assertNotIn("invalid-secret",json.dumps(report))

    def test_closed_shops_and_cleanup_approval_fail_closed(self):
        report=self.report(DISTRIBUTION_ENABLED="false",DISTRIBUTION_SHOPS_READY="false")
        self.assertTrue({"distribution_enabled","distribution_shops_ready"}<=set(self.failed(report)))
        for settings in ({"DISTRIBUTION_CLEANUP_ENABLED":"true"},
                         {"DISTRIBUTION_CLEANUP_ENABLED":"true","DISTRIBUTION_CLEANUP_APPROVED_CLOUDS":"百度网盘"},
                         {"DISTRIBUTION_CLEANUP_ENABLED":"false","DISTRIBUTION_CLEANUP_APPROVED_CLOUDS":"夸克网盘"},
                         {"DISTRIBUTION_CLEANUP_ENABLED":"yes"}):
            self.assertIn("cleanup_explicit_policy",self.failed(self.report(**settings)))
        approved=self.report(DISTRIBUTION_CLEANUP_ENABLED="true",DISTRIBUTION_CLEANUP_APPROVED_CLOUDS="夸克网盘")
        self.assertTrue(approved["static_ok"],approved)
        self.assertFalse(approved["release_approved"])
        self.assertIn({"check":"cleanup_compensation_acceptance","status":"UNVERIFIED"},approved["manual_gates"])

    def test_unverified_active_managed_domain_blocks_static_acceptance(self):
        from src.services.tenant_service import register_agent
        with patch("src.services.tenant_service.generate_password_hash",return_value="unused"):
            register_agent("preflight.agent","isolated-password-2026",secrets.token_hex(16),"shops.customer.net","s"*50,True,self.path)
        self.assertIn("active_domain_proofs",self.failed(self.report()))

    def test_corrupt_runtime_policy_is_not_a_static_pass(self):
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO system_config(config_key,config_value) VALUES('distribution_runtime_policy','private-bad-policy')")
        result=self.report()
        self.assertIn("runtime_policy_valid",self.failed(result))
        self.assertNotIn("private-bad-policy",json.dumps(result))

    def test_cli_has_no_implicit_dotenv_and_never_prints_input_secret(self):
        env={"PATH":str(Path(sys.executable).parent),"SYSTEMROOT":__import__("os").environ.get("SYSTEMROOT","C:\\Windows"),"SECRET_KEY":"DO-NOT-PRINT-THIS","PYTHONIOENCODING":"utf-8"}
        # Keep the reviewed interpreter's native-library path in minimal Linux images.
        # All application configuration remains explicitly isolated from the parent.
        if sys.platform == "linux" and __import__("os").environ.get("LD_LIBRARY_PATH"):
            env["LD_LIBRARY_PATH"] = __import__("os").environ["LD_LIBRARY_PATH"]
        result=subprocess.run([sys.executable,str(ROOT/"scripts/distribution_preflight.py"),"--database",self.path,"--main-host","main.customer.net"],env=env,capture_output=True,text=True,encoding="utf-8",timeout=30,cwd=self.directory.name)
        self.assertEqual(2,result.returncode,result.stderr)
        report=json.loads(result.stdout)
        self.assertFalse(report["static_ok"])
        self.assertNotIn("DO-NOT-PRINT-THIS",result.stdout+result.stderr)

    def test_corrupt_runtime_capacity_fails_without_exposing_value(self):
        with transaction(self.path) as conn:
            conn.execute("INSERT INTO system_config(config_key,config_value) VALUES('distribution_capacity_policy','private-invalid-capacity')")
        report = self.report()
        self.assertIn("runtime_capacity_valid",self.failed(report))
        self.assertNotIn("private-invalid-capacity",json.dumps(report))

    def test_shop_search_capacity_and_web_thread_headroom_fail_closed(self):
        for settings in ({"DISTRIBUTION_SHOP_SEARCH_WORKERS":"0"}, {"DISTRIBUTION_SHOP_SEARCH_WORKERS":"9"},
                         {"WEB_THREADS":"2"}, {"WEB_THREADS":"3"},
                         {"DISTRIBUTION_SHOP_SEARCH_WORKERS":"8", "WEB_THREADS":"9"}):
            self.assertIn("shop_search_capacity", self.failed(self.report(**settings)))
        self.assertTrue(self.report(DISTRIBUTION_SHOP_SEARCH_WORKERS="1", WEB_THREADS="3")["static_ok"])


if __name__=="__main__":
    unittest.main()
