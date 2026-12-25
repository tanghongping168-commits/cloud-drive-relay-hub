"""MAIN-only administrative operations, one ledger and audited idempotency."""
import hashlib
import hmac
import json
import secrets
import time

from src.db.distribution import DistributionError,read_connection,transaction
from src.db import wallets
from src.models.point_posting import integer_points
from src.services.tenant_service import validate_key


def _page(limit,before=None):
    if type(limit) is not int or not 1<=limit<=100 or (before is not None and (type(before) is not int or not 1<=before<=2**63-1)):
        raise DistributionError("INVALID_ARGUMENT","分页参数无效")


def _agent(conn,tenant_id):
    if not isinstance(tenant_id,str) or not 1<=len(tenant_id)<=64:
        raise DistributionError("INVALID_ARGUMENT","代理标识无效")
    row = conn.execute("SELECT * FROM tenants WHERE id=? AND kind='agent'",(tenant_id,)).fetchone()
    if not row:
        raise DistributionError("NOT_FOUND","代理不存在",404)
    return row


def list_tenants(path=None,query="",status="",limit=30,after=""):
    _page(limit)
    if not isinstance(query,str) or len(query)>100 or not isinstance(status,str) or status not in {"","active","suspended"} or not isinstance(after,str) or len(after)>64:
        raise DistributionError("INVALID_ARGUMENT","筛选参数无效")
    try:
        query.encode("utf-8"),after.encode("utf-8")
    except UnicodeError as exc:
        raise DistributionError("INVALID_ARGUMENT","筛选参数编码无效") from exc
    with read_connection(path) as conn:
        rows = conn.execute("""SELECT t.id,t.slug,t.status,t.contact,t.created_at,u.login_name,d.hostname,
            a.balance_points AS available,r.balance_points AS reserved,w.locked_reason
            FROM tenants t JOIN agent_users u ON u.tenant_id=t.id
            JOIN tenant_domains d ON d.tenant_id=t.id AND d.kind='managed'
            JOIN wallets w ON w.tenant_id=t.id JOIN point_accounts a ON a.id=w.available_account_id
            JOIN point_accounts r ON r.id=w.reserved_account_id
            WHERE t.kind='agent' AND t.id>? AND (?='' OR t.status=?)
            AND (?='' OR instr(u.login_name,?)>0 OR instr(t.slug,?)>0 OR instr(d.hostname,?)>0)
            ORDER BY t.id LIMIT ?""",(after,status,status,query,query,query,query,limit)).fetchall()
        return {"items":[dict(row) for row in rows],"next_after":rows[-1]["id"] if len(rows)==limit else None}


def tenant_detail(tenant_id,path=None):
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        tenant = dict(_agent(conn,tenant_id))
        tenant["accounts"] = [dict(r) for r in conn.execute("""SELECT id,cloud_name,account_name,is_active,is_valid,credential_generation,last_keepalive_at
            FROM cloud_accounts WHERE tenant_id=? ORDER BY id""",(tenant_id,))]
        tenant["domains"] = [dict(r) for r in conn.execute("SELECT id,hostname,kind,status,status_reason,cert_expires_at FROM tenant_domains WHERE tenant_id=? ORDER BY id",(tenant_id,))]
        wallet = wallets._wallet(conn,tenant_id)
        tenant["wallet"] = {k:wallet[k] for k in ("available","reserved","locked_reason")}
        tenant["deliveries"] = [dict(r) for r in conn.execute("SELECT status,mode,count(*) AS count,COALESCE(sum(cost_points),0) AS points FROM deliveries WHERE request_tenant_id=? GROUP BY status,mode",(tenant_id,))]
        return tenant


def _operation(actor,key,action,target,reason,data,work,path=None,now=None):
    validate_key(key)
    if not isinstance(actor,str) or not actor.startswith("admin:") or len(actor)>128:
        raise DistributionError("FORBIDDEN","需要总站管理员身份",403)
    if not isinstance(reason,str) or not 4<=len(reason.strip())<=300 or any(ord(c)<32 for c in reason):
        raise DistributionError("INVALID_ARGUMENT","请填写 4-300 字的操作原因")
    reason = reason.strip()
    try:
        reason.encode("utf-8")
    except UnicodeError as exc:
        raise DistributionError("INVALID_ARGUMENT","操作原因编码无效") from exc
    digest = hashlib.sha256(json.dumps([action,target,reason,data],sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()).hexdigest()
    now = int(time.time()) if now is None else int(now)
    with transaction(path) as conn:
        prior = conn.execute("SELECT * FROM distribution_admin_actions WHERE actor=? AND request_key=?",(actor,key)).fetchone()
        if prior:
            if not hmac.compare_digest(prior["request_digest"],digest):
                raise DistributionError("IDEMPOTENCY_CONFLICT","相同操作标识不能用于不同内容",409)
            return json.loads(prior["result"])
        result = work(conn,now)
        conn.execute("INSERT INTO distribution_admin_actions(actor,request_key,request_digest,action,target,reason,result,created_at) VALUES(?,?,?,?,?,?,?,?)",
                     (actor,key,digest,action,target,reason,json.dumps(result,separators=(",",":")),now))
        return result


def change_status(tenant_id,expected,status,reason,actor,key,path=None,now=None):
    if not isinstance(expected,str) or not isinstance(status,str) or expected not in {"active","suspended"} or status not in {"active","suspended"} or expected==status:
        raise DistributionError("INVALID_ARGUMENT","店铺状态参数无效")
    def work(conn,now):
        row = _agent(conn,tenant_id)
        if row["status"]!=expected:
            raise DistributionError("VERSION_CONFLICT","店铺状态已变化，请刷新",409)
        conn.execute("UPDATE tenants SET status=? WHERE id=?",(status,tenant_id))
        conn.execute("UPDATE agent_users SET auth_version=? WHERE tenant_id=?",(secrets.token_hex(16),tenant_id))
        conn.execute("DELETE FROM agent_sessions WHERE user_id IN (SELECT id FROM agent_users WHERE tenant_id=?)",(tenant_id,))
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,?,?)",(actor,tenant_id,"tenant."+status,tenant_id))
        from src.services.notification_service import _enqueue
        reference = hashlib.sha256(json.dumps([actor,key]).encode()).hexdigest()
        _enqueue(conn,tenant_id,"tenant.suspended" if status=="suspended" else "tenant.restored","admin-status:"+reference,now)
        # Cancel visitor obligations atomically. Keep remote jobs/proof for
        # reconciliation; suspension is not evidence an external write failed.
        if status=="suspended":
            from src.services.delivery_service import _fail
            from src.db.transfer_jobs import _isolated_delivery
            for delivery in conn.execute("SELECT * FROM deliveries WHERE request_tenant_id=? AND status IN ('pending','reconciliation')",(tenant_id,)).fetchall():
                _isolated_delivery(conn,delivery,lambda d=delivery:_fail(conn,d,"TENANT_SUSPENDED",now),now)
        return {"tenant_id":tenant_id,"status":status}
    return _operation(actor,key,"tenant.status",tenant_id,reason,{"expected":expected,"status":status},work,path,now)


def adjust_points(tenant_id,amount,reason,actor,key,path=None,now=None):
    integer_points(amount)
    if amount==0:
        raise DistributionError("INVALID_ARGUMENT","调整积分不能为零")
    def work(conn,now):
        _agent(conn,tenant_id)
        wallet = wallets._wallet(conn,tenant_id)
        reference = "admin:"+hashlib.sha256(json.dumps([actor,key]).encode()).hexdigest()
        journal = wallets._post(conn,tenant_id,"adjustment",reference,
            {wallet["available_account_id"]:amount,"MAIN:adjustment":-amount},actor,now)
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'points.adjusted',?)",(actor,tenant_id,journal))
        return {"journal_id":journal,"amount":amount}
    return _operation(actor,key,"points.adjust",tenant_id,reason,{"amount":amount},work,path,now)


def change_pricing(expected,points_per_yuan,delivery_cost,reason,actor,key,path=None,now=None):
    integer_points(points_per_yuan,positive=True)
    integer_points(delivery_cost,positive=True)
    if type(expected) is not int:
        raise DistributionError("INVALID_ARGUMENT","价格版本无效")
    def work(conn,now):
        price = wallets._price(conn)
        if price["version"]!=expected:
            raise DistributionError("VERSION_CONFLICT","价格版本已变化，请刷新",409)
        version = wallets._publish_pricing(conn,points_per_yuan,delivery_cost,actor,now)
        return {"version":version,"points_per_yuan":points_per_yuan,"delivery_cost_points":delivery_cost}
    return _operation(actor,key,"pricing.publish","MAIN",reason,{"expected":expected,"points_per_yuan":points_per_yuan,"delivery_cost":delivery_cost},work,path,now)


def pricing_history(path=None):
    with read_connection(path) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM pricing_rules ORDER BY version DESC LIMIT 100")]


def activity(tenant_id,path=None,limit=30,before=None):
    _page(limit,before)
    with read_connection(path) as conn:
        _agent(conn,tenant_id)
        rows = conn.execute("""SELECT rowid AS sequence,id,status,mode,cost_points,reason,created_at,updated_at
            FROM deliveries WHERE request_tenant_id=? AND (? IS NULL OR rowid<?) ORDER BY rowid DESC LIMIT ?""",
            (tenant_id,before,before,limit)).fetchall()
        return {"items":[dict(r) for r in rows],"next_before":rows[-1]["sequence"] if len(rows)==limit else None}


def operations(path=None):
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        jobs = [dict(r) for r in conn.execute("SELECT status,count(*) AS count FROM transfer_jobs GROUP BY status")]
        quarantined = conn.execute("SELECT count(*) FROM distribution_outbox_failures WHERE quarantined=1").fetchone()[0]
        unpublished = conn.execute("SELECT count(*) FROM distribution_outbox WHERE published_at IS NULL").fetchone()[0]
        locked = conn.execute("SELECT count(*) FROM wallets WHERE locked_reason<>''").fetchone()[0]
        cleanup = conn.execute("SELECT count(*) FROM resource_cleanup_jobs WHERE status='reconciliation'").fetchone()[0]
        result = {"jobs":jobs,"outbox_pending":unpublished,"outbox_quarantined":quarantined,"wallets_locked":locked,"cleanup_uncertain":cleanup}
    import os
    from flask import current_app, has_app_context
    from src.db.distribution import database_path
    from src.services.distribution_monitor_service import inspect_operations
    settings = {**os.environ, **dict(current_app.config)} if has_app_context() else dict(os.environ)
    result["monitoring"] = inspect_operations(path or database_path(), settings)
    return result


def action_history(path=None,limit=100):
    _page(limit)
    with read_connection(path) as conn:
        return [dict(row) for row in conn.execute("SELECT actor,action,target,reason,result,created_at FROM distribution_admin_actions ORDER BY created_at DESC,rowid DESC LIMIT ?",(limit,))]


def quarantined_events(path=None,limit=50,before=None):
    _page(limit,before)
    with read_connection(path) as conn:
        rows = conn.execute("""SELECT o.rowid AS sequence,o.id,o.tenant_id,o.event_type,o.attempts,o.created_at,f.error_code
            FROM distribution_outbox o JOIN distribution_outbox_failures f ON f.event_id=o.id
            WHERE f.quarantined=1 AND o.published_at IS NULL AND (? IS NULL OR o.rowid<?)
            ORDER BY o.rowid DESC LIMIT ?""",(before,before,limit)).fetchall()
        return {"items":[dict(r) for r in rows],"next_before":rows[-1]["sequence"] if len(rows)==limit else None}


def retry_notification(event_id,reason,actor,key,path=None,now=None):
    if not isinstance(event_id,str) or not 1<=len(event_id)<=128:
        raise DistributionError("INVALID_ARGUMENT","事件标识无效")
    def work(conn,now):
        from src.services.notification_service import event_error
        row = conn.execute("""SELECT o.* FROM distribution_outbox o JOIN distribution_outbox_failures f ON f.event_id=o.id
            WHERE o.id=? AND o.published_at IS NULL AND f.quarantined=1""",(event_id,)).fetchone()
        if not row:
            raise DistributionError("VERSION_CONFLICT","事件已变化，请刷新",409)
        if event_error(row):
            raise DistributionError("EVENT_NOT_RETRYABLE","事件类型或格式仍然无效，请先修复产生事件的程序",409)
        conn.execute("UPDATE distribution_outbox_failures SET quarantined=0,next_attempt_at=? WHERE event_id=?",(now,event_id))
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'notification.retry',?)",(actor,row["tenant_id"],event_id))
        return {"event_id":event_id,"status":"queued"}
    return _operation(actor,key,"notification.retry",event_id,reason,{},work,path,now)
