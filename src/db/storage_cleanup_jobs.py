"""Persistent manual MAIN storage cleanup requests, claimed by the scheduler."""
import json
import re
import time

from src.db.distribution import DistributionError, read_connection, transaction


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS storage_cleanup_runs (
        sequence INTEGER PRIMARY KEY AUTOINCREMENT,
        request_key TEXT NOT NULL UNIQUE,
        scope TEXT NOT NULL CHECK(scope IN ('all','temp_shares')),
        status TEXT NOT NULL CHECK(status IN ('queued','running','success','partial','failed','disabled','interrupted')),
        requested_at INTEGER NOT NULL,
        finished_at INTEGER,
        result TEXT
    )""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS storage_cleanup_one_active
        ON storage_cleanup_runs((1)) WHERE status IN ('queued','running')""")


def _public(row):
    if row is None:
        return None
    return {"id": row["sequence"], "scope": row["scope"], "status": row["status"], "requested_at": row["requested_at"],
            "finished_at": row["finished_at"], "result": json.loads(row["result"]) if row["result"] else None}


def submit(key, scope, path=None):
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        raise DistributionError("INVALID_ARGUMENT", "缺少有效的清理请求编号")
    with transaction(path) as conn:
        row = conn.execute("SELECT * FROM storage_cleanup_runs WHERE request_key=?", (key,)).fetchone()
        if row:
            if row["scope"] != scope:
                raise DistributionError("STORAGE_CLEANUP_KEY_CONFLICT", "清理请求编号已用于其他操作", 409)
            return _public(row)
        if conn.execute("SELECT 1 FROM storage_cleanup_runs WHERE status IN ('queued','running')").fetchone():
            raise DistributionError("STORAGE_CLEANUP_BUSY", "已有清理任务，请查看其状态", 409)
        sequence = conn.execute("""INSERT INTO storage_cleanup_runs(request_key,scope,status,requested_at)
            VALUES(?,?,'queued',?)""", (key, scope, int(time.time()))).lastrowid
        return _public(conn.execute("SELECT * FROM storage_cleanup_runs WHERE sequence=?", (sequence,)).fetchone())


def latest(path=None):
    with read_connection(path) as conn:
        return _public(conn.execute("SELECT * FROM storage_cleanup_runs ORDER BY sequence DESC LIMIT 1").fetchone())


def claim(path=None):
    with read_connection(path) as conn:
        if not conn.execute("SELECT 1 FROM storage_cleanup_runs WHERE status IN ('queued','running')").fetchone():
            return None
    with transaction(path) as conn:
        # Caller owns the operation lock. A running row can only be from an interrupted process.
        if conn.execute("""UPDATE storage_cleanup_runs SET status='interrupted',finished_at=?
            WHERE status='running'""", (int(time.time()),)).rowcount:
            return None
        row = conn.execute("SELECT sequence,scope FROM storage_cleanup_runs WHERE status='queued'").fetchone()
        if row:
            conn.execute("UPDATE storage_cleanup_runs SET status='running' WHERE sequence=?", (row[0],))
            return row[0], row[1]
        return None


def finish(sequence, result, path=None):
    with transaction(path) as conn:
        conn.execute("""UPDATE storage_cleanup_runs SET status=?,finished_at=?,result=?
            WHERE sequence=? AND status='running'""",
                     (result["status"], int(time.time()), json.dumps(result), sequence))
