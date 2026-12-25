"""Disposable export-reclamation scale probe. Never accepts a business DB path."""
import argparse
from contextlib import ExitStack
import hashlib
import json
import logging
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--history-size", type=int, default=1_000_000)
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    if not 1 <= args.history_size <= 1_000_000:
        parser.error("history-size must be between 1 and 1000000")
    destination = Path(args.output).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Reserve once before starting; never overwrite a prior successful/failed run.
    with destination.open("x", encoding="utf-8") as output:
        report = {"passed": False, "synthetic_only": True, "release_approved": False,
                  "history_size": args.history_size, "cases": {}}
        try:
            with tempfile.TemporaryDirectory(prefix="pan-export-scale-") as temporary, ExitStack() as guards:
                environment = {"PYTHON_DOTENV_DISABLED": "1", "PYTHONDONTWRITEBYTECODE": "1",
                    "SQLITE_DB_PATH": str(Path(temporary)/"unused.db"), "DISTRIBUTION_ENABLED": "false",
                    "WERKZEUG_RUN_MAIN": "false", "SECRET_KEY": "synthetic-export-scale-"+"s"*40,
                    "ADMIN_USERNAME": "admin", "ADMIN_PASSWORD": "admin123", "ADMIN_RESET_PASSWORD": "",
                    "FORCE_RESET_PASSWORD": ""}
                guards.enter_context(patch.dict(os.environ, environment))
                logging.disable(logging.CRITICAL)
                sys.path[:0] = [str(ROOT), str(ROOT/"tests")]
                guards.enter_context(patch("dotenv.load_dotenv", return_value=False))
                guards.enter_context(patch("src.configs.logging_setup.setup_logging"))
                guards.enter_context(patch("src.services.scheduler_service.start_scheduler"))
                import requests
                guards.enter_context(patch("requests.sessions.Session.request", side_effect=requests.ConnectionError("Synthetic scale probe")))
                guards.enter_context(patch("curl_cffi.requests.Session.request", side_effect=requests.ConnectionError("Synthetic scale probe")))
                import sqlite3
                import test_report_exports as fixtures
                from src.db.distribution import migrate, read_connection, transaction
                from src.services import report_export_service as service
                from scripts.migrate_distribution import backup_database
                from src.utils.sqlite_runtime import require_wal_reset_fix
                require_wal_reset_fix()
                fixture = fixtures.ReportExportTests()
                try:
                    fixture.setUp()
                    path, now = fixture.path, fixtures.NOW
                    before = fixture.money()
                    history = fixture.create()
                    service.cancel("agent", fixture.user, history["id"], path, now=now)
                    started = time.monotonic()
                    with transaction(path) as conn:
                        for start in range(1, args.history_size+1, 5000):
                            conn.executemany("INSERT INTO report_export_attempts VALUES(?,?,?)",
                                [(f"{i:032x}", history["id"], now-2*service.RETENTION)
                                 for i in range(start, min(start+5000, args.history_size+1))])
                    report["history_insert_seconds"] = time.monotonic()-started
                    unknown = service._root(path, create_directory=True)/"unregistered.csv"
                    unknown.write_bytes(b"must preserve unknown file")

                    def attempt_digest():
                        digest = hashlib.sha256()
                        with read_connection(path) as conn:
                            for row in conn.execute("SELECT token,job_id,started_at FROM report_export_attempts ORDER BY rowid"):
                                digest.update(json.dumps(tuple(row), separators=(",", ":")).encode())
                        return digest.hexdigest()

                    def probe(name):
                        job = fixture.create()
                        fixture.run_export()
                        published = fixture.detail(job)
                        if published["status"] != "ready":
                            report["generation_failure"] = {"case": name, "status": published["status"],
                                "error_code": published["error_code"],
                                "free_bytes": shutil.disk_usage(service._root(path)).free,
                                "required_free_bytes": service.MAX_BYTES+service.DISK_RESERVE}
                        fixture.assertEqual("ready", published["status"], published["error_code"])
                        with read_connection(path) as conn:
                            token = conn.execute("SELECT lease_token FROM report_export_jobs WHERE id=?", (job["id"],)).fetchone()[0]
                        file = service._artifact(unknown.parent, job["id"], token, "csv")
                        os.utime(file, (now, now))
                        instructions = [0]
                        original = service.transaction
                        from contextlib import contextmanager
                        @contextmanager
                        def bounded(database):
                            with original(database) as conn:
                                def progress():
                                    instructions[0] += 1000
                                    return int(instructions[0] > 25000)
                                conn.set_progress_handler(progress, 1000)
                                try:
                                    yield conn
                                finally:
                                    conn.set_progress_handler(None, 0)
                        started = time.monotonic()
                        with patch.object(service, "transaction", side_effect=bounded):
                            removed = service.cleanup(path, now=now+service.RETENTION)
                        fixture.assertEqual(1, removed)
                        fixture.assertFalse(file.exists())
                        fixture.assertTrue(unknown.exists())
                        fixture.error("EXPORT_EXPIRED", fixture.download, job, now=now+service.RETENTION)
                        report["cases"][name] = {"seconds": time.monotonic()-started,
                            "sqlite_instructions_rounded": instructions[0], "removed": removed,
                            "expired_download_denied": True, "unknown_file_preserved": True}

                    probe("retained_history")
                    with transaction(path) as conn:
                        conn.execute("""INSERT INTO report_export_reclamation(token,next_check_at)
                            SELECT token,? FROM report_export_attempts WHERE job_id=?""",
                                     (now+2*service.RETENTION, history["id"]))
                    probe("future_queue")
                    old_digest = attempt_digest()
                    with transaction(path) as conn:
                        conn.execute("DROP TABLE report_export_reclamation")
                        conn.execute("DELETE FROM distribution_migrations WHERE version=16")
                    backup = Path(path).with_name("v15-backup.db")
                    backup_database(path, backup)
                    started = time.monotonic()
                    migrate(path, "main.test")
                    report["migration_seconds"] = time.monotonic()-started
                    fixture.assertEqual(old_digest, attempt_digest())
                    fixture.assertEqual(before, fixture.money())
                    with read_connection(path) as conn:
                        fixture.assertEqual(args.history_size+2, conn.execute("SELECT count(*) FROM report_export_attempts").fetchone()[0])
                        fixture.assertEqual(args.history_size+2, conn.execute("SELECT count(*) FROM report_export_reclamation").fetchone()[0])
                        fixture.assertEqual("ok", conn.execute("PRAGMA integrity_check").fetchone()[0])
                        fixture.assertEqual([], conn.execute("PRAGMA foreign_key_check").fetchall())
                    with read_connection(backup) as conn:
                        fixture.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='report_export_reclamation'").fetchone())
                    report.update(passed=True, sqlite=sqlite3.sqlite_version, python=sys.version.split()[0],
                        platform=sys.platform, database_bytes=Path(path).stat().st_size,
                        backup_bytes=backup.stat().st_size, audit_attempt_digest=old_digest,
                        audit_preserved=True, business_rows_unchanged=True)
                finally:
                    fixture.doCleanups()
        except BaseException as error:
            report["error_type"] = type(error).__name__
            raise
        finally:
            output.write(json.dumps(report, indent=2)+"\n")
    print(json.dumps({"passed": report["passed"], "release_approved": False, "report": str(destination)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
