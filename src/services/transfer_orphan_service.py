"""Review saved objects without replaying transfers or changing past receipts."""
import hashlib
import hmac
import json
import os
import re
import time

from src.db.distribution import DistributionError, read_connection
from src.db.transfer_remote_files import valid_ref
from src.services.agent_cleanup_service import ID_CLOUDS, RETENTION_SECONDS
from src.utils.remote_file_refs import valid_result_reference

MAX_REFERENCES = 1000
MAX_REFERENCE_BYTES = 16 * 1024 * 1024
CONFIRMED_DELETE_CLOUDS = frozenset({"夸克网盘", "UC网盘"})
APPROVAL_SECONDS = 900


def _identity(identity):
    if (not isinstance(identity, str) or not identity.isascii() or not identity.isdigit()
            or len(identity) > 19 or not 1 <= int(identity) <= 2**63-1):
        raise DistributionError("INVALID_ARGUMENT", "保存留证编号无效")
    return int(identity)


def _settings():
    from flask import current_app, has_app_context
    return {**os.environ, **dict(current_app.config)} if has_app_context() else dict(os.environ)


def _approved(settings):
    raw = settings.get("DISTRIBUTION_CLEANUP_APPROVED_CLOUDS", "")
    if not isinstance(raw, str):
        return set()
    values = {v.strip() for v in raw.split(",") if v.strip()}
    return values & CONFIRMED_DELETE_CLOUDS if values <= ID_CLOUDS else set()


def _refs(raw, kind, cloud):
    if not valid_result_reference(raw, cloud):
        return None
    try:
        values = json.loads(raw) if raw.startswith("[") else raw.split(",") if cloud == "迅雷网盘" else [raw]
        if not isinstance(values, list) or not 1 <= len(values) <= 1000 or any(not valid_ref(v, kind) for v in values) or len(set(values))!=len(values):
            return None
        return values
    except (ValueError, TypeError, RecursionError):
        return None


def _overlaps(target, values, kind):
    if kind == "id":
        return target in values
    return any(target == other or target.startswith(other+"/") or other.startswith(target+"/") for other in values)


def obligations(conn, job_id):
    row = conn.execute("""SELECT count(*),COALESCE(SUM(CASE WHEN p.status='reserved' THEN p.cost_points ELSE 0 END),0),
        COALESCE(MAX(CASE WHEN w.locked_reason IS NOT NULL AND w.locked_reason<>'' THEN 1 ELSE 0 END),0)
        FROM deliveries d LEFT JOIN point_reservations p ON p.id=d.id LEFT JOIN wallets w ON w.tenant_id=d.request_tenant_id
        WHERE d.transfer_job_id=? AND d.status IN ('pending','reconciliation')""", (job_id,)).fetchone()
    if type(row[1]) is not int or row[1] < 0:
        raise DistributionError("LEDGER_INCONSISTENT", "相关冻结数据需要核对",409)
    return {"count":row[0],"reserved_points":str(row[1]),"locked_wallets":bool(row[2])}


def snapshot(conn, identity, now, *, own_lease=None):
    """Bounded local reference graph. Missing/unknown references never authorize deletion."""
    record = conn.execute("""SELECT f.*,i.owner_tenant_id AS tenant_id,i.account_id,i.credential_generation,
        i.provider_subject,j.cloud_name,j.status AS job_status,j.stage AS job_stage,j.resource_id,j.updated_at AS job_updated_at
        FROM transfer_remote_files f JOIN transfer_remote_intents i ON i.job_id=f.job_id
        JOIN transfer_jobs j ON j.id=f.job_id WHERE f.id=?""", (_identity(identity),)).fetchone()
    if not record:
        raise DistributionError("NOT_FOUND", "保存留证不存在", 404)
    record = dict(record)
    account = conn.execute("""SELECT a.id,a.tenant_id,a.cloud_name,a.credential_generation,a.provider_subject,
        a.account_name,a.is_active,a.is_valid,t.status AS tenant_status,t.kind AS tenant_kind
        FROM cloud_accounts a JOIN tenants t ON t.id=a.tenant_id WHERE a.id=?""", (record["account_id"],)).fetchone()
    account = dict(account) if account else None
    reasons, references, evidence = [], [], []
    def block(code):
        if code not in reasons:
            reasons.append(code)
    identity_current = bool(account and record["provider_subject"] and (
        account["tenant_id"], account["cloud_name"], account["credential_generation"], account["provider_subject"],
        account["is_active"], account["is_valid"], account["tenant_status"]) == (
        record["tenant_id"], record["cloud_name"], record["credential_generation"], record["provider_subject"], 1, 1, "active"))
    if not identity_current:
        block("ORPHAN_OWNER_UNPROVEN")
    duplicates = [r[0] for r in conn.execute("SELECT id FROM cloud_accounts WHERE cloud_name=? AND provider_subject=? AND id<>? LIMIT 2",
        (record["cloud_name"], record["provider_subject"], record["account_id"]))] if record["provider_subject"] else []
    if duplicates:
        block("ORPHAN_DUPLICATE_ACCOUNT")
    lease = conn.execute("SELECT tenant_id,token,expires_at FROM agent_account_leases WHERE account_id=?", (record["account_id"],)).fetchone()
    lease = dict(lease) if lease else None
    if lease and lease["expires_at"] > now and lease["token"] != own_lease:
        block("ORPHAN_ACCOUNT_BUSY")
    if record["job_status"] not in {"failed", "succeeded", "reconciliation"}:
        block("ORPHAN_JOB_ACTIVE")
    waiting = [dict(r) for r in conn.execute("SELECT id,status,updated_at FROM deliveries WHERE transfer_job_id=? AND status IN ('pending','reconciliation') LIMIT 2", (record["job_id"],))]
    if waiting:
        block("ORPHAN_OBLIGATIONS_PENDING")
    active = [dict(r) for r in conn.execute("SELECT id,status,stage,updated_at FROM transfer_jobs WHERE account_id=? AND id<>? AND status IN ('queued','running','remote_done','reconciliation') LIMIT 2",
        (record["account_id"], record["job_id"]))]
    if active:
        block("ORPHAN_OTHER_TRANSFER_ACTIVE")
    if record["ref_kind"] != "id" or record["provenance"] != "provider_response":
        block("ORPHAN_NOT_DELETE_PROOF")
    if record["tenant_id"] == "MAIN":
        block("ORPHAN_MAIN_PROTECTED")
    if record["created_at"] > now - RETENTION_SECONDS:
        block("ORPHAN_RETENTION_ACTIVE")
    adopted = [dict(r) for r in conn.execute("""SELECT v.file_record_id,v.resource_id FROM transfer_orphan_reviews v
        JOIN transfer_remote_files f ON f.id=v.file_record_id WHERE f.job_id=? AND f.id<>? AND v.decision='adopt' LIMIT 2""",
        (record["job_id"], record["id"]))]
    if adopted:
        block("ORPHAN_REFERENCED")
        references.extend({"kind":"adopted_share","id":str(r["resource_id"])} for r in adopted)
    queries = (
        ("resource", "SELECT id,file_id FROM resources WHERE account_id=? ORDER BY id LIMIT ?"),
        ("temporary_share", "SELECT id,file_id FROM temp_share WHERE account_id=? ORDER BY id LIMIT ?"),
        ("other_receipt", "SELECT f.id,f.file_ref AS file_id,f.ref_kind FROM transfer_remote_files f JOIN transfer_remote_intents i ON i.job_id=f.job_id WHERE i.account_id=? AND f.job_id<>? ORDER BY f.id LIMIT ?"),
        ("remote_result", "SELECT id,remote_result FROM transfer_jobs WHERE account_id=? AND id<>? AND remote_result IS NOT NULL ORDER BY id LIMIT ?"),
        ("checkpoint", "SELECT c.job_id AS id,c.evidence FROM transfer_checkpoints c JOIN transfer_jobs j ON j.id=c.job_id WHERE j.account_id=? AND c.job_id<>? ORDER BY c.job_id,c.phase LIMIT ?"),
        ("query_candidate", "SELECT p.job_id AS id,p.candidate_file_ids AS file_id FROM transfer_recovery_checks p JOIN transfer_jobs j ON j.id=p.job_id WHERE j.account_id=? AND p.job_id<>? AND p.candidate_file_ids<>'[]' ORDER BY p.job_id LIMIT ?"),
    )
    remaining_bytes = MAX_REFERENCE_BYTES
    for category, query in queries:
        args = (record["account_id"], record["job_id"], MAX_REFERENCES+1) if category in {"other_receipt", "remote_result", "checkpoint", "query_candidate"} else (record["account_id"], MAX_REFERENCES+1)
        rows = []
        for raw in conn.execute(query, args):
            value = dict(raw)
            size = len(json.dumps(value, ensure_ascii=True, separators=(",", ":")).encode("ascii"))
            if len(rows) >= MAX_REFERENCES or size > remaining_bytes:
                block("ORPHAN_REFERENCE_LIMIT")
                evidence.append((category, "REFERENCE_BUDGET_EXCEEDED"))
                break
            rows.append(value)
            remaining_bytes -= size
        evidence.append((category, rows))
        for row in rows[:MAX_REFERENCES]:
            try:
                if category == "remote_result":
                    values = _refs(json.loads(row["remote_result"])["file_id"], record["ref_kind"], record["cloud_name"])
                elif category == "checkpoint":
                    value = json.loads(row["evidence"])["file_ids"]
                    values = [] if value is None else value
                    if not isinstance(values, list) or any(not valid_ref(v, record["ref_kind"]) for v in values):
                        values = None
                elif category == "other_receipt":
                    values = [row["file_id"]] if row["ref_kind"] == record["ref_kind"] else None
                else:
                    values = _refs(row["file_id"], record["ref_kind"], record["cloud_name"])
            except (ValueError, KeyError, TypeError, RecursionError):
                values = None
            if values is None:
                block("ORPHAN_REFERENCE_UNKNOWN")
            elif _overlaps(record["file_ref"], values, record["ref_kind"]):
                block("ORPHAN_REFERENCED")
                if len(references) < 20:
                    references.append({"kind": category, "id": str(row["id"])})
    content = [record, account, duplicates, waiting, active, evidence, adopted, obligations(conn,record["job_id"])]
    fingerprint = hashlib.sha256(json.dumps(content, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()
    return record, account, reasons, references, fingerprint, lease


def _detail(conn, identity, secret, now, settings):
    if not isinstance(secret, str) or len(secret) < 32:
        raise DistributionError("INSECURE_CONFIGURATION", "核对安全配置未完成", 503)
    record, account, reasons, refs, fingerprint, lease = snapshot(conn, identity, now)
    review = conn.execute("SELECT * FROM transfer_orphan_reviews WHERE file_record_id=?", (int(identity),)).fetchone()
    cleanup = conn.execute("SELECT * FROM transfer_orphan_cleanup WHERE file_record_id=?", (int(identity),)).fetchone()
    review, cleanup = dict(review) if review else None, dict(cleanup) if cleanup else None
    token = hmac.new(secret.encode(), json.dumps([fingerprint, review, cleanup, lease], sort_keys=True).encode(), hashlib.sha256).hexdigest()
    adopt_blockers = set(reasons) - {"ORPHAN_RETENTION_ACTIVE", "ORPHAN_NOT_DELETE_PROOF", "ORPHAN_MAIN_PROTECTED"}
    group = [r[0] for r in conn.execute("SELECT file_ref FROM transfer_remote_files WHERE job_id=? AND ref_kind=? ORDER BY id",(record["job_id"],record["ref_kind"]))]
    money = obligations(conn,record["job_id"])
    return {"id": str(identity), "kind": "orphan", "job_id": record["job_id"], "tenant_id": record["tenant_id"],
        "account_id": record["account_id"], "cloud_name": record["cloud_name"], "credential_generation": record["credential_generation"],
        "current_generation": account["credential_generation"] if account else None, "account_name": account["account_name"] if account else "账号不存在",
        "file_id": record["file_ref"], "file_group": group, "ref_kind": record["ref_kind"], "provenance": record["provenance"], "created_at": record["created_at"],
        "updated_at": (cleanup or {}).get("updated_at", record["created_at"]), "expected": token, "fingerprint": fingerprint,
        "reasons": reasons, "references": refs, "review": {k: review[k] for k in ("decision", "reviewed_at")} if review else None,
        "review_current": bool(review and review["fingerprint"] == fingerprint), "cleanup_status": cleanup["status"] if cleanup else None,
        "cleanup_approval_expires_at": review["reviewed_at"]+APPROVAL_SECONDS if review and review["decision"]=="cleanup" else None,
        "cleanup_error": cleanup["error_code"] if cleanup else "",
        "cleanup_allowed": not reasons and record["cloud_name"] in _approved(settings) and (not cleanup or cleanup["status"]=="cancelled"),
        "adopt_allowed": not adopt_blockers and (not cleanup or cleanup["status"] in {"ready","cancelled"}),
        "absent_allowed": not (set(reasons) & {"ORPHAN_OWNER_UNPROVEN", "ORPHAN_DUPLICATE_ACCOUNT", "ORPHAN_REFERENCED", "ORPHAN_REFERENCE_UNKNOWN", "ORPHAN_REFERENCE_LIMIT", "ORPHAN_OTHER_TRANSFER_ACTIVE", "ORPHAN_JOB_ACTIVE", "ORPHAN_OBLIGATIONS_PENDING"}),
        "account_busy": bool(lease and lease["expires_at"] > now), "waiting_count": money["count"],
        "waiting_reserved_points": money["reserved_points"], "locked_wallets": money["locked_wallets"], "success_allowed": False}


def case_detail(identity, secret, path=None, *, now=None, settings=None):
    timestamp = int(time.time() if now is None else now)
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        deadline = time.monotonic()+2
        conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        return _detail(conn, identity, secret, timestamp, _settings() if settings is None else settings)


def list_cases(path=None, *, before=None, limit=30):
    if type(limit) is not int or not 1 <= limit <= 100 or before is not None and (type(before) is not int or not 1 <= before <= 2**63-1):
        raise DistributionError("INVALID_ARGUMENT", "保存留证分页无效")
    # List the evidence inventory, including protected and reviewed objects. Do not
    # silently hide an object merely because it once received a manual decision.
    with read_connection(path) as conn:
        rows = [dict(r) for r in conn.execute("""SELECT f.id,i.owner_tenant_id AS tenant_id,j.cloud_name,i.account_id,
            f.file_ref,f.provenance,f.created_at AS updated_at,r.decision,c.status AS cleanup_status
            FROM transfer_remote_files f JOIN transfer_remote_intents i ON i.job_id=f.job_id JOIN transfer_jobs j ON j.id=f.job_id
            LEFT JOIN transfer_orphan_reviews r ON r.file_record_id=f.id LEFT JOIN transfer_orphan_cleanup c ON c.file_record_id=f.id
            WHERE (? IS NULL OR f.id<?) ORDER BY f.id DESC LIMIT ?""", (before, before, limit+1))]
    more, rows = len(rows) > limit, rows[:limit]
    for row in rows:
        row["id"] = row["sequence"] = str(row["id"])
        row["error_code"] = row["cleanup_status"] or row["decision"] or "ORPHAN_NOT_REVIEWED"
    return {"items": rows, "next_before": rows[-1]["id"] if more else None}


def reconcile_case(identity, data, secret, actor, key, path=None, now=None, *, settings=None):
    _identity(identity)
    if (not isinstance(data, dict) or set(data) != {"expected", "confirmation", "reviewed", "outcome", "evidence", "reason"}
            or data["confirmation"] != identity or data["reviewed"] is not True or not isinstance(data["expected"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", data["expected"])):
        raise DistributionError("EVIDENCE_REQUIRED", "请在对应物理账号核实文件、引用与对象编号")
    outcome = data["outcome"]
    if not isinstance(outcome, str) or outcome not in {"keep", "absent", "adopt", "cleanup", "deleted", "not_deleted"} or (outcome != "adopt" and data["evidence"] is not None):
        raise DistributionError("INVALID_ARGUMENT", "请选择完整核对结果")
    settings = _settings() if settings is None else settings
    def work(conn, timestamp):
        current = _detail(conn, identity, secret, timestamp, settings)
        if not hmac.compare_digest(current["expected"], data["expected"]):
            raise DistributionError("VERSION_CONFLICT", "文件归属、引用或核对状态已变化，请刷新", 409)
        cleanup = conn.execute("SELECT * FROM transfer_orphan_cleanup WHERE file_record_id=?", (int(identity),)).fetchone()
        if current["account_busy"] or cleanup and cleanup["status"] == "running":
            raise DistributionError("ACCOUNT_BUSY", "账号或文件仍在执行操作", 409)
        if cleanup and cleanup["status"] == "deleted" and outcome not in {"keep", "absent"}:
            raise DistributionError("INVALID_TRANSITION", "该留证文件已确认删除", 409)
        if cleanup and cleanup["status"] == "reconciliation" and outcome not in {"deleted", "not_deleted"}:
            raise DistributionError("INVALID_TRANSITION", "删除结果不明，必须先核对该次删除", 409)
        resource_id = None
        if outcome in {"deleted", "not_deleted"}:
            if not cleanup or cleanup["status"] != "reconciliation":
                raise DistributionError("INVALID_TRANSITION", "文件没有待核对删除", 409)
            if not current["absent_allowed"]:
                raise DistributionError("ORPHAN_NOT_SAFE", "物理归属或引用变化，不能确认删除", 409)
            conn.execute("UPDATE transfer_orphan_cleanup SET status=?,stage=?,lease_token=NULL,lease_until=NULL,error_code='',updated_at=? WHERE file_record_id=?",
                         ("deleted" if outcome == "deleted" else "cancelled", "remote_done" if outcome == "deleted" else "prepared", timestamp, int(identity)))
        elif outcome == "cleanup":
            if not current["cleanup_allowed"]:
                raise DistributionError("ORPHAN_NOT_SAFE", "文件未满足七天、创建留证、平台审批或引用条件", 409)
            if cleanup and cleanup["status"] in {"ready", "deleted"}:
                raise DistributionError("INVALID_TRANSITION", "该文件已审批或已删除", 409)
            conn.execute("""INSERT INTO transfer_orphan_cleanup(file_record_id,status,stage,approval_fingerprint,created_at,updated_at)
                VALUES(?,'ready','prepared',?,?,?) ON CONFLICT(file_record_id) DO UPDATE SET status='ready',stage='prepared',
                approval_fingerprint=excluded.approval_fingerprint,lease_token=NULL,lease_until=NULL,error_code='',updated_at=excluded.updated_at""",
                (int(identity), current["fingerprint"], timestamp, timestamp))
        elif outcome == "adopt":
            evidence = data["evidence"]
            selected = _refs(evidence.get("file_id"), current["ref_kind"], current["cloud_name"]) if isinstance(evidence,dict) else None
            if not current["adopt_allowed"] or not selected or current["file_id"] not in selected or len(selected)>100 or evidence.get("credential_generation") != current["credential_generation"]:
                raise DistributionError("ORPHAN_NOT_SAFE", "文件仍有引用或归属未核实，不能登记分享", 409)
            for ref in selected:
                sibling = conn.execute("SELECT id FROM transfer_remote_files WHERE job_id=? AND ref_kind=? AND file_ref=?",(current["job_id"],current["ref_kind"],ref)).fetchone()
                if not sibling or not _detail(conn,str(sibling[0]),secret,timestamp,settings)["adopt_allowed"]:
                    raise DistributionError("ORPHAN_NOT_SAFE", "分享中包含无留证或受保护的文件",409)
            from src.db import tenant_resources as registry, transfer_jobs as jobs
            job = conn.execute("SELECT * FROM transfer_jobs WHERE id=?", (current["job_id"],)).fetchone()
            result = jobs._validated_result(job, evidence)
            resource_id = registry.register_resource(conn, current["tenant_id"], current["account_id"], current["credential_generation"],
                job["source_url"], current["cloud_name"], result["file_id"], result["share_link"], result["name"], now=timestamp)
            # Deliberately no automatic creation proof for a manual adoption.
        elif outcome == "absent" and not current["absent_allowed"]:
            raise DistributionError("ORPHAN_NOT_SAFE", "物理归属或引用未核实，不能确认不存在", 409)
        if outcome in {"keep", "absent", "adopt"} and cleanup and cleanup["status"] == "ready":
            conn.execute("UPDATE transfer_orphan_cleanup SET status='cancelled',updated_at=? WHERE file_record_id=?", (timestamp, int(identity)))
        review_fingerprint = snapshot(conn, identity, timestamp)[4] if outcome == "adopt" else current["fingerprint"]
        conn.execute("""INSERT INTO transfer_orphan_reviews(file_record_id,fingerprint,decision,resource_id,actor,reviewed_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(file_record_id) DO UPDATE SET fingerprint=excluded.fingerprint,
            decision=excluded.decision,resource_id=excluded.resource_id,actor=excluded.actor,reviewed_at=excluded.reviewed_at""",
            (int(identity), review_fingerprint, outcome, resource_id, actor, timestamp))
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'orphan.reviewed',?)", (actor, current["tenant_id"], identity))
        return {"id": identity, "kind": "orphan", "status": outcome, "remaining_obligations": current["waiting_count"], "resource_id": resource_id}
    from src.services.distribution_admin_service import _operation
    return _operation(actor, key, "recovery.orphan", identity, data["reason"], {k:v for k,v in data.items() if k != "reason"}, work, path, now)
