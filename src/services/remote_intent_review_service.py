"""Keep no-ID and historical uncertainty visible; operator discoveries are not delete proofs."""
import hashlib
import hmac
import json
import re
import time

from src.db.distribution import DistributionError, read_connection
from src.db.transfer_remote_files import valid_ref


def _identity(identity):
    if not isinstance(identity, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identity) is None:
        raise DistributionError("INVALID_ARGUMENT", "远端操作编号无效")


def list_cases(path=None, *, before=None, limit=30):
    if type(limit) is not int or not 1 <= limit <= 100 or before is not None and (type(before) is not int or not 1 <= before <= 2**63-1):
        raise DistributionError("INVALID_ARGUMENT", "远端操作分页无效")
    with read_connection(path) as conn:
        rows = [dict(r) for r in conn.execute("""SELECT j.rowid AS sequence,j.id,j.owner_tenant_id AS tenant_id,
            j.cloud_name,j.account_id,j.updated_at,r.decision FROM transfer_jobs j
            LEFT JOIN transfer_intent_reviews r ON r.job_id=j.id
            WHERE j.status IN ('failed','reconciliation') AND j.stage IN ('remote_started','remote_done')
            AND NOT EXISTS(SELECT 1 FROM transfer_remote_files f WHERE f.job_id=j.id)
            AND NOT EXISTS(SELECT 1 FROM distribution_audit a WHERE a.target=j.id AND a.action='job.no_mutation_v1')
            AND (? IS NULL OR j.rowid<?) ORDER BY j.rowid DESC LIMIT ?""", (before,before,limit+1))]
    more, rows = len(rows)>limit,rows[:limit]
    for row in rows:
        row["sequence"] = str(row["sequence"])
        row["error_code"] = row["decision"] or "REMOTE_IDENTIFIERS_UNKNOWN"
    return {"items":rows,"next_before":rows[-1]["sequence"] if more else None}


def _detail(conn, identity, secret, now):
    _identity(identity)
    if not isinstance(secret, str) or len(secret)<32:
        raise DistributionError("INSECURE_CONFIGURATION", "核对安全配置未完成",503)
    job = conn.execute("SELECT * FROM transfer_jobs WHERE id=? AND stage IN ('remote_started','remote_done')",(identity,)).fetchone()
    if not job:
        raise DistributionError("NOT_FOUND", "远端操作不存在",404)
    job = dict(job)
    account = conn.execute("SELECT id,tenant_id,cloud_name,credential_generation,provider_subject,is_active,is_valid,account_name FROM cloud_accounts WHERE id=?",(job["account_id"],)).fetchone()
    account = dict(account) if account else None
    intent = conn.execute("SELECT * FROM transfer_remote_intents WHERE job_id=?",(identity,)).fetchone()
    intent = dict(intent) if intent else None
    receipts = [tuple(r) for r in conn.execute("SELECT id,ref_kind,file_ref,provenance FROM transfer_remote_files WHERE job_id=? ORDER BY id",(identity,))]
    review = conn.execute("SELECT * FROM transfer_intent_reviews WHERE job_id=?",(identity,)).fetchone()
    review = dict(review) if review else None
    lease = conn.execute("SELECT tenant_id,token,expires_at FROM agent_account_leases WHERE account_id=?",(job["account_id"],)).fetchone()
    lease = dict(lease) if lease else None
    current = bool(account and (account["tenant_id"],account["cloud_name"],account["credential_generation"],account["is_active"],account["is_valid"]) == (
        job["owner_tenant_id"],job["cloud_name"],job["credential_generation"],1,1) and
        (not intent or intent["provider_subject"] is None or intent["provider_subject"] == account["provider_subject"]))
    from src.services.transfer_orphan_service import obligations
    waiting = obligations(conn,identity)
    fingerprint = hashlib.sha256(json.dumps([job,account,intent,receipts],sort_keys=True,ensure_ascii=True).encode()).hexdigest()
    token = hmac.new(secret.encode(),json.dumps([fingerprint,review,lease,waiting],sort_keys=True).encode(),hashlib.sha256).hexdigest()
    return {"id":identity,"kind":"remote","tenant_id":job["owner_tenant_id"],"cloud_name":job["cloud_name"],"account_id":job["account_id"],
        "credential_generation":job["credential_generation"],"current_generation":account["credential_generation"] if account else None,
        "account_name":account["account_name"] if account else "账号不存在","account_busy":bool(lease and lease["expires_at"]>now),
        "waiting_count":waiting["count"],"waiting_reserved_points":waiting["reserved_points"],"locked_wallets":waiting["locked_wallets"],"success_allowed":False,"expected":token,
        "fingerprint":fingerprint,"locate_allowed":current,"receipt_count":len(receipts),"intent_recorded":intent is not None,
        "review":{k:review[k] for k in ("decision","reviewed_at")} if review else None}


def case_detail(identity,secret,path=None):
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        return _detail(conn,identity,secret,int(time.time()))


def reconcile_case(identity,data,secret,actor,key,path=None,now=None):
    _identity(identity)
    if (not isinstance(data,dict) or set(data)!={"expected","confirmation","reviewed","outcome","evidence","reason"}
            or data["confirmation"]!=identity or data["reviewed"] is not True or not isinstance(data["expected"],str)
            or not re.fullmatch(r"[0-9a-f]{64}",data["expected"])):
        raise DistributionError("EVIDENCE_REQUIRED","请核实对应物理账号及完整操作结果")
    if not isinstance(data["outcome"],str) or data["outcome"] not in {"keep","absent","locate"} or data["outcome"]!="locate" and data["evidence"] is not None:
        raise DistributionError("INVALID_ARGUMENT","远端操作核对结果无效")
    def work(conn,timestamp):
        current = _detail(conn,identity,secret,timestamp)
        if not hmac.compare_digest(current["expected"],data["expected"]):
            raise DistributionError("VERSION_CONFLICT","操作、账号或留证已变化，请刷新",409)
        if current["account_busy"]:
            raise DistributionError("ACCOUNT_BUSY","账号仍在执行操作",409)
        if data["outcome"]!="keep" and not current["locate_allowed"]:
            raise DistributionError("RESOURCE_OWNER_CHANGED","原物理账号或代际未核实",409)
        if data["outcome"]=="locate":
            evidence=data["evidence"]
            if (not isinstance(evidence,dict) or set(evidence)!={"file_ids","ref_kind","name"}
                    or not isinstance(evidence["file_ids"],list) or not 1<=len(evidence["file_ids"])<=100
                    or any(not valid_ref(v,evidence["ref_kind"]) for v in evidence["file_ids"])
                    or len(set(evidence["file_ids"]))!=len(evidence["file_ids"])
                    or not isinstance(evidence["name"],str) or len(evidence["name"])>1024
                    or evidence["ref_kind"]!=("path" if current["cloud_name"]=="百度网盘" else "id")):
                raise DistributionError("INVALID_ARGUMENT","请提供已核实的文件标识，不能使用根目录或猜测路径")
            intent=conn.execute("SELECT 1 FROM transfer_remote_intents WHERE job_id=?",(identity,)).fetchone()
            if not intent:
                # Historical backfill never invents the old physical account identity.
                conn.execute("INSERT INTO transfer_remote_intents VALUES(?,?,?,?,NULL,?)",(identity,current["tenant_id"],current["account_id"],current["credential_generation"],timestamp))
            count=conn.execute("SELECT count(*) FROM transfer_remote_files WHERE job_id=?",(identity,)).fetchone()[0]
            if count+len(evidence["file_ids"])>1000:
                raise DistributionError("INVALID_ARGUMENT","任务留证超过上限")
            for ref in evidence["file_ids"]:
                if not conn.execute("SELECT 1 FROM transfer_remote_files WHERE job_id=? AND ref_kind=? AND file_ref=?",(identity,evidence["ref_kind"],ref)).fetchone():
                    conn.execute("INSERT INTO transfer_remote_files(job_id,ref_kind,file_ref,provenance,name,created_at) VALUES(?,?,?,'listing_candidate',?,?)",
                        (identity,evidence["ref_kind"],ref,evidence["name"],timestamp))
        conn.execute("""INSERT INTO transfer_intent_reviews VALUES(?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET
            fingerprint=excluded.fingerprint,decision=excluded.decision,actor=excluded.actor,reviewed_at=excluded.reviewed_at""",
            (identity,current["fingerprint"],data["outcome"],actor,timestamp))
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'remote.intent_reviewed',?)",(actor,current["tenant_id"],identity))
        return {"id":identity,"kind":"remote","status":data["outcome"],"remaining_obligations":current["waiting_count"]}
    from src.services.distribution_admin_service import _operation
    return _operation(actor,key,"recovery.remote",identity,data["reason"],{k:v for k,v in data.items() if k!="reason"},work,path,now)
