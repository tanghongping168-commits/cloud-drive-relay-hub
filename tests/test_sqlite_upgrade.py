"""Cross-interpreter fixture upgrade; child imports stay behind disposable guards."""
from contextlib import ExitStack
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def seed_legacy(destination):
    destination = Path(destination).resolve()
    temporary = Path(tempfile.gettempdir()).resolve()
    if (destination.name != "legacy.sqlite" or destination.exists()
            or not destination.parent.name.startswith("pan-native-cross-")
            or destination.parent.parent != temporary):
        raise ValueError("Only a fresh owned temporary fixture is allowed")
    os.environ.update(SQLITE_DB_PATH=str(destination), DISTRIBUTION_DB_PATH=str(destination),
        WERKZEUG_RUN_MAIN="false", DISTRIBUTION_ENABLED="false", SECRET_KEY="isolated-native-upgrade-fixture-2026",
        ADMIN_USERNAME="isolated", ADMIN_PASSWORD="isolated-unused-credential", ADMIN_RESET_PASSWORD="", FORCE_RESET_PASSWORD="")
    sys.path.insert(0,str(ROOT))
    sys.path.insert(0,str(ROOT/"tests"))
    logging.disable(logging.CRITICAL)
    with ExitStack() as guards:
        guards.enter_context(patch("dotenv.load_dotenv"))
        guards.enter_context(patch("src.configs.logging_setup.setup_logging"))
        guards.enter_context(patch("src.services.scheduler_service.start_scheduler"))
        import requests
        guards.enter_context(patch("requests.sessions.Session.request",side_effect=requests.ConnectionError("Isolated native fixture")))
        guards.enter_context(patch("curl_cffi.requests.Session.request",side_effect=requests.ConnectionError("Isolated native fixture")))
        import test_distribution_deliveries as fixtures
        from src.db.distribution import transaction
        from src.services.delivery_audit_service import audit_deliveries
        from scripts.migrate_distribution import backup_database
        fixture = fixtures.DistributionDeliveryTests()
        fixture.setUp()
        try:
            fixture.register()
            succeeded = fixture.receive()
            with transaction(fixture.path) as conn:
                fixtures.registry.mark_resource_bad(conn,fixture.owner,fixture.row("deliveries",succeeded["delivery_id"])["resource_id"])
            pending = fixture.receive()
            assert fixture.balance() == (8,1)
            assert audit_deliveries(fixture.path)["ok"]
            backup_database(fixture.path,destination)
            return {"sqlite":sqlite3.sqlite_version,"owner":fixture.owner,
                    "succeeded":succeeded["delivery_id"],"pending":pending["delivery_id"]}
        finally:
            fixture.doCleanups()


class SqliteUpgradeTests(unittest.TestCase):
    def test_saved_distribution_state_survives_native_runtime_upgrade(self):
        from src.db.distribution import migrate, read_connection, require_initialized
        from src.db.wallets import wallet_summary
        from src.services.delivery_audit_service import audit_deliveries
        from scripts.migrate_distribution import backup_database
        legacy_python = os.environ.get("SQLITE_LEGACY_TEST_PYTHON",sys.executable)
        with tempfile.TemporaryDirectory(prefix="pan-native-cross-") as directory:
            source = Path(directory)/"legacy.sqlite"
            copy = Path(directory)/"working.sqlite"
            result = subprocess.run([legacy_python,"-B",str(Path(__file__).resolve()),"--seed",str(source)],
                                    capture_output=True,text=True,check=True,timeout=30,cwd=ROOT)
            evidence = json.loads(result.stdout)
            if os.environ.get("SQLITE_LEGACY_TEST_PYTHON"):
                self.assertEqual("3.50.4",evidence["sqlite"])
            original_hash = hashlib.sha256(source.read_bytes()).hexdigest()
            backup_database(source,copy)
            require_initialized(copy)
            with read_connection(copy) as conn:
                tables = ("tenants","agent_users","point_accounts","wallets","point_journals","point_entries",
                          "point_reservations","deliveries","transfer_jobs","resources","distribution_outbox")
                before = {table:[tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in tables}
                self.assertEqual("ok",conn.execute("PRAGMA integrity_check").fetchone()[0])
                self.assertEqual([],conn.execute("PRAGMA foreign_key_check").fetchall())
            wallet = wallet_summary(evidence["owner"],copy,now=1000)
            self.assertEqual((8,1),(wallet["available"],wallet["reserved"]))
            self.assertTrue(audit_deliveries(copy)["ok"])
            migrate(copy,"main.test")
            with read_connection(copy) as conn:
                after = {table:[tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")] for table in tables}
            self.assertEqual(before,after)
            self.assertEqual(original_hash,hashlib.sha256(source.read_bytes()).hexdigest())
            if os.environ.get("CHECK_OUTPUT_DIR"):
                report={"legacy_sqlite":evidence["sqlite"],"current_sqlite":sqlite3.sqlite_version,
                        "cross_version":evidence["sqlite"]!=sqlite3.sqlite_version,
                        "available":8,"reserved":1,"business_tables_unchanged":True,"backup_unchanged":True}
                (Path(os.environ["CHECK_OUTPUT_DIR"])/"native-cross-version.json").write_text(json.dumps(report,indent=2)+"\n",encoding="utf-8")


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--seed":
    print(json.dumps(seed_legacy(sys.argv[2])))
