"""Audited MAIN workbench; record trusted evidence without remote I/O."""
import hashlib
import hmac
import json
import re
import time

from src.db.distribution import DistributionError, read_connection


def _identity(kind, identity):
    if not isinstance(kind, str) or kind not in {"transfer", "cleanup"} or not isinstance(identity, str):
        raise DistributionError("INVALID_ARGUMENT", "核对对象无效")
    if kind == "transfer" and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identity):
        raise DistributionError("INVALID_ARGUMENT", "转存任务标识无效")
    if kind == "cleanup" and (not re.fullmatch(r"[0-9]{1,19}", identity) or not 1 <= int(identity) <= 2**63-1):
        raise DistributionError("INVALID_ARGUMENT", "清理资源标识无效")


def list_cases(kind, path=None, *, before=None, limit=30):
    if kind == "remote":
        from src.services.remote_intent_review_service import list_cases as remote_cases
        return remote_cases(path, before=before, limit=limit)
    if kind == "orphan":
        from src.services.transfer_orphan_service import list_cases as orphan_cases
        return orphan_cases(path, before=before, limit=limit)
    if not isinstance(kind, str) or kind not in {"transfer", "cleanup"} or type(limit) is not int or not 1 <= limit <= 100 or (before is not None and (type(before) is not int or not 1 <= before <= 2**63-1)):
        raise DistributionError("INVALID_ARGUMENT", "核对分页无效")
    table, columns = ("transfer_jobs", "id,owner_tenant_id AS tenant_id,cloud_name,account_id,credential_generation,stage,error_code,updated_at") if kind == "transfer" else ("resource_cleanup_jobs", "resource_id AS id,tenant_id,stage,error_code,updated_at")
    with read_connection(path) as conn:
        rows = [dict(row) for row in conn.execute(f"SELECT rowid AS sequence,{columns} FROM {table} WHERE status='reconciliation' AND (? IS NULL OR rowid<?) ORDER BY rowid DESC LIMIT ?", (before, before, limit+1))]
    more = len(rows) > limit
    rows = rows[:limit]
    for row in rows:
        row["sequence"] = str(row["sequence"])
        row["id"] = str(row["id"])
    return {"items":rows,"next_before":rows[-1]["sequence"] if more else None}


def _case(conn, kind, identity, secret, now=None):
    _identity(kind, identity)
    if not isinstance(secret, str) or len(secret) < 32:
        raise DistributionError("INSECURE_CONFIGURATION", "核对安全配置未完成", 503)
    if kind == "transfer":
        row = conn.execute("SELECT * FROM transfer_jobs WHERE id=? AND status='reconciliation'", (identity,)).fetchone()
    else:
        row = conn.execute("""SELECT c.*,p.account_id,p.credential_generation,p.provider_subject,p.file_id,r.cloud_name
            FROM resource_cleanup_jobs c JOIN resource_cleanup_proofs p ON p.resource_id=c.resource_id
            JOIN resources r ON r.id=c.resource_id WHERE c.resource_id=? AND c.status='reconciliation'""", (int(identity),)).fetchone()
    if not row:
        raise DistributionError("NOT_FOUND", "该任务已不在待核对列表，请刷新", 404)
    row = dict(row)
    tenant_id = row.get("owner_tenant_id", row.get("tenant_id"))
    account = conn.execute("""SELECT id,tenant_id,account_name,cloud_name,credential_generation,provider_subject,is_active,is_valid
        FROM cloud_accounts WHERE id=?""", (row["account_id"],)).fetchone()
    account = dict(account) if account else None
    lease = conn.execute("SELECT tenant_id,token,expires_at FROM agent_account_leases WHERE account_id=?", (row["account_id"],)).fetchone()
    lease = dict(lease) if lease else None
    account_busy = bool(lease and lease["expires_at"] > (time.time() if now is None else now))
    native = None
    if kind == "transfer":
        waiting = [dict(r) for r in conn.execute("""SELECT d.id,d.status,d.updated_at,d.request_tenant_id,r.status AS reservation_status,
            r.cost_points,w.locked_reason,t.status AS tenant_status FROM deliveries d
            LEFT JOIN point_reservations r ON r.id=d.id LEFT JOIN wallets w ON w.tenant_id=d.request_tenant_id
            JOIN tenants t ON t.id=d.request_tenant_id WHERE d.transfer_job_id=? AND d.status IN ('pending','reconciliation') ORDER BY d.id""", (identity,))]
        action, target = "job.reconciled", identity
        from src.db.transfer_checkpoints import listing
        checkpoints = listing(conn, identity)
        if row["cloud_name"] == "阿里云盘":
            from src.db.aliyun_transfer_receipts import snapshot
            native = snapshot(conn, row)
        probe = conn.execute("SELECT * FROM transfer_recovery_checks WHERE job_id=?", (identity,)).fetchone()
        probe = dict(probe) if probe else None
        account_busy = account_busy or bool(probe and probe["status"] == "running" and probe["lease_until"] > (time.time() if now is None else now))
    else:
        waiting = []
        checkpoints = []
        probe = None
        action, target = "resource.cleanup_not_deleted", str(int(identity))
    # A released cleanup can be claimed again within the same second. The prior
    # audit revision prevents an old operator view from resolving the new attempt.
    revision = conn.execute("SELECT COALESCE(MAX(id),0) FROM distribution_audit WHERE action IN (?,?) AND target=? AND tenant_id=?", (action, "resource.cleaned" if kind == "cleanup" else action, target, tenant_id)).fetchone()[0]
    state = json.dumps([kind,row,account,waiting,revision,lease,checkpoints,probe,native["rows"] if native else None], sort_keys=True, separators=(",",":"), ensure_ascii=True)
    token = hmac.new(secret.encode(), state.encode(), hashlib.sha256).hexdigest()
    can_confirm_success = bool(account and account["tenant_id"] == tenant_id and account["cloud_name"] == row["cloud_name"] and account["credential_generation"] == row["credential_generation"] and account["is_active"] and account["is_valid"])
    public = {"id":identity,"kind":kind,"tenant_id":tenant_id,"account_id":row["account_id"],"cloud_name":row["cloud_name"],
              "credential_generation":row["credential_generation"],"current_generation":account["credential_generation"] if account else None,
              "account_name":account["account_name"] if account else "账号不存在","stage":row["stage"],
              "error_code":row["error_code"],"updated_at":row["updated_at"],"expected":token,
              "waiting_count":len(waiting),"waiting_reserved_points":str(sum(r["cost_points"] or 0 for r in waiting if r["reservation_status"] == "reserved")),
              "locked_wallets":any(r["locked_reason"] for r in waiting),"success_allowed":can_confirm_success,"account_busy":account_busy}
    if kind == "cleanup":
        public["file_id"] = row["file_id"]
    else:
        public["remote_checkpoints"] = checkpoints
        if native:
            from src.db.aliyun_transfer_receipts import public as native_public
            public["aliyun_receipts"] = native_public(native)
        from src.db.transfer_recovery import public as probe_public
        public["remote_probe"] = probe_public(conn, identity)
    return public


def case_detail(kind, identity, secret, path=None):
    if kind == "remote":
        from src.services.remote_intent_review_service import case_detail as remote_detail
        return remote_detail(identity, secret, path)
    if kind == "orphan":
        from src.services.transfer_orphan_service import case_detail as orphan_detail
        return orphan_detail(identity, secret, path)
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        return _case(conn, kind, identity, secret)


def reconcile_case(kind, identity, data, secret, actor, key, path=None, now=None):
    if kind == "remote":
        from src.services.remote_intent_review_service import reconcile_case as remote_resolve
        return remote_resolve(identity, data, secret, actor, key, path, now)
    if kind == "orphan":
        from src.services.transfer_orphan_service import reconcile_case as orphan_resolve
        return orphan_resolve(identity, data, secret, actor, key, path, now)
    _identity(kind, identity)
    if (not isinstance(data, dict) or set(data) != {"expected","confirmation","reviewed","outcome","evidence","reason"}
            or not isinstance(data["expected"], str) or not re.fullmatch(r"[0-9a-f]{64}", data["expected"])
            or data["confirmation"] != identity or data["reviewed"] is not True):
        raise DistributionError("EVIDENCE_REQUIRED", "请核对对应物理账号、完整结果并确认对象编号")
    outcomes = {"success","failure"} if kind == "transfer" else {"deleted","not_deleted"}
    if not isinstance(data["outcome"], str) or data["outcome"] not in outcomes or (data["outcome"] != "success" and data["evidence"] is not None):
        raise DistributionError("INVALID_ARGUMENT", "请选择有证据的完整结果，不能以超时或部分成功代替")
    def work(conn, timestamp):
        current = _case(conn, kind, identity, secret, timestamp)
        if not hmac.compare_digest(current["expected"], data["expected"]):
            raise DistributionError("VERSION_CONFLICT", "任务、账号或冻结状态已变化，请重新核对", 409)
        if current["account_busy"]:
            raise DistributionError("ACCOUNT_BUSY", "账号仍有有效操作租约，请等待操作结束再核实", 409)
        if kind == "transfer":
            from src.db.transfer_jobs import _resolve_uncertain
            if data["outcome"] == "success":
                evidence = data["evidence"]
                if (not current["success_allowed"] or not isinstance(evidence, dict)
                        or evidence.get("credential_generation") != current["credential_generation"]):
                    raise DistributionError("RESOURCE_OWNER_CHANGED", "账号代际变化或结果归属未确认，不能补录成功", 409)
            _resolve_uncertain(conn, identity, actor, confirmed_failure=data["outcome"] == "failure", result=data["evidence"], now=timestamp)
            remaining = conn.execute("SELECT count(*) FROM deliveries WHERE transfer_job_id=? AND status IN ('pending','reconciliation')", (identity,)).fetchone()[0]
            status = conn.execute("SELECT status FROM transfer_jobs WHERE id=?", (identity,)).fetchone()[0]
        else:
            from src.services.agent_cleanup_service import _resolve
            resolved = _resolve(conn, int(identity), actor, data["outcome"] == "deleted", timestamp)
            remaining, status = 0, resolved["status"]
        return {"id":identity,"kind":kind,"status":status,"remaining_obligations":remaining}
    from src.services.distribution_admin_service import _operation
    return _operation(actor, key, "recovery."+kind, identity, data["reason"],
                      {name:value for name,value in data.items() if name != "reason"}, work, path, now)
