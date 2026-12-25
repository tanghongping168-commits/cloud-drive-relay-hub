"""Bounded query leases and atomic reuse of existing remote-result posting."""
import hashlib
import json
import re
import secrets

from src.db.distribution import DistributionError, read_connection, transaction
from src.db import transfer_checkpoints as checkpoints, transfer_jobs as jobs
from src.services.distribution_limits_service import limit

MAX_ATTEMPTS = 8
LEASE_SECONDS = 180


def schema_present(conn):
    fields = {r["name"] for r in conn.execute("PRAGMA table_info(transfer_recovery_checks)")}
    return {"job_id", "status", "attempts", "next_probe_at", "lease_token", "lease_until",
            "snapshot_digest", "candidate_file_ids", "error_code", "updated_at"} <= fields


def _snapshot(conn, job):
    if job["cloud_name"] == "阿里云盘":
        from src.db import aliyun_transfer_receipts as native
        state = native.snapshot(conn, job)
        if state is None:
            raise DistributionError("INVALID_REMOTE_CHECKPOINT", "缺少阿里原生回执", 409)
        history = state["rows"]
        files = [dict(r) for r in conn.execute("""SELECT id,ref_kind,file_ref,provenance,created_at
            FROM transfer_remote_files WHERE job_id=? ORDER BY id LIMIT 1001""", (job["id"],))]
        wanted = {item["file_id"] for item in state["items"] if "file_id" in item}
        proved = {r["file_ref"] for r in files if r["ref_kind"] == "id" and r["provenance"] == "provider_response"}
        if len(files) > 1000 or not wanted <= proved:
            raise DistributionError("INVALID_REMOTE_CHECKPOINT", "阿里目标文件缺少原保存回执", 409)
    else:
        history = _cookie_history(conn, job)
        if job["cloud_name"] in checkpoints.TASK_ONLY_CLOUDS and [row["phase"] for row in history] != ["save_submitted"]:
            raise DistributionError("INVALID_REMOTE_CHECKPOINT", "原转存任务证据无效", 409)
        files = None
    account = conn.execute("SELECT provider_subject FROM cloud_accounts WHERE id=?", (job["account_id"],)).fetchone()
    intent = conn.execute("SELECT * FROM transfer_remote_intents WHERE job_id=?", (job["id"],)).fetchone()
    subject = intent["provider_subject"] if intent else None
    if ((files is not None or job["cloud_name"] in checkpoints.TASK_ONLY_CLOUDS) and not intent or intent and (
            intent["owner_tenant_id"],intent["account_id"],intent["credential_generation"],subject) != (
            job["owner_tenant_id"],job["account_id"],job["credential_generation"],account[0] if account else None)):
        raise DistributionError("INVALID_REMOTE_CHECKPOINT", "原物理账号留证发生变化", 409)
    content = [{key: job[key] for key in ("id", "owner_tenant_id", "account_id", "credential_generation", "cloud_name",
               "source_key", "title", "deadline", "status", "stage", "resource_id", "remote_result")}, history, subject, dict(intent) if intent else None]
    if files is not None:
        content.append(files)
    digest = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
    return digest, history, subject


def _cookie_history(conn, job):
    history = checkpoints.listing(conn, job["id"])
    if not history or [r["phase"] for r in history] != list(checkpoints.PHASES[:len(history)]):
        raise DistributionError("INVALID_REMOTE_CHECKPOINT", "任务留证不完整", 409)
    previous = None
    for entry in history:
        checkpoints._validated(entry["phase"], entry["evidence"])
        if (entry["owner_tenant_id"], entry["account_id"], entry["credential_generation"]) != (
                job["owner_tenant_id"], job["account_id"], job["credential_generation"]):
            raise DistributionError("INVALID_REMOTE_CHECKPOINT", "任务留证归属不符", 409)
        value = entry["evidence"]
        if previous and (previous["name"] != value["name"]
            or entry["phase"] == "saved" and previous["task_id"] != value["task_id"]
            or entry["phase"] == "share_prepared" and not set(value["file_ids"]).issubset(previous["file_ids"])
            or entry["phase"] in {"share_submitted", "share_completed"} and previous["file_ids"] != value["file_ids"]
            or entry["phase"] == "share_completed" and previous["task_id"] != value["task_id"]):
            raise DistributionError("INVALID_REMOTE_CHECKPOINT", "任务阶段证据冲突", 409)
        previous = value
    return history


def _active(conn, job_id, token, now):
    probe = conn.execute("SELECT * FROM transfer_recovery_checks WHERE job_id=? AND status='running' AND lease_token=? AND lease_until>?",
                         (job_id, token, now)).fetchone()
    job = conn.execute("SELECT * FROM transfer_jobs WHERE id=? AND status='reconciliation' AND stage='remote_started'", (job_id,)).fetchone()
    if not probe or not job or not jobs._owner_current(conn, job):
        raise DistributionError("RECOVERY_LEASE_LOST", "查询对象或执行权已变化", 409)
    try:
        digest = _snapshot(conn, job)[0]
    except (DistributionError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise DistributionError("RECOVERY_LEASE_LOST", "查询证据已变化", 409) from exc
    if digest != probe["snapshot_digest"]:
        raise DistributionError("RECOVERY_LEASE_LOST", "查询对象或执行权已变化", 409)
    return job, probe


def claim(path=None, *, now=None, platforms=None):
    now = jobs._now(now)
    from src.services.distribution_provider_policy import RECOVERY_PLATFORMS
    platforms = RECOVERY_PLATFORMS if platforms is None else tuple(
        name for name in RECOVERY_PLATFORMS if name in platforms
    )
    if not platforms:
        return None
    with transaction(path) as conn:
        jobs._recover(conn, now)
        conn.execute("""UPDATE transfer_recovery_checks SET status=CASE WHEN attempts>=8 THEN 'manual' ELSE 'ready' END,
            error_code='QUERY_LEASE_EXPIRED',lease_token=NULL,lease_until=NULL,next_probe_at=?,updated_at=?
            WHERE status='running' AND lease_until<=?""", (now+30, now, now))
        if conn.execute("SELECT 1 FROM transfer_recovery_checks WHERE status='running' AND lease_until>?", (now,)).fetchone():
            return None
        latest = conn.execute("SELECT MAX(updated_at) FROM transfer_recovery_checks").fetchone()[0]
        if latest is not None and latest > now - 15:
            return None
        caps = [limit(name, conn) for name in ("RUNNING_GLOBAL", "RUNNING_PER_CLOUD", "RUNNING_PER_OWNER_CLOUD")]
        rows = conn.execute("""SELECT j.* FROM transfer_jobs j LEFT JOIN transfer_recovery_checks p ON p.job_id=j.id
            WHERE j.status='reconciliation' AND j.stage='remote_started'
            AND j.cloud_name IN (SELECT value FROM json_each(?))
            AND (p.job_id IS NULL OR (p.status='ready' AND p.next_probe_at<=? AND p.attempts<8))
            AND ((j.cloud_name IN ('夸克网盘','UC网盘','迅雷网盘') AND EXISTS(SELECT 1 FROM transfer_checkpoints c WHERE c.job_id=j.id))
                OR (j.cloud_name='阿里云盘' AND EXISTS(SELECT 1 FROM aliyun_transfer_receipts a WHERE a.job_id=j.id AND a.phase='context')))
            AND EXISTS(SELECT 1 FROM cloud_accounts a JOIN tenants t ON t.id=a.tenant_id
                WHERE a.id=j.account_id AND a.tenant_id=j.owner_tenant_id AND a.cloud_name=j.cloud_name
                AND a.credential_generation=j.credential_generation AND a.is_active=1 AND a.is_valid=1 AND t.status='active')
            AND NOT EXISTS(SELECT 1 FROM agent_account_leases l WHERE l.account_id=j.account_id AND l.expires_at>?)
            AND (SELECT count(*) FROM transfer_jobs r WHERE r.status IN ('running','remote_done') AND r.lease_until>?)<?
            AND (SELECT count(*) FROM transfer_jobs r WHERE r.cloud_name=j.cloud_name AND r.status IN ('running','remote_done') AND r.lease_until>?)<?
            AND (SELECT count(*) FROM transfer_jobs r WHERE r.cloud_name=j.cloud_name AND r.owner_tenant_id=j.owner_tenant_id
                 AND r.status IN ('running','remote_done') AND r.lease_until>?)<?
            ORDER BY COALESCE(p.next_probe_at,0),j.created_at,j.id LIMIT 1""",
             (json.dumps(platforms, ensure_ascii=False), now, now, now, caps[0], now, caps[1], now, caps[2])).fetchall()
        if not rows:
            return None
        job = dict(rows[0])
        token = secrets.token_hex(32)
        try:
            digest, history, subject = _snapshot(conn, job)
        except (DistributionError, ValueError, TypeError, KeyError, RecursionError):
            conn.execute("""INSERT INTO transfer_recovery_checks(job_id,status,snapshot_digest,error_code,updated_at)
                VALUES(?,'manual','','INVALID_CHECKPOINT',?) ON CONFLICT(job_id) DO UPDATE SET
                status='manual',error_code='INVALID_CHECKPOINT',updated_at=excluded.updated_at""", (job["id"], now))
            return None
        conn.execute("""INSERT INTO transfer_recovery_checks(job_id,status,attempts,lease_token,lease_until,snapshot_digest,updated_at)
            VALUES(?,'running',1,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET status='running',attempts=attempts+1,
            lease_token=excluded.lease_token,lease_until=excluded.lease_until,snapshot_digest=excluded.snapshot_digest,updated_at=excluded.updated_at""",
            (job["id"], token, now+LEASE_SECONDS, digest, now))
        result = {**job, "recovery_token": token, "checkpoints": history, "expected_subject": subject}
        if job["cloud_name"] == "阿里云盘":
            from src.db.aliyun_transfer_receipts import snapshot
            result["native_receipts"] = snapshot(conn, job)
        return result


def assert_current(job, handle, path=None, *, now=None):
    now = jobs._now(now)
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        _active(conn, job["id"], job["recovery_token"], now)
        _account_lease(conn, job, handle, now)


def _account_lease(conn, job, handle, now):
    if (handle is None or (handle.tenant_id, handle.account_id, handle.generation) !=
        (job["owner_tenant_id"], job["account_id"], job["credential_generation"]) or not conn.execute("""SELECT 1 FROM agent_account_leases
            WHERE account_id=? AND tenant_id=? AND token=? AND expires_at>?""",
            (handle.account_id, handle.tenant_id, handle.lease, now)).fetchone()):
        raise DistributionError("RECOVERY_LEASE_LOST", "账号操作权已变化", 409)


def finish(job, code, path=None, *, now=None, candidates=(), retry=False, busy=False, result=None, handle=None):
    now = jobs._now(now)
    if not isinstance(code, str) or not re.fullmatch(r"[A-Z0-9_]{0,64}", code):
        raise ValueError("Invalid recovery code")
    # Reuse receipt validation for the candidate list; it must never contain paths/root.
    files = list(candidates)
    if files:
        checkpoints._validated("saved", {"task_id": "query", "file_ids": files, "name": "", "share_id": None})
    with transaction(path) as conn:
        current, probe = _active(conn, job["id"], job["recovery_token"], now)
        if handle is not None or result is not None:
            _account_lease(conn, current, handle, now)
        attempts = probe["attempts"] - int(busy)
        status = "ready" if retry and attempts < MAX_ATTEMPTS else "manual"
        if result is not None:
            result = jobs._validated_result(current, result)
            conn.execute("UPDATE transfer_jobs SET status='remote_done',stage='remote_done',remote_result=?,updated_at=? WHERE id=?",
                         (json.dumps(result, ensure_ascii=True), now, job["id"]))
            row = conn.execute("SELECT * FROM transfer_jobs WHERE id=?", (job["id"],)).fetchone()
            jobs._complete_remote(conn, row, result, now)
            status, code = "recovered", ""
            if jobs._waiting(conn, job["id"]):
                status, code = "manual", "SETTLEMENT_PENDING"
                conn.execute("UPDATE transfer_jobs SET status='reconciliation',error_code=? WHERE id=?", (code, job["id"]))
            conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES('worker',?,'job.remote_recovered',?)",
                         (job["owner_tenant_id"], job["id"]))
        delay = min(1800, 30 * 2**max(0, attempts-1))
        conn.execute("""UPDATE transfer_recovery_checks SET status=?,attempts=?,next_probe_at=?,candidate_file_ids=?,error_code=?,
            lease_token=NULL,lease_until=NULL,updated_at=? WHERE job_id=?""",
            (status, attempts, now+delay, json.dumps(files), code, now, job["id"]))


def public(conn, job_id):
    row = conn.execute("SELECT status,attempts,next_probe_at,candidate_file_ids,error_code,updated_at FROM transfer_recovery_checks WHERE job_id=?", (job_id,)).fetchone()
    if not row:
        return None
    return {**dict(row), "candidate_file_ids": json.loads(row["candidate_file_ids"])}


def abandon(job, path=None, *, now=None):
    with transaction(path) as conn:
        conn.execute("""UPDATE transfer_recovery_checks SET status='manual',error_code='QUERY_OBJECT_CHANGED',
            lease_token=NULL,lease_until=NULL,updated_at=? WHERE job_id=? AND status='running' AND lease_token=?""",
            (jobs._now(now), job["id"], job["recovery_token"]))
