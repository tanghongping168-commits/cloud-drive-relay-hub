"""Seven-day agent file retention with durable fences and no blind delete retries."""
import json
import re
import secrets
import time

from src.db.distribution import DistributionError,read_connection,transaction
from src.services.credential_vault import private_cloud_operation

RETENTION_SECONDS=7*86400
LEASE_SECONDS=300
ID_CLOUDS=frozenset({"夸克网盘","UC网盘","阿里云盘","迅雷网盘","光鸭云盘","悟空网盘","移动云盘"})


def targets(file_id):
    try:
        values=json.loads(file_id) if file_id.startswith("[") else [file_id]
        if not isinstance(values,list) or not 1<=len(values)<=100:
            return None
        if any(not isinstance(v,str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}",v) or v.lower() in {"0","root"} for v in values):
            return None
        if len(set(values))!=len(values):
            return None
        return values
    except (ValueError,TypeError,AttributeError):
        return None


def record_creation(conn,resource_id,job_id,now):
    if not conn.in_transaction:
        raise RuntimeError("Cleanup provenance requires the creation transaction")
    row=conn.execute("""SELECT r.*,a.provider_subject,j.remote_result FROM resources r
        JOIN cloud_accounts a ON a.id=r.account_id AND a.tenant_id=r.tenant_id
        JOIN transfer_jobs j ON j.id=? AND j.owner_tenant_id=r.tenant_id AND j.account_id=r.account_id
            AND j.credential_generation=r.credential_generation AND j.cloud_name=r.cloud_name AND j.status='remote_done'
        WHERE r.id=? AND r.tenant_id<>'MAIN'""",(job_id,resource_id)).fetchone()
    if not row or json.loads(row["remote_result"])["file_id"]!=row["file_id"]:
        raise DistributionError("CLEANUP_PROOF_INVALID","资源创建凭证不一致",409)
    conn.execute("""INSERT INTO resource_cleanup_proofs(resource_id,tenant_id,account_id,credential_generation,provider_subject,file_id,creation_job_id,created_at)
        VALUES(?,?,?,?,?,?,?,?)""",(resource_id,row["tenant_id"],row["account_id"],row["credential_generation"],row["provider_subject"],row["file_id"],job_id,now))


def _eligible(conn,resource_id,now,allowed_clouds,claimed=False):
    row=conn.execute("""SELECT p.*,r.cloud_name,r.origin_type,r.file_id AS current_file,r.account_id AS current_account,
        r.credential_generation AS current_generation,a.provider_subject AS current_subject,
        a.credential_generation AS account_generation,a.is_active,a.is_valid,t.status AS tenant_status
        FROM resource_cleanup_proofs p JOIN resources r ON r.id=p.resource_id AND r.tenant_id=p.tenant_id
        JOIN cloud_accounts a ON a.id=p.account_id AND a.tenant_id=p.tenant_id AND a.cloud_name=r.cloud_name
        JOIN tenants t ON t.id=p.tenant_id WHERE p.resource_id=? AND t.kind='agent'""",(resource_id,)).fetchone()
    if not row:return None,"NO_CREATION_PROOF",None
    ids=targets(row["file_id"])
    if row["cloud_name"] not in allowed_clouds or row["cloud_name"] not in ID_CLOUDS or not ids:
        return row,"CLOUD_DELETE_NOT_APPROVED",None
    if (row["origin_type"]!="relay" or row["current_file"]!=row["file_id"] or row["current_account"]!=row["account_id"]
            or row["current_generation"]!=row["credential_generation"] or row["account_generation"]!=row["credential_generation"]
            or not row["provider_subject"] or row["current_subject"]!=row["provider_subject"]):
        return row,"OWNER_OR_GENERATION_CHANGED",None
    if row["tenant_status"]!="active" or not row["is_active"] or not row["is_valid"]:
        return row,"ACCOUNT_UNAVAILABLE",None
    if not claimed and conn.execute("SELECT 1 FROM resource_cleanup_jobs WHERE resource_id=?",(resource_id,)).fetchone():
        return row,"ALREADY_TRACKED",None
    latest=conn.execute("SELECT MAX(updated_at) FROM deliveries WHERE resource_id=? AND status='succeeded'",(resource_id,)).fetchone()[0]
    if max(row["created_at"],latest or 0)>now-RETENTION_SECONDS:
        return row,"RETENTION_ACTIVE",None
    if conn.execute("SELECT 1 FROM deliveries WHERE resource_id=? AND (status IN ('pending','reconciliation') OR replay_until>?) LIMIT 1",(resource_id,now)).fetchone():
        return row,"LIVE_DELIVERY",None
    if conn.execute("SELECT 1 FROM transfer_jobs WHERE account_id=? AND status IN ('queued','running','remote_done','reconciliation') LIMIT 1",(row["account_id"],)).fetchone():
        return row,"LIVE_TRANSFER",None
    shares=conn.execute("SELECT file_id,expires_at,last_accessed_at FROM temp_share WHERE account_id=? AND status<>'deleted'",(row["account_id"],)).fetchall()
    for share in shares:
        share_ids=targets(share["file_id"])
        if share_ids is None:return row,"SHARED_OR_UNKNOWN_FILE_REFERENCE",None
        if not set(ids)&set(share_ids):continue
        expires=conn.execute("SELECT unixepoch(?)",(share["expires_at"],)).fetchone()[0]
        accessed=conn.execute("SELECT unixepoch(?)",(share["last_accessed_at"],)).fetchone()[0]
        if expires is None or accessed is None or expires>now or accessed>now-RETENTION_SECONDS:
            return row,"LIVE_TEMP_REFERENCE",None
    for other in conn.execute("""SELECT r.id,r.file_id FROM resources r WHERE r.account_id=? AND r.id<>?
        AND NOT EXISTS(SELECT 1 FROM resource_cleanup_jobs c WHERE c.resource_id=r.id AND c.status='deleted')""",(row["account_id"],resource_id)):
        other_ids=targets(other["file_id"])
        if other_ids is None or set(ids)&set(other_ids):return row,"SHARED_OR_UNKNOWN_FILE_REFERENCE",None
    return row,None,ids


def inspect_candidates(path=None,allowed_clouds=(),limit=50,now=None,after=0):
    if type(limit) is not int or not 1<=limit<=100 or type(after) is not int or not 0<=after<=2**63-1:
        raise DistributionError("INVALID_ARGUMENT","清理分页无效")
    now=int(time.time()) if now is None else int(now)
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        ids=[r[0] for r in conn.execute("SELECT resource_id FROM resource_cleanup_proofs WHERE resource_id>? ORDER BY resource_id LIMIT ?",(after,limit))]
        items=[]
        for resource_id in ids:
            row,reason,_=_eligible(conn,resource_id,now,allowed_clouds)
            items.append({"resource_id":resource_id,"tenant_id":row["tenant_id"] if row else None,"eligible":reason is None,"reason":reason})
        return {"items":items,"next_after":ids[-1] if len(ids)==limit else None,"retention_days":7}


def _recover(conn,now):
    # If a remote intent was committed, lease expiry is not proof of failure.
    conn.execute("""UPDATE resource_cleanup_jobs SET status='reconciliation',error_code='REMOTE_DELETE_UNKNOWN',lease_token=NULL,lease_until=NULL,updated_at=?
        WHERE status='running' AND stage='remote_started' AND lease_until<=?""",(now,now))
    conn.execute("DELETE FROM resource_cleanup_jobs WHERE status='running' AND stage='prepared' AND lease_until<=?",(now,))


def claim(path=None,allowed_clouds=(),now=None):
    now=int(time.time()) if now is None else int(now)
    with transaction(path) as conn:
        _recover(conn,now)
        if (conn.execute("SELECT 1 FROM resource_cleanup_jobs WHERE status='running' LIMIT 1").fetchone()
                or conn.execute("SELECT 1 FROM transfer_orphan_cleanup WHERE status='running' LIMIT 1").fetchone()):return None
        # Select by age before expensive reference checks; bounded per pass.
        after=conn.execute("SELECT after_resource_id FROM resource_cleanup_scan WHERE singleton=1").fetchone()[0]
        candidates=conn.execute("""SELECT p.resource_id FROM resource_cleanup_proofs p WHERE p.created_at<=? AND p.resource_id>?
            AND NOT EXISTS(SELECT 1 FROM resource_cleanup_jobs c WHERE c.resource_id=p.resource_id)
            AND NOT EXISTS(SELECT 1 FROM deliveries d WHERE d.resource_id=p.resource_id AND d.status='succeeded' AND d.updated_at>?)
            ORDER BY p.resource_id LIMIT 100""",(now-RETENTION_SECONDS,after,now-RETENTION_SECONDS)).fetchall()
        conn.execute("UPDATE resource_cleanup_scan SET after_resource_id=? WHERE singleton=1",(candidates[-1][0] if len(candidates)==100 else 0,))
        for candidate in candidates:
            row,reason,ids=_eligible(conn,candidate[0],now,allowed_clouds)
            if reason:continue
            if conn.execute("SELECT 1 FROM agent_account_leases WHERE account_id=? AND expires_at>?",(row["account_id"],now)).fetchone():continue
            token=secrets.token_hex(24)
            conn.execute("INSERT INTO resource_cleanup_jobs(resource_id,tenant_id,status,stage,lease_token,lease_until,created_at,updated_at) VALUES(?,?,'running','prepared',?,?,?,?)",(row["resource_id"],row["tenant_id"],token,now+LEASE_SECONDS,now,now))
            return {**dict(row),"lease_token":token,"targets":ids}
    return None


def _leased(conn,job,now):
    row=conn.execute("SELECT * FROM resource_cleanup_jobs WHERE resource_id=? AND lease_token=? AND lease_until>? AND status='running'",(job["resource_id"],job["lease_token"],now)).fetchone()
    if not row:raise DistributionError("CLEANUP_LEASE_LOST","清理租约已失效",409)
    return row


def run_one(path=None,allowed_clouds=(),*,clock=time.time,client_context=None):
    job=claim(path,allowed_clouds,int(clock()))
    if not job:return False
    try:
        if client_context is None:
            from src.services.agent_account_service import transfer_account_client
            client_context=transfer_account_client
        with client_context(job["tenant_id"],job["account_id"],path=path) as handle:
            now=int(clock())
            with transaction(path) as conn:
                _leased(conn,job,now)
                _,reason,_=_eligible(conn,job["resource_id"],now,allowed_clouds,claimed=True)
                lease=conn.execute("SELECT 1 FROM agent_account_leases WHERE tenant_id=? AND account_id=? AND token=? AND expires_at>?",(job["tenant_id"],job["account_id"],handle.lease,now)).fetchone()
                if reason or not lease or handle.generation!=job["credential_generation"]:
                    raise DistributionError("CLEANUP_NOT_SAFE","清理条件已变化",409)
                conn.execute("UPDATE resource_cleanup_jobs SET stage='remote_started',updated_at=? WHERE resource_id=?",(now,job["resource_id"]))
            with private_cloud_operation():
                delete=getattr(handle.client,"delete_owned_files",handle.client.del_file)
                deleted=delete(job["targets"])
            if deleted is not True:
                raise DistributionError("REMOTE_DELETE_UNKNOWN","删除结果待核对",409)
            with transaction(path) as conn:
                _leased(conn,job,int(clock()))
                _deleted(conn,job,"cleanup-worker",int(clock()))
    except Exception:
        # No exception text: adapters may include private URLs/credentials.
        with transaction(path) as conn:
            row=conn.execute("SELECT status,stage,lease_token FROM resource_cleanup_jobs WHERE resource_id=?",(job["resource_id"],)).fetchone()
            if row and row["status"]=='running' and row["lease_token"]==job["lease_token"]:
                if row["stage"]=='prepared':
                    conn.execute("DELETE FROM resource_cleanup_jobs WHERE resource_id=?",(job["resource_id"],))
                else:
                    conn.execute("UPDATE resource_cleanup_jobs SET status='reconciliation',error_code='REMOTE_DELETE_UNKNOWN',lease_token=NULL,lease_until=NULL,updated_at=? WHERE resource_id=?",(int(clock()),job["resource_id"]))
    return True


def _deleted(conn,job,actor,now):
    conn.execute("UPDATE resource_cleanup_jobs SET status='deleted',stage='remote_done',lease_token=NULL,lease_until=NULL,updated_at=? WHERE resource_id=?",(now,job["resource_id"]))
    conn.execute("UPDATE resources SET health_status='bad',is_replaced=0 WHERE id=? AND tenant_id=?",(job["resource_id"],job["tenant_id"]))
    conn.execute("UPDATE temp_share SET status='deleted',deleted_at=datetime(?,'unixepoch') WHERE tenant_id=? AND account_id=? AND file_id=?",(now,job["tenant_id"],job["account_id"],job["file_id"]))
    conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'resource.cleaned',?)",(actor,job["tenant_id"],str(job["resource_id"])))


def resolve(resource_id,actor,confirmed_deleted,path=None,now=None):
    now=int(time.time()) if now is None else int(now)
    with transaction(path) as conn:
        return _resolve(conn,resource_id,actor,confirmed_deleted,now)


def _resolve(conn,resource_id,actor,confirmed_deleted,now):
    if not conn.in_transaction:
        raise RuntimeError("Cleanup recovery requires the caller's transaction")
    if (type(resource_id) is not int or not 1<=resource_id<=2**63-1 or type(confirmed_deleted) is not bool
            or not isinstance(actor,str) or not 4<=len(actor)<=128 or not actor.isascii() or any(ord(c)<33 for c in actor)):
        raise DistributionError("INVALID_ARGUMENT","核对参数无效")
    row=conn.execute("""SELECT p.*,c.status FROM resource_cleanup_proofs p JOIN resource_cleanup_jobs c ON c.resource_id=p.resource_id
        WHERE p.resource_id=?""",(resource_id,)).fetchone()
    if row and row["status"]=='deleted' and confirmed_deleted:return {"status":"deleted"}
    if not row or row["status"]!='reconciliation':raise DistributionError("INVALID_TRANSITION","任务不在待核对状态",409)
    if confirmed_deleted:
        _deleted(conn,row,actor,now)
    else:
        conn.execute("DELETE FROM resource_cleanup_jobs WHERE resource_id=?",(resource_id,))
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'resource.cleanup_not_deleted',?)",(actor,row["tenant_id"],str(resource_id)))
    return {"status":"deleted" if confirmed_deleted else "released"}
