"""Bounded operational observations; never claim deployment or business acceptance."""
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import time

from src.utils.worker_health import ROLES, inspect_worker

SWITCHES = {"maintenance": "DISTRIBUTION_ACCOUNT_MAINTENANCE_ENABLED",
            "notifications": "DISTRIBUTION_NOTIFICATION_WORKER_ENABLED",
            "domains": "DISTRIBUTION_DOMAIN_WORKER_ENABLED", "cleanup": "DISTRIBUTION_CLEANUP_ENABLED",
            "reports": "DISTRIBUTION_REPORT_EXPORT_ENABLED", "scheduler": "DISTRIBUTION_SCHEDULER_HEALTH_REQUIRED"}


def _enabled(settings, name):
    return settings.get(name) is True or settings.get(name) == "true"


def inspect_operations(path, settings=None, *, now=None):
    settings = dict(os.environ) if settings is None else settings
    current = int(time.time() if now is None else now)
    result = {"as_of": current, "status": "unavailable", "release_approved": False,
              "alerts": [], "workers": [], "metrics": {}}
    def alert(code, severity="warning", role=None):
        result["alerts"].append({"code": code, "severity": severity, **({"role": role} if role else {})})
    try:
        database = Path(path)
        if not database.is_absolute() or not database.is_file():
            raise ValueError("EXISTING_DATABASE_REQUIRED")
        # ro URI and explicit transaction preserve a consistent observation;
        # short lock wait and progress budget bound large/corrupt databases.
        deadline = time.monotonic() + 2
        with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)) as conn:
            conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            from src.db.distribution import SCHEMA_VERSION
            if [r[0] for r in conn.execute("SELECT version FROM distribution_migrations ORDER BY version")] != list(range(1, SCHEMA_VERSION+1)):
                raise ValueError("SCHEMA_NOT_CURRENT")
            metrics = result["metrics"]
            for label, query, args in (
                ("transfer_queue", "SELECT count(*),min(created_at) FROM transfer_jobs WHERE status='queued'", ()),
                ("transfer_uncertain", "SELECT count(*),min(updated_at) FROM transfer_jobs WHERE status='reconciliation'", ()),
                ("transfer_expired_leases", "SELECT count(*),min(lease_until) FROM transfer_jobs WHERE status IN ('running','remote_done') AND lease_until<=?", (current,)),
                ("outbox_pending", "SELECT count(*),min(o.created_at) FROM distribution_outbox o LEFT JOIN distribution_outbox_failures f ON f.event_id=o.id WHERE o.published_at IS NULL AND coalesce(f.quarantined,0)=0", ()),
                ("outbox_quarantined", "SELECT count(*),min(o.created_at) FROM distribution_outbox o JOIN distribution_outbox_failures f ON f.event_id=o.id WHERE o.published_at IS NULL AND f.quarantined=1", ()),
                ("export_queue", "SELECT count(*),min(created_at) FROM report_export_jobs WHERE status='queued'", ()),
                ("export_expired_leases", "SELECT count(*),min(lease_until) FROM report_export_jobs WHERE status='running' AND lease_until<=?", (current,)),
                ("cleanup_uncertain", "SELECT count(*),min(updated_at) FROM resource_cleanup_jobs WHERE status='reconciliation'", ()),
                ("orphan_cleanup_uncertain", "SELECT count(*),min(updated_at) FROM transfer_orphan_cleanup WHERE status='reconciliation'", ()),
                ("orphan_files_unreviewed", "SELECT count(*),min(f.created_at) FROM transfer_remote_files f JOIN transfer_jobs j ON j.id=f.job_id LEFT JOIN transfer_orphan_reviews r ON r.file_record_id=f.id WHERE j.status IN ('failed','reconciliation') AND r.file_record_id IS NULL", ()),
                ("remote_intents_unreviewed", "SELECT count(*),min(j.updated_at) FROM transfer_jobs j LEFT JOIN transfer_intent_reviews r ON r.job_id=j.id WHERE j.status IN ('failed','reconciliation') AND j.stage IN ('remote_started','remote_done') AND r.job_id IS NULL AND NOT EXISTS(SELECT 1 FROM transfer_remote_files f WHERE f.job_id=j.id) AND NOT EXISTS(SELECT 1 FROM distribution_audit a WHERE a.target=j.id AND a.action='job.no_mutation_v1')", ()),
            ):
                if time.monotonic() > deadline:
                    raise sqlite3.OperationalError("MONITOR_BUDGET_EXCEEDED")
                count, oldest = conn.execute(query, args).fetchone()
                metrics[label] = {"count": count, "oldest_age_seconds": max(0, current-oldest) if oldest is not None else 0}
            metrics["wallets_locked"] = conn.execute("SELECT count(*) FROM wallets WHERE locked_reason<>''").fetchone()[0]
            metrics["database_bytes"] = database.stat().st_size
            wal = Path(str(database) + "-wal")
            metrics["wal_bytes"] = wal.stat().st_size if wal.is_file() else 0
        storage = shutil.disk_usage(database.parent)
        metrics["storage_free_bytes"] = storage.free
        metrics["storage_total_bytes"] = storage.total
        if storage.free < max(128*1024*1024, storage.total//20):
            alert("STORAGE_LOW", "critical")
        from src.utils.sqlite_runtime import wal_reset_fixed
        if not wal_reset_fixed():
            alert("SQLITE_RUNTIME_UNSAFE", "critical")
        if "DISTRIBUTION_ENABLED" not in settings or any(
                not (type(settings[name]) is bool or type(settings[name]) is str and settings[name] in {"true", "false"})
                for name in ("DISTRIBUTION_ENABLED", *SWITCHES.values()) if name in settings):
            alert("MONITOR_CONFIGURATION_MISSING", "critical")
        health_dir = settings.get("DISTRIBUTION_WORKER_HEALTH_DIR") or str(database.parent / "worker-health")
        for role in ROLES:
            expected = _enabled(settings, "DISTRIBUTION_ENABLED") if role == "delivery" else _enabled(settings, SWITCHES[role])
            # Live receipts may advance after the database observation began.
            # Inspect each against its read time; explicit replay times stay fixed.
            worker = inspect_worker(role, health_dir, now=None if now is None else current)
            worker["expected"] = expected
            if expected and not worker["healthy"]:
                alert("WORKER_UNHEALTHY", "critical", role)
            result["workers"].append(worker)
        for metric, threshold, code in (
                ("transfer_queue", 60, "TRANSFER_QUEUE_AGED"),
                ("outbox_pending", 300, "OUTBOX_AGED"),
                ("export_queue", 60, "EXPORT_QUEUE_AGED")):
            if metrics[metric]["count"] and metrics[metric]["oldest_age_seconds"] >= threshold:
                alert(code)
        for metric, code in (("transfer_expired_leases", "TRANSFER_LEASE_EXPIRED"),
                             ("export_expired_leases", "EXPORT_LEASE_EXPIRED"),
                             ("transfer_uncertain", "TRANSFER_REVIEW_REQUIRED"),
                             ("cleanup_uncertain", "CLEANUP_REVIEW_REQUIRED"),
                             ("orphan_cleanup_uncertain", "CLEANUP_REVIEW_REQUIRED"),
                             ("orphan_files_unreviewed", "ORPHAN_REVIEW_REQUIRED"),
                             ("remote_intents_unreviewed", "REMOTE_INTENT_REVIEW_REQUIRED"),
                             ("outbox_quarantined", "OUTBOX_QUARANTINED")):
            if metrics[metric]["count"]:
                alert(code)
        if metrics["wallets_locked"]:
            alert("WALLET_REVIEW_REQUIRED", "critical")
        result["status"] = "critical" if any(a["severity"] == "critical" for a in result["alerts"]) else "warning" if result["alerts"] else "ok"
    except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
        # Discard partial counts; never expose a path, SQL, token or exception.
        result.update(status="unavailable", metrics={}, workers=[], alerts=[{"code": "MONITOR_UNAVAILABLE", "severity": "critical"}])
    return result
