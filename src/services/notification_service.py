"""Transactional outbox -> tenant-scoped in-app inbox, no external sending.

Notification insertion and outbox acknowledgement share one short SQLite
transaction. Unknown/malformed events are quarantined, never silently delivered.
"""
import json
import secrets
import time

from src.db.distribution import DistributionError, read_connection, transaction

TITLES = {
    "shop.created": ("店铺已创建", "info"),
    "account.inspect_failed": ("网盘账号检测失败，请检查凭证或账号状态", "warning"),
    "wallet.locked": ("钱包核对异常，资金操作已暂停，请联系总站", "error"),
    "points.reversed": ("一笔领取消费已冲正，请核对积分流水", "info"),
    "wallet.recharged": ("积分已到账，请核对钱包流水", "info"),
    "wallet.adjusted": ("积分已调整，请核对钱包流水", "info"),
    "wallet.low": ("可用积分低于十次领取费用", "warning"),
    "wallet.depleted": ("积分不足，当前领取由总站提供链接", "warning"),
    "wallet.restored": ("积分已恢复充足，可继续使用代理账号出链", "info"),
    "wallet.long_depleted": ("积分持续不足提醒，请查看店铺状态", "warning"),
    "domain.active": ("店铺域名已通过 DNS 与 HTTPS 验证", "info"),
    "domain.failed": ("域名验证失败，请检查 DNS 记录", "warning"),
    "domain.detached": ("自有域名已解绑", "info"),
    "domain.challenge_reset": ("域名验证记录已重置，请更新 TXT", "warning"),
    "domain.expiring": ("域名证书将在七天内到期，请检查入口续期", "warning"),
    "tenant.suspended": ("店铺已暂停，请联系总站", "warning"),
    "tenant.restored": ("店铺已恢复服务", "info"),
    "delivery.failed": ("一笔链接领取失败，详情见领取记录", "warning"),
    "delivery.reconciliation": ("一笔领取需要核对，请联系总站，勿重复操作", "error"),
}


def _limit(limit):
    if type(limit) is not int or not 1 <= limit <= 100:
        raise DistributionError("INVALID_ARGUMENT", "分页数量应为 1-100")


def _identity(conn, tenant_id, actor):
    if not conn.execute("SELECT 1 FROM agent_users WHERE id=? AND tenant_id=? AND status='active'", (actor, tenant_id)).fetchone():
        raise DistributionError("FORBIDDEN", "没有操作权限", 403)


def _enqueue(conn, tenant_id, kind, aggregate, now):
    conn.execute("""INSERT OR IGNORE INTO distribution_outbox(id,tenant_id,event_type,aggregate_id,payload,created_at)
        VALUES(?,?,?,?,?,?)""", (secrets.token_hex(16), tenant_id, kind, aggregate, json.dumps({"target":aggregate}), now))


def sweep_alerts(path=None, now=None, limit=100):
    """Indexed, bounded alerts. Dedupe keys encode the actual depletion/expiry."""
    _limit(limit)
    now = int(time.time()) if now is None else int(now)
    with transaction(path) as conn:
        from src.services.distribution_policy_service import read_policy
        hours = read_policy(conn)["depleted_notice_hours"]
        depleted = conn.execute("""SELECT t.id,t.depleted_since FROM tenants t WHERE t.kind='agent'
            AND t.status='active' AND t.depleted_since<=? AND NOT EXISTS(
                SELECT 1 FROM distribution_outbox o WHERE o.event_type='wallet.long_depleted'
                AND o.aggregate_id=t.id||':'||t.depleted_since) ORDER BY t.depleted_since,t.id LIMIT ?""", (now-hours*3600,limit)).fetchall()
        for row in depleted:
            _enqueue(conn,row["id"],"wallet.long_depleted",f'{row["id"]}:{row["depleted_since"]}',now)
        expiring = conn.execute("""SELECT d.id,d.tenant_id,d.cert_expires_at FROM tenant_domains d
            JOIN tenants t ON t.id=d.tenant_id WHERE d.kind<>'main' AND d.status='active'
            AND t.status='active' AND d.cert_expires_at<=? AND NOT EXISTS(
                SELECT 1 FROM distribution_outbox o WHERE o.event_type='domain.expiring'
                AND o.aggregate_id=d.id||':'||d.cert_expires_at) ORDER BY d.cert_expires_at,d.id LIMIT ?""", (now+7*86400,limit)).fetchall()
        for row in expiring:
            _enqueue(conn,row["tenant_id"],"domain.expiring",f'{row["id"]}:{row["cert_expires_at"]}',now)
        return {"depleted":len(depleted),"expiring":len(expiring)}


def event_error(row):
    error = None
    if row["event_type"] not in TITLES and row["event_type"] != "delivery.succeeded":
        error = "UNKNOWN_EVENT"
    try:
        if len(row["payload"]) > 4096:
            raise ValueError()
        payload = json.loads(row["payload"])
        allowed = {"target"} if not row["event_type"].startswith("delivery.") else {"delivery_id","status","mode","cost_points","reason"}
        if not isinstance(payload,dict) or set(payload) != allowed:
            raise ValueError()
        if allowed == {"target"} and (not isinstance(payload["target"],str) or len(payload["target"]) > 256):
            raise ValueError()
        if allowed != {"target"} and (
                not isinstance(payload["delivery_id"],str) or len(payload["delivery_id"]) > 128
                or payload["status"] != row["event_type"].split(".",1)[1]
                or payload["mode"] not in {None,"agent","platform","original"}
                or type(payload["cost_points"]) is not int or payload["cost_points"] < 0
                or (payload["reason"] is not None and (not isinstance(payload["reason"],str) or len(payload["reason"]) > 128))):
            raise ValueError()
    except (ValueError,TypeError,RecursionError):
        error = "INVALID_PAYLOAD"
    return error


def publish_batch(path=None, now=None, limit=100):
    _limit(limit)
    now = int(time.time()) if now is None else int(now)
    report = {"published":0,"quarantined":0}
    with transaction(path) as conn:
        rows = conn.execute("""SELECT o.* FROM distribution_outbox o LEFT JOIN distribution_outbox_failures f ON f.event_id=o.id
            WHERE o.published_at IS NULL AND (f.event_id IS NULL OR (f.quarantined=0 AND f.next_attempt_at<=?))
            ORDER BY o.created_at,o.id LIMIT ?""", (now,limit)).fetchall()
        for row in rows:
            error = event_error(row)
            conn.execute("UPDATE distribution_outbox SET attempts=attempts+1 WHERE id=?", (row["id"],))
            if error:
                conn.execute("""INSERT INTO distribution_outbox_failures(event_id,error_code,next_attempt_at,quarantined)
                    VALUES(?,?,?,1) ON CONFLICT(event_id) DO UPDATE SET error_code=excluded.error_code,
                    next_attempt_at=excluded.next_attempt_at,quarantined=1""",(row["id"],error,now))
                report["quarantined"] += 1
                continue
            if row["event_type"] != "delivery.succeeded":
                title,severity = TITLES[row["event_type"]]
                conn.execute("""INSERT OR IGNORE INTO distribution_notifications(event_id,tenant_id,event_type,title,severity,created_at)
                    VALUES(?,?,?,?,?,?)""", (row["id"],row["tenant_id"],row["event_type"],title,severity,row["created_at"]))
            conn.execute("UPDATE distribution_outbox SET published_at=? WHERE id=?",(now,row["id"]))
            report["published"] += 1
    return report


def list_notifications(tenant_id, actor, path=None, limit=30, before=None):
    _limit(limit)
    if before is not None and (type(before) is not int or not 1 <= before <= 2**63-1):
        raise DistributionError("INVALID_ARGUMENT", "分页游标无效")
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        _identity(conn,tenant_id,actor)
        rows = conn.execute("""SELECT sequence,event_type,title,severity,created_at,read_at
            FROM distribution_notifications WHERE tenant_id=? AND (? IS NULL OR sequence<?)
            ORDER BY sequence DESC LIMIT ?""",(tenant_id,before,before,limit)).fetchall()
        unread = conn.execute("SELECT count(*) FROM distribution_notifications WHERE tenant_id=? AND read_at IS NULL",(tenant_id,)).fetchone()[0]
        return {"items":[dict(r) for r in rows],"unread":unread,
                "next_before":rows[-1]["sequence"] if len(rows)==limit else None}


def mark_read(tenant_id, actor, through, path=None, now=None):
    if type(through) is not int or not 1 <= through <= 2**63-1:
        raise DistributionError("INVALID_ARGUMENT", "通知游标无效")
    now = int(time.time()) if now is None else int(now)
    with transaction(path) as conn:
        _identity(conn,tenant_id,actor)
        return conn.execute("UPDATE distribution_notifications SET read_at=? WHERE tenant_id=? AND sequence<=? AND read_at IS NULL",(now,tenant_id,through)).rowcount
