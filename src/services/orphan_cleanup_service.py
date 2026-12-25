"""Execute explicitly reviewed orphan cleanup using the existing worker/account lease."""
import secrets
import time

from src.db.distribution import DistributionError, transaction
from src.services.agent_cleanup_service import ID_CLOUDS
from src.services.credential_vault import private_cloud_operation
from src.services.transfer_orphan_service import snapshot, CONFIRMED_DELETE_CLOUDS, APPROVAL_SECONDS


def _recover(conn, now):
    conn.execute("""UPDATE transfer_orphan_cleanup SET status=CASE WHEN stage='remote_started' THEN 'reconciliation' ELSE 'ready' END,
        error_code=CASE WHEN stage='remote_started' THEN 'REMOTE_DELETE_UNKNOWN' ELSE '' END,
        lease_token=NULL,lease_until=NULL,updated_at=? WHERE status='running' AND lease_until<=?""", (now, now))


def claim(path=None, allowed_clouds=(), *, now=None):
    timestamp = int(time.time() if now is None else now)
    allowed = sorted(set(allowed_clouds) & ID_CLOUDS & CONFIRMED_DELETE_CLOUDS)
    if not allowed:
        return None
    with transaction(path) as conn:
        _recover(conn, timestamp)
        if conn.execute("SELECT 1 FROM resource_cleanup_jobs WHERE status='running'").fetchone() or conn.execute("SELECT 1 FROM transfer_orphan_cleanup WHERE status='running'").fetchone():
            return None
        placeholders = ",".join("?" for _ in allowed)
        candidates = conn.execute("""SELECT c.file_record_id,c.approval_fingerprint,v.reviewed_at,v.decision FROM transfer_orphan_cleanup c
            JOIN transfer_remote_files f ON f.id=c.file_record_id JOIN transfer_jobs j ON j.id=f.job_id
            JOIN transfer_orphan_reviews v ON v.file_record_id=c.file_record_id
            WHERE c.status='ready' AND j.cloud_name IN ("""+placeholders+") ORDER BY c.file_record_id LIMIT 100",allowed).fetchall()
        for candidate in candidates:
            record, _, reasons, _, fingerprint, _ = snapshot(conn, str(candidate[0]), timestamp)
            if record["cloud_name"] not in allowed_clouds or record["cloud_name"] not in ID_CLOUDS:
                continue
            if reasons or fingerprint != candidate[1] or candidate["decision"]!="cleanup" or candidate["reviewed_at"]+APPROVAL_SECONDS<timestamp:
                # Any post-approval reference/owner change needs a fresh operator review.
                conn.execute("UPDATE transfer_orphan_cleanup SET status='cancelled',error_code='ORPHAN_APPROVAL_STALE',updated_at=? WHERE file_record_id=?", (timestamp, candidate[0]))
                continue
            token = secrets.token_hex(24)
            conn.execute("UPDATE transfer_orphan_cleanup SET status='running',lease_token=?,lease_until=?,updated_at=? WHERE file_record_id=?", (token, timestamp+300, timestamp, candidate[0]))
            return {**record, "lease_token": token, "approval_fingerprint": fingerprint}
    return None


def _leased(conn, job, now):
    row = conn.execute("SELECT * FROM transfer_orphan_cleanup WHERE file_record_id=? AND status='running' AND lease_token=? AND lease_until>?",
                       (job["id"], job["lease_token"], now)).fetchone()
    if not row:
        raise DistributionError("CLEANUP_LEASE_LOST", "孤儿文件清理执行权已变化", 409)
    return row


def run_one(path=None, allowed_clouds=(), *, clock=None, client_context=None):
    clock = time.time if clock is None else clock
    job = claim(path, allowed_clouds, now=int(clock()))
    if not job:
        return False
    try:
        if client_context is None:
            from src.services.agent_account_service import transfer_account_client
            client_context = transfer_account_client
        with client_context(job["tenant_id"], job["account_id"], path=path) as handle:
            delete = getattr(handle.client, "delete_owned_files", None)
            if not callable(delete):
                raise DistributionError("ORPHAN_NOT_SAFE", "该平台尚无确认完成的精确删除接口", 409)
            now = int(clock())
            with transaction(path) as conn:
                _leased(conn, job, now)
                _, _, reasons, _, fingerprint, _ = snapshot(conn, str(job["id"]), now, own_lease=handle.lease)
                lease = conn.execute("SELECT 1 FROM agent_account_leases WHERE tenant_id=? AND account_id=? AND token=? AND expires_at>?",
                    (job["tenant_id"], job["account_id"], handle.lease, now)).fetchone()
                approval=conn.execute("SELECT decision,reviewed_at FROM transfer_orphan_reviews WHERE file_record_id=?",(job["id"],)).fetchone()
                if (reasons or fingerprint != job["approval_fingerprint"] or not lease or handle.generation != job["credential_generation"]
                        or not approval or approval["decision"]!="cleanup" or approval["reviewed_at"]+APPROVAL_SECONDS<now):
                    raise DistributionError("ORPHAN_NOT_SAFE", "文件归属、引用或账号租约已变化", 409)
                conn.execute("UPDATE transfer_orphan_cleanup SET stage='remote_started',updated_at=? WHERE file_record_id=?", (now, job["id"]))
            with private_cloud_operation():
                # Never fall back to an adapter's broad legacy cleanup helper.
                if delete([job["file_ref"]]) is not True:
                    raise DistributionError("REMOTE_DELETE_UNKNOWN", "删除结果需核对", 409)
            with transaction(path) as conn:
                _leased(conn, job, int(clock()))
                conn.execute("UPDATE transfer_orphan_cleanup SET status='deleted',stage='remote_done',lease_token=NULL,lease_until=NULL,error_code='',updated_at=? WHERE file_record_id=?", (int(clock()), job["id"]))
                conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES('cleanup-worker',?,'orphan.deleted',?)", (job["tenant_id"], str(job["id"])))
    except Exception:
        with transaction(path) as conn:
            row = conn.execute("SELECT status,stage,lease_token FROM transfer_orphan_cleanup WHERE file_record_id=?", (job["id"],)).fetchone()
            if row and row["status"] == "running" and row["lease_token"] == job["lease_token"]:
                conn.execute("UPDATE transfer_orphan_cleanup SET status=?,error_code=?,lease_token=NULL,lease_until=NULL,updated_at=? WHERE file_record_id=?",
                    ("reconciliation" if row["stage"] == "remote_started" else "cancelled", "REMOTE_DELETE_UNKNOWN" if row["stage"] == "remote_started" else "ORPHAN_PREPARATION_FAILED", int(clock()), job["id"]))
    return True
