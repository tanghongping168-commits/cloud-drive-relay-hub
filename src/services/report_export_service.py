"""Durable, creator-scoped report exports. No app, worker or filesystem on import."""
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import stat
import time

from src.db.distribution import DistributionError, database_path, read_connection, transaction
from src.services import distribution_report_service as reports
from src.services.tenant_service import validate_key

RETENTION = 86400
LEASE_SECONDS = 300
QUERY_SECONDS = 120
MAX_ROWS = 1_000_000
MAX_BYTES = 256 * 1024 * 1024
DISK_RESERVE = 512 * 1024 * 1024
MAX_PENDING = 20
MAX_OWNER_PENDING = 2
MAX_ATTEMPTS = 3
PAGE_SIZE = 500
ID_RE = re.compile(r"[a-f0-9]{32}\Z")
RECLAIM_BATCH = 100
RECLAIM_RETRY_SECONDS = 60


def _now(now):
    return int(time.time() if now is None else now)


def _creator(conn, kind, creator):
    if kind == "agent":
        row = conn.execute("SELECT tenant_id FROM agent_users WHERE id=? AND status='active'", (creator,)).fetchone()
        if row:
            return row[0]
    elif kind == "admin" and isinstance(creator, str):
        row = conn.execute("SELECT config_value FROM system_config WHERE config_key='admin_auth_config'").fetchone()
        try:
            config = json.loads(row[0]) if row else {}
        except (ValueError, TypeError, RecursionError):
            config = {}
        if not isinstance(config, dict):
            config = {}
        username = config.get("username")
        if isinstance(username, str) and creator == "admin:" + hashlib.sha256(username.encode()).hexdigest()[:24]:
            return None
    raise DistributionError("AUTH_REQUIRED", "导出创建者身份已失效", 401)


def _owned(conn, kind, creator, identity):
    owner = _creator(conn, kind, creator)
    if not isinstance(identity, str) or not ID_RE.fullmatch(identity):
        raise DistributionError("NOT_FOUND", "导出任务不存在", 404)
    row = conn.execute("SELECT rowid AS sequence,* FROM report_export_jobs WHERE id=? AND creator_kind=? AND creator_id=?",
                       (identity, kind, creator)).fetchone()
    if row is None or kind == "agent" and owner != row["tenant_id"]:
        raise DistributionError("NOT_FOUND", "导出任务不存在", 404)
    return row


def _public(row, now):
    expired = row["status"] == "ready" and row["expires_at"] <= now
    return {"id": row["id"], "dataset": row["dataset"], "tenant_id": row["tenant_id"],
            "status": "expired" if expired else row["status"], "filters": json.loads(row["options"]),
            "snapshot": str(row["snapshot_sequence"]), "rows": row["item_count"], "bytes": row["byte_count"],
            "created_at": row["created_at"], "expires_at": row["expires_at"], "error_code": row["error_code"]}


def create(kind, creator, dataset, options, key, path=None, *, tenant_id=None, now=None):
    validate_key(key)
    if not isinstance(options, dict) or set(options) - {"start", "end", "status", "mode", "kind", "snapshot"}:
        raise DistributionError("INVALID_ARGUMENT", "导出筛选无效")
    now = _now(now)
    try:
        canonical = json.dumps([dataset, options, tenant_id], sort_keys=True, ensure_ascii=True, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise DistributionError("INVALID_ARGUMENT", "导出筛选无效") from exc
    if len(canonical) > 4096:
        raise DistributionError("INVALID_ARGUMENT", "导出筛选过长")
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    with read_connection(path) as conn:
        owner = _creator(conn, kind, creator)
        existing = conn.execute("SELECT * FROM report_export_jobs WHERE creator_kind=? AND creator_id=? AND request_key=?",
                                (kind, creator, key)).fetchone()
        if existing:
            if kind == "agent" and existing["tenant_id"] != owner:
                raise DistributionError("NOT_FOUND", "导出任务不存在", 404)
            if existing["request_digest"] != digest:
                raise DistributionError("IDEMPOTENCY_CONFLICT", "相同请求标识对应不同导出", 409)
            return _public(existing, now)
        if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            raise DistributionError("EXPORT_WAL_REQUIRED", "后台导出需要先完成 WAL 部署验收", 503)
    if kind == "agent" and tenant_id is not None:
        raise DistributionError("INVALID_ARGUMENT", "不能覆盖代理范围")
    scope = owner if kind == "agent" else tenant_id
    # Validate and freeze the insertion upper bound without holding a write lock.
    with reports._snapshot(path) as conn:
        _, snapshot = reports._query(conn, dataset, scope, options, 0)
    with transaction(path) as conn:
        live_owner = _creator(conn, kind, creator)
        if kind == "agent" and live_owner != scope:
            raise DistributionError("AUTH_REQUIRED", "导出归属已变化", 401)
        existing = conn.execute("SELECT * FROM report_export_jobs WHERE creator_kind=? AND creator_id=? AND request_key=?",
                                (kind, creator, key)).fetchone()
        if existing:
            if existing["request_digest"] != digest:
                raise DistributionError("IDEMPOTENCY_CONFLICT", "相同请求标识对应不同导出", 409)
            return _public(existing, now)
        pending = conn.execute("SELECT creator_kind,creator_id FROM report_export_jobs WHERE status IN ('queued','running')").fetchall()
        if len(pending) >= MAX_PENDING or sum(r[0] == kind and r[1] == creator for r in pending) >= MAX_OWNER_PENDING:
            raise DistributionError("EXPORT_BUSY", "后台导出任务较多，请稍后重试", 429)
        identity = secrets.token_hex(16)
        conn.execute("""INSERT INTO report_export_jobs(id,creator_kind,creator_id,tenant_id,dataset,options,
            request_key,request_digest,status,snapshot_sequence,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,'queued',?,?,?)""", (identity, kind, creator, scope, dataset,
                json.dumps(options, sort_keys=True, ensure_ascii=True), key, digest, int(snapshot), now, now))
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'report.export_requested',?)",
                     (creator, scope, identity))
        return _public(conn.execute("SELECT * FROM report_export_jobs WHERE id=?", (identity,)).fetchone(), now)


def listing(kind, creator, path=None, *, before=None, now=None):
    if before is not None and (type(before) is not int or not 1 <= before <= 2**63-1):
        raise DistributionError("INVALID_ARGUMENT", "分页参数无效")
    with read_connection(path) as conn:
        owner = _creator(conn, kind, creator)
        rows = conn.execute("""SELECT rowid AS sequence,* FROM report_export_jobs
            WHERE creator_kind=? AND creator_id=? AND (?='admin' OR tenant_id=?)
            AND rowid<? ORDER BY rowid DESC LIMIT 21""",
            (kind, creator, kind, owner, before or 2**63-1)).fetchall()
    return {"items": [_public(row, _now(now)) for row in rows[:20]],
            "next_before": str(rows[19]["sequence"]) if len(rows) > 20 else None}


def detail(kind, creator, identity, path=None, *, now=None):
    with read_connection(path) as conn:
        return _public(_owned(conn, kind, creator, identity), _now(now))


def cancel(kind, creator, identity, path=None, *, now=None):
    now = _now(now)
    with transaction(path) as conn:
        row = _owned(conn, kind, creator, identity)
        if row["status"] in {"queued", "running"}:
            conn.execute("UPDATE report_export_jobs SET status='cancelled',updated_at=? WHERE id=?", (now, identity))
            conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'report.export_cancelled',?)",
                         (creator, row["tenant_id"], identity))
        return _public(conn.execute("SELECT * FROM report_export_jobs WHERE id=?", (identity,)).fetchone(), now)


def _root(path=None, *, create_directory=False):
    folder = Path(path or database_path()).resolve().parent / "report-exports"
    if create_directory:
        folder.mkdir(mode=0o700, exist_ok=True)
    status = folder.lstat()
    if (not stat.S_ISDIR(status.st_mode) or folder.is_symlink()
            or getattr(status, "st_file_attributes", 0) & 0x400
            or os.name == "posix" and (status.st_uid != os.getuid() or stat.S_IMODE(status.st_mode) & 0o077)):
        raise OSError("Export storage must be a private real directory")
    return folder


def _artifact(folder, job, token, suffix):
    if not all(isinstance(v, str) and ID_RE.fullmatch(v) for v in (job, token)) or suffix not in {"part", "csv"}:
        raise OSError("Invalid artifact identity")
    return folder / f"{job}.{token}.{suffix}"


def _safe_open(file):
    before = file.lstat()
    if not stat.S_ISREG(before.st_mode) or getattr(before, "st_file_attributes", 0) & 0x400:
        raise OSError("Export artifact is not a regular file")
    descriptor = os.open(file, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
    stream = os.fdopen(descriptor, "rb")
    actual = os.fstat(stream.fileno())
    if not stat.S_ISREG(actual.st_mode) or (before.st_ino, before.st_dev) != (actual.st_ino, actual.st_dev):
        stream.close()
        raise OSError("Export artifact changed")
    return stream


def open_download(kind, creator, identity, path=None, *, now=None):
    now = _now(now)
    with read_connection(path) as conn:
        row = _owned(conn, kind, creator, identity)
        if row["status"] != "ready":
            raise DistributionError("EXPORT_NOT_READY", "导出文件尚不可下载", 409)
        if row["expires_at"] <= now:
            raise DistributionError("EXPORT_EXPIRED", "导出文件已过期，请重新生成", 410)
        data = dict(row)
    try:
        file = _artifact(_root(path), identity, data["lease_token"], "csv")
        stream = _safe_open(file)
        if os.fstat(stream.fileno()).st_size != data["byte_count"]:
            stream.close()
            raise OSError("Export size mismatch")
    except OSError as exc:
        raise DistributionError("EXPORT_FILE_UNAVAILABLE", "导出文件暂不可用，请重新生成", 503) from exc
    return stream, data


def _claim(path, now):
    with transaction(path) as conn:
        stale = conn.execute("SELECT * FROM report_export_jobs WHERE status='running' AND lease_until<=? LIMIT 20", (now,)).fetchall()
        for row in stale:
            conn.execute("UPDATE report_export_jobs SET status=?,error_code=?,lease_until=NULL,updated_at=? WHERE id=?",
                ("queued" if row["attempts"] < MAX_ATTEMPTS else "failed", "" if row["attempts"] < MAX_ATTEMPTS else "EXPORT_RETRY_EXHAUSTED", now, row["id"]))
        if conn.execute("SELECT 1 FROM report_export_jobs WHERE lease_until>? AND status IN ('running','cancelled') LIMIT 1", (now,)).fetchone():
            return None
        row = conn.execute("SELECT * FROM report_export_jobs WHERE status='queued' ORDER BY created_at,id LIMIT 1").fetchone()
        if not row:
            return None
        token = secrets.token_hex(16)
        conn.execute("UPDATE report_export_jobs SET status='running',lease_token=?,lease_until=?,attempts=attempts+1,updated_at=? WHERE id=?",
                     (token, now+LEASE_SECONDS, now, row["id"]))
        conn.execute("INSERT INTO report_export_attempts VALUES(?,?,?)", (token, row["id"], now))
        conn.execute("INSERT INTO report_export_reclamation(token,next_check_at) VALUES(?,?)",
                     (token, now+LEASE_SECONDS+RETENTION))
        return dict(conn.execute("SELECT * FROM report_export_jobs WHERE id=?", (row["id"],)).fetchone())


def run_one(path=None, *, clock=time.time, stopped=None):
    """One globally leased export; no filesystem I/O while holding a DB write lock."""
    folder = _root(path, create_directory=True)
    job = _claim(path, int(clock()))
    if not job:
        return False
    deadline = time.monotonic() + QUERY_SECONDS
    count = byte_count = 0
    digest = hashlib.sha256()
    try:
        if shutil.disk_usage(folder).free < MAX_BYTES + DISK_RESERVE:
            raise DistributionError("EXPORT_STORAGE_FULL", "导出可用空间不足", 503)
        part = _artifact(folder, job["id"], job["lease_token"], "part")
        descriptor = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(descriptor, "wb") as output, reports._snapshot(path, query_seconds=QUERY_SECONDS) as conn:
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                raise DistributionError("EXPORT_WAL_REQUIRED", "后台导出需要 WAL", 503)
            owner = _creator(conn, job["creator_kind"], job["creator_id"])
            if job["creator_kind"] == "agent" and owner != job["tenant_id"]:
                raise DistributionError("AUTH_REQUIRED", "导出归属已变化", 401)
            options = {**json.loads(job["options"]), "snapshot": job["snapshot_sequence"]}

            class Sink:
                def write(self, text):
                    nonlocal byte_count
                    if time.monotonic() > deadline or int(clock()) >= job["lease_until"]:
                        raise DistributionError("EXPORT_TIMEOUT", "导出超时，请缩小范围", 503)
                    if stopped and stopped():
                        raise DistributionError("EXPORT_STOPPED", "导出已中止", 503)
                    data = text.encode("utf-8")
                    if byte_count + len(data) > MAX_BYTES:
                        raise DistributionError("EXPORT_TOO_LARGE", "导出文件过大，请缩小范围", 413)
                    output.write(data)
                    digest.update(data)
                    byte_count += len(data)
            sink = Sink()
            sink.write("\ufeff")
            writer = csv.writer(sink)
            writer.writerow(reports.FIELDS[job["dataset"]])
            while True:
                with read_connection(path) as live:
                    current = live.execute("SELECT status,lease_token FROM report_export_jobs WHERE id=?", (job["id"],)).fetchone()
                    if not current or current["status"] != "running" or current["lease_token"] != job["lease_token"]:
                        raise DistributionError("EXPORT_STOPPED", "导出已中止", 503)
                rows, _ = reports._query(conn, job["dataset"], job["tenant_id"], options, PAGE_SIZE, frozen=True)
                if not rows:
                    break
                count += len(rows)
                if count > MAX_ROWS:
                    raise DistributionError("EXPORT_TOO_LARGE", "导出超过行数上限，请缩小范围", 413)
                reports.write_csv_rows(writer, job["dataset"], rows)
                options["before"] = int(rows[-1]["sequence"])
            output.flush()
            os.fsync(output.fileno())
        final = _artifact(folder, job["id"], job["lease_token"], "csv")
        os.replace(part, final)
        if os.name == "posix":
            descriptor = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        now = int(clock())
        with transaction(path) as conn:
            owner = _creator(conn, job["creator_kind"], job["creator_id"])
            if job["creator_kind"] == "agent" and owner != job["tenant_id"]:
                raise DistributionError("AUTH_REQUIRED", "导出归属已变化", 401)
            changed = conn.execute("""UPDATE report_export_jobs SET status='ready',item_count=?,byte_count=?,
                artifact_digest=?,ready_at=?,expires_at=?,updated_at=? WHERE id=? AND status='running'
                AND lease_token=? AND lease_until>?""", (count, byte_count, digest.hexdigest(), now, now+RETENTION, now,
                    job["id"], job["lease_token"], now))
            if changed.rowcount:
                conn.execute("UPDATE report_export_reclamation SET next_check_at=?,claim_token=NULL WHERE token=?",
                             (now+RETENTION, job["lease_token"]))
                conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'report.export_ready',?)",
                             (job["creator_id"], job["tenant_id"], job["id"]))
    except (DistributionError, OSError, sqlite3.Error) as exc:
        code = exc.code if isinstance(exc, DistributionError) else "EXPORT_UNAVAILABLE"
        with transaction(path) as conn:
            conn.execute("""UPDATE report_export_jobs SET status='failed',error_code=?,updated_at=?
                WHERE id=? AND status='running' AND lease_token=?""", (code, int(clock()), job["id"], job["lease_token"]))
    finally:
        with transaction(path) as conn:
            conn.execute("UPDATE report_export_jobs SET lease_until=NULL WHERE id=? AND lease_token=? AND status IN ('ready','failed','cancelled')",
                         (job["id"], job["lease_token"]))
    return True


def reclamation_schema(conn):
    objects = {tuple(row) for row in conn.execute("SELECT name,type,tbl_name FROM sqlite_master WHERE name IN (?,?)",
               ("report_export_reclamation", "idx_report_reclamation_due"))}
    return (objects == {("report_export_reclamation", "table", "report_export_reclamation"),
                        ("idx_report_reclamation_due", "index", "report_export_reclamation")}
            and [row[1] for row in conn.execute("PRAGMA table_info(report_export_reclamation)")]
                == ["token", "next_check_at", "claim_token"]
            and [row[2] for row in conn.execute("PRAGMA index_info(idx_report_reclamation_due)")]
                == ["next_check_at", "token"])


def _reclaim_artifacts(folder, attempt, now):
    current = attempt["lease_token"] == attempt["token"]
    protected_until = (attempt["expires_at"] if current and attempt["status"] == "ready"
                       else attempt["started_at"]+LEASE_SECONDS+RETENTION)
    if current and attempt["status"] == "running":
        protected_until = max(protected_until, attempt["lease_until"] or 0)
    if protected_until > now:
        return 0, protected_until
    removed, retry_at = 0, None
    for suffix in ("part", "csv"):
        file = _artifact(folder, attempt["job_id"], attempt["token"], suffix)
        try:
            status = file.lstat()
            if (not stat.S_ISREG(status.st_mode) or getattr(status, "st_file_attributes", 0) & 0x400):
                due = now+RECLAIM_RETRY_SECONDS
            elif status.st_mtime > now-RETENTION:
                due = max(now+1, math.ceil(status.st_mtime+RETENTION))
            else:
                file.unlink()
                removed += 1
                continue
            retry_at = due if retry_at is None else min(retry_at, due)
        except FileNotFoundError:
            pass
        except OSError:
            due = now+RECLAIM_RETRY_SECONDS
            retry_at = due if retry_at is None else min(retry_at, due)
    return removed, retry_at


def cleanup(path=None, *, now=None):
    """Prioritize due registered files; keep a bounded historical safety sweep."""
    now = _now(now)
    try:
        folder = _root(path)
    except FileNotFoundError:
        return 0
    with transaction(path) as conn:
        due = conn.execute("""SELECT a.token,a.job_id,a.started_at,j.status,
            j.lease_token,j.lease_until,j.expires_at FROM report_export_reclamation q
            INDEXED BY idx_report_reclamation_due
            JOIN report_export_attempts a ON a.token=q.token
            JOIN report_export_jobs j ON j.id=a.job_id WHERE q.next_check_at<=?
            ORDER BY q.next_check_at,q.token LIMIT ?""", (now, RECLAIM_BATCH)).fetchall()
        claim = secrets.token_hex(16)
        conn.executemany("UPDATE report_export_reclamation SET next_check_at=?,claim_token=? WHERE token=?",
                         [(now+RECLAIM_RETRY_SECONDS, claim, row["token"]) for row in due])
        cursor = conn.execute("SELECT after_rowid FROM report_export_scan WHERE singleton=1").fetchone()[0]
        attempts = conn.execute("""SELECT a.rowid AS scan_id,a.token,a.job_id,a.started_at,j.status,
            j.lease_token,j.lease_until,j.expires_at FROM report_export_attempts a
            JOIN report_export_jobs j ON j.id=a.job_id WHERE a.rowid>? ORDER BY a.rowid LIMIT ?""",
                                (cursor, RECLAIM_BATCH)).fetchall()
        conn.execute("UPDATE report_export_scan SET after_rowid=? WHERE singleton=1",
                     (attempts[-1]["scan_id"] if len(attempts) == RECLAIM_BATCH else 0,))
    removed, outcomes, fallback = 0, [], []
    for attempt in due:
        count, retry_at = _reclaim_artifacts(folder, attempt, now)
        removed += count
        outcomes.append((attempt["token"], retry_at))
    due_tokens = {row["token"] for row in due}
    for attempt in attempts:
        if attempt["token"] in due_tokens:
            continue
        count, retry_at = _reclaim_artifacts(folder, attempt, now)
        removed += count
        if retry_at is not None:
            fallback.append((attempt["token"], retry_at))
    with transaction(path) as conn:
        for token, retry_at in outcomes:
            if retry_at is None:
                conn.execute("DELETE FROM report_export_reclamation WHERE token=? AND claim_token=?", (token, claim))
            else:
                conn.execute("UPDATE report_export_reclamation SET next_check_at=?,claim_token=NULL WHERE token=? AND claim_token=?",
                             (max(now+1, retry_at), token, claim))
        conn.executemany("INSERT OR IGNORE INTO report_export_reclamation(token,next_check_at) VALUES(?,?)", fallback)
    return removed
