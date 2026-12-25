"""Persistent exports, private files, cancellation and real CSV projections."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
import time
import sys
import unittest
from unittest.mock import patch

from flask import Flask

import test_distribution_deliveries as fixtures
from src.db.distribution import DistributionError, migrate, read_connection, transaction
from src.services import report_export_service as service
from src.services import distribution_report_service as reports

NOW = int(time.time())
ADMIN = "admin:" + hashlib.sha256(b"export-admin").hexdigest()[:24]


class ReportExportTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.DistributionDeliveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path = self.fixture.path
        self.user, self.other = [row["id"] for row in self.fixture.users]
        with transaction(self.path) as conn:
            conn.execute("INSERT OR REPLACE INTO system_config(config_key,config_value) VALUES('admin_auth_config',?)",
                         (json.dumps({"username": "export-admin"}),))
        with service.read_connection(self.path) as conn:
            conn.execute("PRAGMA query_only=OFF")
            self.assertEqual("wal", conn.execute("PRAGMA journal_mode=WAL").fetchone()[0])

    def create(self, dataset="ledger", *, role="agent", creator=None, options=None, key=None, **kwargs):
        return service.create(role, creator or (ADMIN if role == "admin" else self.user), dataset, options or {},
                              key or secrets.token_hex(16), self.path, now=NOW, **kwargs)

    def run_export(self):
        return service.run_one(self.path, clock=lambda: NOW)

    def detail(self, job, *, role="agent", creator=None, now=NOW):
        return service.detail(role, creator or (ADMIN if role == "admin" else self.user), job["id"], self.path, now=now)

    def error(self, code, fn, *args, **kwargs):
        with self.assertRaises(DistributionError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)

    def download(self, job, *, role="agent", creator=None, now=NOW):
        stream, row = service.open_download(role, creator or (ADMIN if role == "admin" else self.user), job["id"], self.path, now=now)
        with stream:
            content = stream.read()
        self.assertEqual(hashlib.sha256(content).hexdigest(), row["artifact_digest"])
        self.assertEqual(len(content), row["byte_count"])
        return content.decode("utf-8-sig")

    def money(self):
        with read_connection(self.path) as conn:
            return {table: [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                    for table in ("point_accounts", "point_journals", "point_entries", "point_reservations",
                                  "wallets", "deliveries", "transfer_jobs", "resources", "cloud_accounts")}

    def test_end_to_end_real_ledger_csv_creator_only_no_billing(self):
        before = self.money()
        job = self.create()
        self.assertEqual("queued", job["status"])
        self.error("EXPORT_NOT_READY", self.download, job)
        self.assertTrue(self.run_export())
        ready = self.detail(job)
        self.assertEqual(("ready", 1, NOW+86400), (ready["status"], ready["rows"], ready["expires_at"]))
        rows = list(csv.DictReader(io.StringIO(self.download(job))))
        self.assertEqual("10", rows[0]["available_delta"])
        self.assertNotRegex(json.dumps(ready), "lease_token|request_key|request_digest|artifact_digest|source_url|credential")
        self.assertEqual(before, self.money())
        self.assertFalse(self.run_export())

    def test_idempotency_conflict_and_concurrent_replays(self):
        key = secrets.token_hex(16)
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lambda _: self.create(key=key), range(12)))
        self.assertEqual(1, len({r["id"] for r in results}))
        self.error("IDEMPOTENCY_CONFLICT", self.create, "deliveries", key=key)
        self.run_export()
        self.assertEqual("ready", self.create(key=key)["status"])
        with read_connection(self.path) as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM report_export_jobs").fetchone()[0])
            self.assertEqual(1, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='report.export_requested'").fetchone()[0])

    def test_owner_admin_and_dataset_scope_cannot_be_overridden(self):
        job = self.create()
        for role, creator in (("agent", self.other), ("admin", ADMIN)):
            self.error("NOT_FOUND", self.detail, job, role=role, creator=creator)
            self.error("NOT_FOUND", service.cancel, role, creator, job["id"], self.path)
            self.error("NOT_FOUND", self.download, job, role=role, creator=creator)
        self.error("FORBIDDEN", self.create, "actions")
        self.error("INVALID_ARGUMENT", self.create, tenant_id=self.fixture.other)
        self.error("INVALID_ARGUMENT", self.create, options={"tenant_id":self.fixture.other})
        self.error("INVALID_ARGUMENT", self.create, options={"before":1})
        self.error("INVALID_ARGUMENT", self.create, options={"snapshot":True})
        self.error("NOT_FOUND", self.create, role="admin", tenant_id="MAIN")

    def test_more_than_10000_rows_exported_without_truncation_or_formula_execution(self):
        with transaction(self.path) as conn:
            conn.executemany("""INSERT INTO distribution_admin_actions(actor,request_key,request_digest,action,target,reason,result,created_at)
                VALUES('admin:test',?,'digest','test','safe',?,'{}',1000)""",
                [(str(i), "=SUM(1,2)" if i == 10000 else f'row-{i},"quoted"') for i in range(10001)])
        job = self.create("actions", role="admin")
        self.run_export()
        rows = list(csv.DictReader(io.StringIO(self.download(job, role="admin"))))
        self.assertEqual(10001, len(rows))
        self.assertEqual("'=SUM(1,2)", rows[0]["reason"])
        self.assertEqual('row-0,"quoted"', rows[-1]["reason"])

    def test_enqueue_upper_bound_and_one_generation_snapshot(self):
        job = self.create()
        from src.db.wallets import credit_points
        credit_points(self.fixture.owner, 5, "after-enqueue", "test", path=self.path, now=NOW)
        self.run_export()
        rows = list(csv.DictReader(io.StringIO(self.download(job))))
        self.assertEqual(1, len(rows))
        self.assertEqual("10", rows[0]["available_delta"])

    def test_all_pages_use_one_read_snapshot_while_business_state_changes(self):
        self.fixture.receive()
        self.fixture.receive()
        job = self.create("deliveries")
        original = reports.write_csv_rows
        calls = []
        def write(writer, dataset, rows):
            original(writer, dataset, rows)
            calls.append(len(rows))
            if len(calls) == 1:
                from src.db import transfer_jobs as jobs
                task = jobs.claim_job(self.path, now=1001)
                jobs.mark_remote_started(task["id"], task["lease_token"], self.path, now=1001)
                jobs.mark_uncertain(task["id"], task["lease_token"], self.path, now=1001)
        with patch.object(service, "PAGE_SIZE", 1), patch.object(reports, "write_csv_rows", side_effect=write):
            self.run_export()
        rows = list(csv.DictReader(io.StringIO(self.download(job))))
        self.assertEqual(["pending", "pending"], [r["status"] for r in rows])
        with read_connection(self.path) as conn:
            self.assertEqual({"reconciliation"}, {r[0] for r in conn.execute("SELECT status FROM deliveries")})

    def test_revoked_creator_and_changed_scope_never_publish_download(self):
        job = self.create()
        with transaction(self.path) as conn:
            conn.execute("UPDATE agent_users SET status='disabled' WHERE id=?", (self.user,))
        self.run_export()
        with read_connection(self.path) as conn:
            row = conn.execute("SELECT status,error_code FROM report_export_jobs WHERE id=?", (job["id"],)).fetchone()
        self.assertEqual(("failed", "AUTH_REQUIRED"), tuple(row))
        self.error("AUTH_REQUIRED", self.download, job)

    def test_reader_does_not_hold_write_lock_and_cancellation_is_cooperative(self):
        job = self.create()
        original = reports._query
        captured = []
        def query(*args, **kwargs):
            if kwargs.get("frozen"):
                with transaction(self.path) as conn:
                    captured.append(conn.execute("SELECT count(*) FROM point_journals").fetchone()[0])
                service.cancel("agent", self.user, job["id"], self.path, now=NOW)
            return original(*args, **kwargs)
        with patch.object(reports, "_query", side_effect=query):
            self.run_export()
        self.assertEqual([1], captured)
        self.assertEqual("cancelled", self.detail(job)["status"])
        self.error("EXPORT_NOT_READY", self.download, job)
        with read_connection(self.path) as conn:
            self.assertIsNone(conn.execute("SELECT lease_until FROM report_export_jobs WHERE id=?", (job["id"],)).fetchone()[0])

    def test_cancellation_keeps_live_slot_until_worker_acknowledges(self):
        first, second = self.create(), self.create()
        claimed = service._claim(self.path, NOW)
        service.cancel("agent", self.user, claimed["id"], self.path, now=NOW)
        self.assertIsNone(service._claim(self.path, NOW+1))
        later = service._claim(self.path, NOW+service.LEASE_SECONDS)
        self.assertNotEqual(claimed["id"], later["id"])
        self.assertIn(later["id"], {first["id"], second["id"]})

    def test_queued_cancel_idempotent_and_replay_does_not_requeue(self):
        key = secrets.token_hex(16)
        job = self.create(key=key)
        for _ in range(2):
            self.assertEqual("cancelled", service.cancel("agent", self.user, job["id"], self.path, now=NOW)["status"])
        self.assertFalse(self.run_export())
        self.assertEqual("cancelled", self.create(key=key)["status"])

    def test_dead_lease_reclaimed_with_new_token_and_attempt_limit(self):
        job = self.create()
        tokens = []
        for index in range(service.MAX_ATTEMPTS):
            claimed = service._claim(self.path, NOW+index*service.LEASE_SECONDS)
            tokens.append(claimed["lease_token"])
            self.assertIsNone(service._claim(self.path, NOW+index*service.LEASE_SECONDS+1))
        self.assertEqual(service.MAX_ATTEMPTS, len(set(tokens)))
        self.assertIsNone(service._claim(self.path, NOW+service.MAX_ATTEMPTS*service.LEASE_SECONDS))
        self.assertEqual("EXPORT_RETRY_EXHAUSTED", self.detail(job)["error_code"])

    def test_row_byte_time_disk_and_shutdown_limits_never_publish_partial_csv(self):
        cases = (("MAX_ROWS", 0, "EXPORT_TOO_LARGE"), ("MAX_BYTES", 1, "EXPORT_TOO_LARGE"),
                 ("QUERY_SECONDS", -1, "EXPORT_UNAVAILABLE"))
        for name, value, code in cases:
            job = self.create()
            with patch.object(service, name, value): self.run_export()
            self.assertEqual(("failed", code), (self.detail(job)["status"], self.detail(job)["error_code"]))
            self.error("EXPORT_NOT_READY", self.download, job)
        job = self.create()
        with patch.object(service.shutil, "disk_usage") as disk:
            disk.return_value.free = 0
            self.run_export()
        self.assertEqual("EXPORT_STORAGE_FULL", self.detail(job)["error_code"])
        job = self.create()
        service.run_one(self.path, clock=lambda: NOW, stopped=lambda: True)
        self.assertEqual("EXPORT_STOPPED", self.detail(job)["error_code"])

    def test_private_root_regular_file_checks_and_corruption(self):
        job = self.create()
        self.run_export()
        with read_connection(self.path) as conn:
            row = conn.execute("SELECT * FROM report_export_jobs WHERE id=?", (job["id"],)).fetchone()
        file = service._artifact(service._root(self.path), job["id"], row["lease_token"], "csv")
        file.write_bytes(b"truncated")
        self.error("EXPORT_FILE_UNAVAILABLE", self.download, job)
        file.unlink()
        file.mkdir()
        self.error("EXPORT_FILE_UNAVAILABLE", self.download, job)
        self.assertRaises(OSError, service._artifact, file.parent, "../bad", row["lease_token"], "csv")

    def test_unknown_or_reassigned_creator_cannot_replay_list_or_download_old_scope(self):
        job = self.create()
        key = secrets.token_hex(16)
        replay = self.create(key=key)
        with transaction(self.path) as conn:
            # Even inconsistent administrative reassignment must fail closed.
            conn.execute("UPDATE report_export_jobs SET tenant_id=? WHERE creator_id=?", (self.fixture.other, self.user))
        self.error("NOT_FOUND", self.create, key=key)
        self.error("NOT_FOUND", self.detail, job)
        self.error("NOT_FOUND", service.cancel, "agent", self.user, replay["id"], self.path)
        self.assertEqual([], service.listing("agent", self.user, self.path)["items"])
        for raw in ('[]', '"wrong"', '{bad'):
            with transaction(self.path) as conn:
                conn.execute("UPDATE system_config SET config_value=? WHERE config_key='admin_auth_config'", (raw,))
            self.error("AUTH_REQUIRED", self.create, role="admin")

    def test_cleanup_cursor_does_not_starve_expired_attempts_after_live_prefix(self):
        job = self.create()
        claimed = service._claim(self.path, NOW)
        folder = service._root(self.path, create_directory=True)
        with transaction(self.path) as conn:
            for index in range(110):
                conn.execute("INSERT INTO report_export_attempts VALUES(?,?,?)", (f"{index+1:032x}", job["id"], NOW))
            conn.execute("INSERT INTO report_export_attempts VALUES(?,?,?)", ("f"*32, job["id"], NOW-2*86400))
        old = service._artifact(folder, job["id"], "f"*32, "part")
        old.write_bytes(b"abandoned test output")
        os.utime(old,(NOW-2*86400,NOW-2*86400))
        self.assertEqual(0,service.cleanup(self.path,now=NOW))
        self.assertEqual(1,service.cleanup(self.path,now=NOW))
        self.assertFalse(old.exists())
        self.assertIsNone(service._claim(self.path,NOW))

    def test_exact_expiry_and_cleanup_preserves_audit_ledger_and_unknown_files(self):
        job = self.create()
        self.run_export()
        folder = service._root(self.path)
        before = self.money()
        unknown = folder / "unregistered.csv"
        unknown.write_text("must preserve", encoding="utf-8")
        for file in folder.iterdir(): os.utime(file, (NOW, NOW))
        self.assertEqual(0, service.cleanup(self.path, now=NOW+86400-1))
        self.assertEqual("ready", self.detail(job, now=NOW+86400-1)["status"])
        self.error("EXPORT_EXPIRED", self.download, job, now=NOW+86400)
        self.assertEqual("expired", self.detail(job, now=NOW+86400)["status"])
        self.assertEqual(1, service.cleanup(self.path, now=NOW+86400))
        self.assertEqual(0, service.cleanup(self.path, now=NOW+86400+1))
        self.assertTrue(unknown.is_file())
        self.assertEqual(before, self.money())
        with read_connection(self.path) as conn:
            self.assertEqual(1, conn.execute("SELECT count(*) FROM report_export_jobs").fetchone()[0])
            self.assertEqual(2, conn.execute("SELECT count(*) FROM distribution_audit WHERE action LIKE 'report.export_%'").fetchone()[0])

    def test_orphan_registered_attempt_cleanup_not_before_retention(self):
        job = self.create()
        claimed = service._claim(self.path, NOW)
        folder = service._root(self.path, create_directory=True)
        orphan = service._artifact(folder, job["id"], claimed["lease_token"], "part")
        orphan.write_bytes(b"partial")
        os.utime(orphan, (NOW, NOW))
        self.assertEqual(0, service.cleanup(self.path, now=NOW+86400))
        self.assertEqual(1, service.cleanup(self.path, now=NOW+86400+service.LEASE_SECONDS))

    def test_retention_starts_at_ready_not_enqueue_and_download_never_extends_it(self):
        job = self.create()
        generated = NOW + 3600
        service.run_one(self.path, clock=lambda: generated)
        expires = generated + service.RETENTION
        self.assertEqual(expires, self.detail(job, now=generated)["expires_at"])
        self.assertIn("available_delta", self.download(job, now=NOW+service.RETENTION))
        self.assertIn("available_delta", self.download(job, now=expires-1))
        self.assertEqual(expires, self.detail(job, now=expires-1)["expires_at"])
        self.error("EXPORT_EXPIRED", self.download, job, now=expires)
        self.assertEqual("expired", self.detail(job, now=expires)["status"])

    def test_cleanup_busy_file_retries_without_erasing_history(self):
        job = self.create()
        self.run_export()
        folder = service._root(self.path)
        file = next(folder.glob("*.csv"))
        os.utime(file, (NOW, NOW))
        before = self.money()
        with read_connection(self.path) as conn:
            history = {table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")]
                       for table in ("report_export_jobs", "report_export_attempts", "distribution_audit")}
        with patch.object(Path, "unlink", side_effect=PermissionError("Synthetic busy download")):
            self.assertEqual(0, service.cleanup(self.path, now=NOW+service.RETENTION))
        self.assertTrue(file.is_file())
        self.error("EXPORT_EXPIRED", self.download, job, now=NOW+service.RETENTION)
        self.assertEqual(1, service.cleanup(self.path, now=NOW+service.RETENTION+1))
        self.assertFalse(file.exists())
        self.assertEqual(before, self.money())
        with read_connection(self.path) as conn:
            for table, rows in history.items():
                self.assertEqual(rows, [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid")])

    def test_expired_download_denied_even_when_young_file_is_preserved(self):
        job = self.create()
        self.run_export()
        file = next(service._root(self.path).glob("*.csv"))
        os.utime(file, (NOW+60, NOW+60))
        self.assertEqual(0, service.cleanup(self.path, now=NOW+service.RETENTION))
        self.assertTrue(file.is_file())
        self.error("EXPORT_EXPIRED", self.download, job, now=NOW+service.RETENTION)
        self.assertEqual(0, service.cleanup(self.path, now=NOW+service.RETENTION+59))
        self.assertEqual(1, service.cleanup(self.path, now=NOW+service.RETENTION+60))

    def test_cleanup_old_attempt_never_removes_current_unexpired_artifact(self):
        job = self.create()
        old = service._claim(self.path, NOW)
        folder = service._root(self.path, create_directory=True)
        abandoned = service._artifact(folder, job["id"], old["lease_token"], "part")
        abandoned.write_bytes(b"synthetic partial export")
        os.utime(abandoned, (NOW, NOW))
        ready = NOW + service.LEASE_SECONDS + 1
        service.run_one(self.path, clock=lambda: ready)
        now = NOW + service.LEASE_SECONDS + service.RETENTION
        self.assertEqual(1, service.cleanup(self.path, now=now))
        self.assertFalse(abandoned.exists())
        self.assertEqual("ready", self.detail(job, now=now)["status"])
        self.assertIn("available_delta", self.download(job, now=now))
        with read_connection(self.path) as conn:
            self.assertEqual(2, conn.execute("SELECT count(*) FROM report_export_attempts").fetchone()[0])
            self.assertEqual(1, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='report.export_ready'").fetchone()[0])

    def test_cleanup_does_not_recurse_into_registered_path_replaced_by_directory(self):
        job = self.create()
        self.run_export()
        file = next(service._root(self.path).glob("*.csv"))
        file.unlink()
        file.mkdir()
        child = file / "unrelated.csv"
        child.write_bytes(b"must preserve")
        os.utime(child, (NOW, NOW))
        os.utime(file, (NOW, NOW))
        self.assertEqual(0, service.cleanup(self.path, now=NOW+2*service.RETENTION))
        self.assertEqual(b"must preserve", child.read_bytes())
        self.error("EXPORT_EXPIRED", self.download, job, now=NOW+2*service.RETENTION)

    def test_http_creator_only_and_exact_expiry_without_running_cleanup(self):
        from src.routes.agent_routes import init_distribution
        from src.services.agent_auth_service import digest_token
        app = Flask(__name__)
        app.config.update(TESTING=True, DISTRIBUTION_ENABLED=True, DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET="s"*50, DISTRIBUTION_COOKIE_SECURE=False,
                          DISTRIBUTION_REPORT_EXPORT_ENABLED=True)
        init_distribution(app)
        agents = []
        for user in (self.user, self.other):
            raw = secrets.token_urlsafe(32)
            with transaction(self.path) as conn:
                conn.execute("INSERT INTO agent_sessions SELECT ?,id,auth_version,?,? FROM agent_users WHERE id=?",
                             (digest_token(raw), NOW+7*86400, NOW, user))
            client = app.test_client()
            client.set_cookie("agent_session", raw, domain="main.test")
            agents.append(client)
        admin = app.test_client()
        admin.set_cookie("token", "isolated-admin", domain="main.test")
        jobs = [self.create(), self.create(role="admin")]
        self.run_export()
        self.run_export()
        folder = service._root(self.path)
        artifacts = {file.name for file in folder.iterdir()}
        before = self.money()
        for kind, creator, client, prefix, job in (
                ("agent", self.user, agents[0], "/agent-api/v1", jobs[0]),
                ("admin", ADMIN, admin, "/admin/api/distribution", jobs[1])):
            with self.subTest(kind=kind), patch("src.utils.auth_utils.validate_jwt_token", return_value={"sub":"export-admin"}):
                url = prefix + "/reports/exports/" + job["id"]
                with patch.object(service.time, "time", return_value=NOW+service.RETENTION-1):
                    response = client.get(url+"/download", base_url="http://main.test")
                    try:
                        self.assertEqual(200, response.status_code, response.data)
                        self.assertTrue(response.data.startswith(b"\xef\xbb\xbf"))
                    finally:
                        response.close()
                with patch.object(service.time, "time", return_value=NOW+service.RETENTION):
                    response = client.get(url+"/download", base_url="http://main.test")
                    try:
                        self.assertEqual(410, response.status_code, response.data)
                        self.assertEqual("no-store", response.headers["Cache-Control"])
                        self.assertEqual("nosniff", response.headers["X-Content-Type-Options"])
                    finally:
                        response.close()
                    self.assertEqual("expired", client.get(url, base_url="http://main.test").json["data"]["status"])
                    for other, other_prefix in ((agents[1], "/agent-api/v1"),
                                                (admin if kind == "agent" else agents[0],
                                                 "/admin/api/distribution" if kind == "agent" else "/agent-api/v1")):
                        hidden = other.get(other_prefix+"/reports/exports/"+job["id"]+"/download", base_url="http://main.test")
                        try:
                            self.assertEqual(404, hidden.status_code, hidden.data)
                        finally:
                            hidden.close()
        self.assertEqual(artifacts, {file.name for file in folder.iterdir()})
        self.assertEqual(before, self.money())

    def test_queue_capacity_and_wal_prerequisite_do_not_change_business_data(self):
        before = self.money()
        self.create()
        self.create()
        self.error("EXPORT_BUSY", self.create)
        with read_connection(self.path) as conn:
            conn.execute("PRAGMA query_only=OFF")
            conn.execute("PRAGMA journal_mode=DELETE")
        self.error("EXPORT_WAL_REQUIRED", self.create)
        self.assertEqual(before, self.money())

    def test_missing_future_schema_and_repeated_explicit_migration(self):
        job = self.create()
        with transaction(self.path) as conn:
            conn.execute("DELETE FROM distribution_migrations WHERE version=11")
        from src.db.distribution import require_initialized
        self.error("DISTRIBUTION_NOT_INITIALIZED", require_initialized, self.path)
        for _ in range(2): migrate(self.path, "main.test")
        self.assertEqual(job, self.detail(job))

    def test_v10_upgrade_adds_export_tables_without_changing_original_rows(self):
        before = self.money()
        with transaction(self.path) as conn:
            for table in ("report_export_reclamation", "report_export_attempts", "report_export_jobs", "report_export_scan", "transfer_checkpoints", "transfer_recovery_checks"):
                conn.execute("DROP TABLE " + table)
            conn.execute("DELETE FROM distribution_migrations WHERE version>=11")
            old_indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        from src.db.distribution import require_initialized
        self.error("DISTRIBUTION_NOT_INITIALIZED", require_initialized, self.path)
        migrate(self.path, "main.test")
        require_initialized(self.path)
        self.assertEqual(before, self.money())
        with read_connection(self.path) as conn:
            self.assertTrue(old_indexes <= {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")})
            self.assertEqual((1,0), tuple(conn.execute("SELECT * FROM report_export_scan").fetchone()))
        self.assertEqual("queued", self.create()["status"])

    def test_http_agent_auth_csrf_feature_gate_owner_and_download_headers(self):
        from src.routes.agent_routes import init_distribution
        from src.services.agent_auth_service import csrf_token, digest_token
        app = Flask(__name__, template_folder=str(Path(__file__).resolve().parents[1] / "templates"))
        secret = "s"*50
        app.config.update(TESTING=True, DISTRIBUTION_ENABLED=True, DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET=secret, DISTRIBUTION_COOKIE_SECURE=False,
                          DISTRIBUTION_REPORT_EXPORT_ENABLED=True)
        init_distribution(app)
        raw = secrets.token_urlsafe(32)
        with transaction(self.path) as conn:
            conn.execute("""INSERT INTO agent_sessions SELECT ?,id,auth_version,?,? FROM agent_users WHERE id=?""",
                         (digest_token(raw), NOW+86400, NOW, self.user))
        client = app.test_client()
        base = "http://main.test"
        url = "/agent-api/v1/reports/exports"
        self.assertEqual(401, client.get(url, base_url=base).status_code)
        client.set_cookie("agent_session", raw, domain="main.test")
        data = {"dataset":"ledger", "filters":{}}
        headers = {"X-Agent-CSRF":csrf_token(raw, secret), "Idempotency-Key":secrets.token_hex(16)}
        self.assertEqual(403, client.post(url, base_url=base, json=data).status_code)
        self.assertEqual(400, client.post(url+"?tenant_id=forged", base_url=base, json=data, headers=headers).status_code)
        result = client.post(url, base_url=base, json=data, headers=headers)
        self.assertEqual(202, result.status_code, result.data)
        identity = result.json["data"]["id"]
        self.run_export()
        response = client.get(url+"/"+identity+"/download", base_url=base)
        self.assertEqual(200, response.status_code, response.data)
        self.assertTrue(response.data.startswith(b"\xef\xbb\xbf"))
        self.assertIn("attachment", response.headers["Content-Disposition"])
        self.assertEqual("no-store", response.headers["Cache-Control"])
        self.assertEqual("nosniff", response.headers["X-Content-Type-Options"])
        response.close()
        self.assertEqual(200, client.get(url, base_url=base).status_code)
        self.assertEqual(200, client.get(url+"/"+identity, base_url=base).status_code)
        self.assertEqual(400, client.get(url+"?tenant_id=forged", base_url=base).status_code)
        app.config["DISTRIBUTION_REPORT_EXPORT_ENABLED"] = False
        self.assertEqual(403, client.get(url, base_url=base).status_code)

    def test_admin_http_create_cancel_and_agent_object_hiding(self):
        from src.routes.agent_routes import init_distribution
        from src.routes.distribution_admin_routes import admin_csrf
        app = Flask(__name__)
        app.config.update(TESTING=True, DISTRIBUTION_ENABLED=True, DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET="s"*50, DISTRIBUTION_REPORT_EXPORT_ENABLED=True)
        init_distribution(app)
        client = app.test_client()
        client.set_cookie("token", "isolated-admin", domain="main.test")
        url = "/admin/api/distribution/reports/exports"
        with app.test_request_context(base_url="https://main.test"):
            headers = {"X-Distribution-Admin-CSRF":admin_csrf("isolated-admin"), "Idempotency-Key":secrets.token_hex(16)}
        with patch("src.utils.auth_utils.validate_jwt_token", return_value={"sub":"export-admin"}):
            response = client.post(url, base_url="https://main.test", json={"dataset":"ledger","filters":{"tenant_id":self.fixture.owner}}, headers=headers)
            self.assertEqual(202, response.status_code, response.data)
            self.assertEqual(self.fixture.owner, response.json["data"]["tenant_id"])
            identity = response.json["data"]["id"]
            foreign = self.create()
            self.assertEqual(404, client.get(url+"/"+foreign["id"], base_url="https://main.test").status_code)
            self.assertEqual(403, client.post(url+"/"+identity+"/cancel", base_url="https://main.test", json={}).status_code)
            cancelled = client.post(url+"/"+identity+"/cancel", base_url="https://main.test", json={}, headers=headers)
            self.assertEqual("cancelled", cancelled.json["data"]["status"])

    def test_demo_fault_follows_real_commit_and_replay_keeps_one_job(self):
        from scripts.run_distribution_admin_demo import install_export_review
        from src.routes.agent_routes import init_distribution
        from src.routes.distribution_admin_routes import admin_csrf
        app = Flask(__name__)
        app.config.update(TESTING=True, DISTRIBUTION_ENABLED=True, DISTRIBUTION_DB_PATH=self.path,
                          DISTRIBUTION_SECRET="s"*50, DISTRIBUTION_REPORT_EXPORT_ENABLED=True)
        init_distribution(app)
        install_export_review(app)
        client = app.test_client()
        base = "https://main.test"
        url = "/admin/api/distribution/reports/exports"
        data = {"dataset":"ledger","filters":{}}
        before = self.money()
        self.assertEqual(401, client.post(url, base_url=base, json=data).status_code)
        client.set_cookie("token", "isolated-admin", domain="main.test")
        with app.test_request_context(base_url=base):
            headers = {"X-Distribution-Admin-CSRF":admin_csrf("isolated-admin"), "Idempotency-Key":secrets.token_hex(16)}
        with patch("src.utils.auth_utils.validate_jwt_token", return_value={"sub":"export-admin"}):
            self.assertEqual(403, client.post(url, base_url=base, json=data).status_code)
            failed = client.post(url, base_url=base, json=data, headers=headers)
            self.assertEqual(503, failed.status_code)
            self.assertEqual("committed-export-response", failed.headers["X-Demo-Fault"])
            self.assertEqual("no-store", failed.headers["Cache-Control"])
            with read_connection(self.path) as conn:
                identity = conn.execute("SELECT id FROM report_export_jobs").fetchone()[0]
            replay = client.post(url, base_url=base, json=data, headers=headers)
            self.assertEqual(202, replay.status_code, replay.data)
            self.assertEqual(identity, replay.json["data"]["id"])
            with read_connection(self.path) as conn:
                self.assertEqual(1, conn.execute("SELECT count(*) FROM report_export_jobs").fetchone()[0])
                self.assertEqual(1, conn.execute("SELECT count(*) FROM distribution_audit WHERE action='report.export_requested'").fetchone()[0])
            cancelled = client.post(url+"/"+identity+"/cancel", base_url=base, json={}, headers=headers)
            self.assertEqual("cancelled", cancelled.json["data"]["status"])
            headers["Idempotency-Key"] = secrets.token_hex(16)
            self.assertEqual(202, client.post(url, base_url=base, json=data, headers=headers).status_code)
        self.assertEqual(before, self.money())


class ExportWorkerTests(unittest.TestCase):
    def test_fresh_worker_refuses_implicit_dotenv_before_accessing_missing_database(self):
        code = r'''
import os,pathlib,runpy,sys
sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")
root,directory=sys.argv[1:]
sys.path.insert(0,root)
import dotenv.main
def forbidden(*args,**kwargs):
    raise AssertionError("Export worker tried implicit dotenv discovery")
dotenv.main.find_dotenv=forbidden
os.environ.update(DISTRIBUTION_ENABLED="true",DISTRIBUTION_REPORT_EXPORT_ENABLED="true",PYTHON_DOTENV_DISABLED="0",
                  SQLITE_DB_PATH=str(pathlib.Path(directory)/"unused.db"),SECRET_KEY="isolated-worker-"+"x"*40,
                  ADMIN_PASSWORD="isolated-unused-password",ADMIN_RESET_PASSWORD="",FORCE_RESET_PASSWORD="")
sys.argv=["worker","--database",str(pathlib.Path(directory)/"missing.db"),"--once"]
try:
    runpy.run_path(str(pathlib.Path(root)/"run_report_export_worker.py"),run_name="__main__")
except Exception as error:
    assert getattr(error,"code",None) in {"DISTRIBUTION_NOT_INITIALIZED","SQLITE_RUNTIME_UNSAFE"},type(error).__name__+":"+str(error)
else:
    raise AssertionError("Worker accepted a missing database")
assert os.environ["PYTHON_DOTENV_DISABLED"]=="1"
assert "app" not in sys.modules
assert list(pathlib.Path(directory).iterdir())==[]
print("fresh-export-worker-guard-passed")
'''
        environment = {key:value for key,value in os.environ.items()
                       if key.upper() in {"SYSTEMROOT","WINDIR","PATH","TEMP","TMP","TMPDIR","LD_LIBRARY_PATH"}}
        with tempfile.TemporaryDirectory(prefix="pan-export-worker-guard-") as directory:
            result=subprocess.run([sys.executable,"-I","-B","-c",code,str(Path(__file__).resolve().parents[1]),directory],
                                  cwd=directory,env=environment,capture_output=True,text=True,encoding="utf-8",timeout=20)
            self.assertEqual(0,result.returncode,result.stdout+result.stderr)
            self.assertIn("fresh-export-worker-guard-passed",result.stdout)

    def test_demo_fault_cli_rejects_non_disposable_or_live_modes_before_startup(self):
        script = Path(__file__).resolve().parents[1]/"scripts/run_distribution_admin_demo.py"
        for flags in (("--export-review",), ("--export-review","--export-demo"),
                      ("--export-review","--export-demo","--reports-demo","--qr-login-live")):
            with self.subTest(flags=flags), tempfile.TemporaryDirectory(prefix="pan-export-review-cli-") as directory:
                result = subprocess.run([sys.executable,"-I","-B",str(script),*flags],cwd=directory,
                                        capture_output=True,text=True,timeout=15)
                self.assertEqual(2,result.returncode,result.stdout+result.stderr)
                self.assertIn("requires --export-demo --reports-demo and forbids live QR",result.stderr)
                self.assertEqual([],list(Path(directory).iterdir()))

    def test_once_worker_preserves_database_and_does_not_load_dotenv_or_app(self):
        import run_report_export_worker as worker
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"DISTRIBUTION_ENABLED":"true", "DISTRIBUTION_REPORT_EXPORT_ENABLED":"true"}))
            stack.enter_context(patch.object(sys,"argv",["worker","--database","synthetic-only.db","--once"]))
            stack.enter_context(patch("src.utils.sqlite_runtime.require_wal_reset_fix"))
            initialize = stack.enter_context(patch("src.db.distribution.require_initialized"))
            run = stack.enter_context(patch.object(service,"run_one",return_value=False))
            clean = stack.enter_context(patch.object(service,"cleanup"))
            stack.enter_context(patch("dotenv.load_dotenv",side_effect=AssertionError("must not load")))
            stack.enter_context(patch.object(worker.signal,"signal"))
            worker.main()
        initialize.assert_called_once_with("synthetic-only.db")
        self.assertEqual("synthetic-only.db",run.call_args.args[0])
        clean.assert_called_once_with("synthetic-only.db")

    def test_worker_native_runtime_gate_precedes_database_access(self):
        import run_report_export_worker as worker
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"DISTRIBUTION_ENABLED":"true", "DISTRIBUTION_REPORT_EXPORT_ENABLED":"true"}))
            stack.enter_context(patch.object(sys,"argv",["worker","--database","missing-never-created.db","--once"]))
            stack.enter_context(patch("src.utils.sqlite_runtime.require_wal_reset_fix",side_effect=DistributionError("SQLITE_RUNTIME_UNSAFE","unsupported",503)))
            initialize = stack.enter_context(patch("src.db.distribution.require_initialized"))
            with self.assertRaises(DistributionError): worker.main()
            initialize.assert_not_called()
