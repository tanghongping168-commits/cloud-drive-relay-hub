"""One transaction for delivery, wallet and outbox. No provider I/O here."""
import hashlib
import hmac
import json
import re
import secrets
import time

from src.db.distribution import DistributionError, read_connection, transaction
from src.db import tenant_resources as registry
from src.db.wallets import reserve_points, finalize_points
from src.services.shop_ticket_service import token_hash, visitor_ref, active_shop
from src.services.distribution_limits_service import admit_delivery, admit_job
from src.services.distribution_provider_policy import approved_transfers

REPLAY_SECONDS = 300
JOB_SECONDS = 900


def _delivery(conn, delivery_id):
    return conn.execute("SELECT * FROM deliveries WHERE id=?", (delivery_id,)).fetchone()


def _event(conn, row, event_type, now):
    payload = json.dumps({"delivery_id": row["id"], "status": row["status"], "mode": row["mode"],
                          "cost_points": row["cost_points"], "reason": row["reason"]}, separators=(",", ":"))
    conn.execute("""INSERT OR IGNORE INTO distribution_outbox(id,tenant_id,event_type,aggregate_id,payload,created_at)
        VALUES(?,?,?,?,?,?)""", (secrets.token_hex(16), row["request_tenant_id"], event_type, row["id"], payload, now))


def _reservation(conn, row):
    return conn.execute("SELECT * FROM point_reservations WHERE id=? AND tenant_id=?",
                        (row["id"], row["request_tenant_id"])).fetchone()


def _release(conn, row, now):
    reservation = _reservation(conn, row)
    if reservation and reservation["status"] == "reserved":
        finalize_points(row["request_tenant_id"], row["id"], capture=False, conn=conn, now=now)


def _fail(conn, row, reason, now):
    _release(conn, row, now)
    conn.execute("""UPDATE deliveries SET status='failed',reason=?,replay_until=?,updated_at=?
        WHERE id=? AND status IN ('pending','reconciliation')""", (reason, now + REPLAY_SECONDS, now, row["id"]))
    _event(conn, _delivery(conn, row["id"]), "delivery.failed", now)


def _succeed(conn, row, owner, resource_id, reason, now):
    if row["status"] not in {"pending", "reconciliation"}:
        return
    active_shop(conn, row["request_tenant_id"])
    cost, version, payer = 0, None, None
    if owner is None:
        if row["source_state"] in {"bad", "locked"}:
            return _fail(conn, row, "SOURCE_UNAVAILABLE", now)
        _release(conn, row, now)
        url, mode = row["source_url"], "original"
    else:
        if owner not in {row["request_tenant_id"], "MAIN"}:
            raise DistributionError("FORBIDDEN", "分享归属不匹配", 403)
        resource = registry.resource_for_settlement(conn, owner, resource_id, now=now)
        if resource["source_key"] != row["source_key"] or resource["cloud_name"] != row["cloud_name"]:
            raise DistributionError("RESOURCE_CONFLICT", "分享来源不匹配", 409)
        if registry.source_digest(resource["share_link"]) == row["source_key"]:
            raise DistributionError("RESOURCE_CONFLICT", "不能将原链作为换链结果", 409)
        url, mode = resource["share_link"], "platform" if owner == "MAIN" else "agent"
        if mode == "agent":
            held = _reservation(conn, row)
            if not held or held["status"] != "reserved":
                raise DistributionError("RESERVATION_REQUIRED", "领取冻结已结束", 409)
            finalize_points(owner, row["id"], capture=True, beneficiary_tenant_id=owner, conn=conn, now=now)
            cost, version, payer = held["cost_points"], held["price_version"], owner
        else:
            _release(conn, row, now)
    conn.execute("""UPDATE deliveries SET status='succeeded',mode=?,reason=?,beneficiary_tenant_id=?,
        payer_tenant_id=?,cost_points=?,price_version=?,resource_id=?,result_url=?,replay_until=?,updated_at=? WHERE id=?""",
                 (mode, reason, owner, payer, cost, version, resource_id, url, now + REPLAY_SECONDS, now, row["id"]))
    _event(conn, _delivery(conn, row["id"]), "delivery.succeeded", now)


def _candidate(conn, owner, cloud):
    return conn.execute("""SELECT a.id,a.credential_generation FROM cloud_accounts a JOIN tenants t ON t.id=a.tenant_id
        WHERE a.tenant_id=? AND a.cloud_name=? AND a.is_active=1 AND a.is_valid=1 AND t.status='active'
        AND ((a.total_space_bytes<=0 AND a.left_space_bytes<=0) OR a.left_space_bytes>=1)
        ORDER BY (SELECT count(*) FROM transfer_jobs j WHERE j.account_id=a.id AND j.status IN ('queued','running','remote_done','reconciliation')),a.id LIMIT 1""",
                        (owner, cloud)).fetchone()


def _route(conn, row, owner, reason, now):
    """Fallbacks always make an explicit new owner selection; never global cache."""
    if row["cloud_name"] not in approved_transfers():
        return _succeed(conn, row, None, None, "PROVIDER_TRANSFER_DISABLED", now)
    cached = registry.cached_resource(conn, owner, row["source_url"], row["cloud_name"], now=now)
    job = conn.execute("""SELECT j.* FROM transfer_jobs j JOIN cloud_accounts a ON a.id=j.account_id
        JOIN tenants t ON t.id=a.tenant_id WHERE j.owner_tenant_id=? AND j.source_key=? AND j.cloud_name=?
        AND j.status IN ('queued','running','remote_done') AND j.deadline>?
        AND a.tenant_id=j.owner_tenant_id AND a.cloud_name=j.cloud_name AND a.is_active=1 AND a.is_valid=1
        AND a.credential_generation=j.credential_generation AND t.status='active' ORDER BY j.created_at LIMIT 1""",
                       (owner, row["source_key"], row["cloud_name"], now)).fetchone()
    candidate = None if cached or job else _candidate(conn, owner, row["cloud_name"])
    blocked = None if cached or job else conn.execute("""SELECT 1 FROM transfer_jobs WHERE owner_tenant_id=?
        AND source_key=? AND cloud_name=? AND status IN ('queued','running','remote_done','reconciliation')""",
        (owner, row["source_key"], row["cloud_name"])).fetchone()
    if blocked:
        if owner != "MAIN":
            return _route(conn, row, "MAIN", "AGENT_RECOVERY_PENDING", now)
        return _succeed(conn, row, None, None, "PLATFORM_RECOVERY_PENDING", now)
    if not cached and not job and not candidate:
        if owner != "MAIN":
            return _route(conn, row, "MAIN", "AGENT_ACCOUNT_UNAVAILABLE", now)
        return _succeed(conn, row, None, None, "PLATFORM_ACCOUNT_UNAVAILABLE", now)
    if owner != "MAIN":
        try:
            reserve_points(owner, row["id"], row["request_digest"], conn=conn, now=now)
        except DistributionError as exc:
            if exc.code != "INSUFFICIENT_POINTS":
                raise
            return _route(conn, row, "MAIN", "INSUFFICIENT_POINTS", now)
    if cached:
        return _succeed(conn, row, owner, cached["id"], reason, now)
    if not job:
        blocked = admit_job(conn, owner, now)
        if blocked:
            if owner == "MAIN":
                return _succeed(conn, row, None, None, blocked, now)
            raise DistributionError(blocked, "转存队列繁忙，请稍后重试", 429)
        job_id = secrets.token_hex(16)
        conn.execute("""INSERT INTO transfer_jobs(id,owner_tenant_id,source_key,source_url,cloud_name,title,
            account_id,credential_generation,status,deadline,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,'queued',?,?,?)""", (job_id, owner, row["source_key"], row["source_url"], row["cloud_name"],
                       row["title"], candidate["id"], candidate["credential_generation"], now + JOB_SECONDS, now, now))
    else:
        job_id = job["id"]
    conn.execute("UPDATE deliveries SET status='pending',transfer_job_id=?,reason=?,updated_at=? WHERE id=?", (job_id, reason, now, row["id"]))


def _public(row, now):
    if row["status"] in {"succeeded", "failed"} and row["replay_until"] <= now:
        raise DistributionError("DELIVERY_EXPIRED", "领取结果已过期，请重新搜索领取", 410)
    result = {"delivery_id": row["id"], "status": row["status"]}
    if row["status"] == "succeeded":
        result.update(url=row["result_url"], replay_until=row["replay_until"])
    elif row["status"] == "failed":
        result["code"] = row["reason"]
    else:
        result["poll_after_ms"] = 1500
    return result


def request_delivery(tenant_id, visitor, result_token, idempotency_key, path=None, *, now=None):
    now = int(time.time() if now is None else now)
    result_ref = token_hash(result_token)
    if not isinstance(idempotency_key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{16,128}", idempotency_key):
        raise DistributionError("INVALID_ARGUMENT", "请提供有效的领取幂等键")
    digest = hashlib.sha256(json.dumps([tenant_id, token_hash(visitor), result_ref, "receive"], separators=(",", ":")).encode()).hexdigest()
    with transaction(path) as conn:
        ref = visitor_ref(conn, tenant_id, visitor, now)
        replay = conn.execute("SELECT * FROM deliveries WHERE request_tenant_id=? AND visitor_ref=? AND idempotency_key=?",
                              (tenant_id, ref, idempotency_key)).fetchone()
        if replay:
            if not hmac.compare_digest(digest, replay["request_digest"]):
                raise DistributionError("IDEMPOTENCY_CONFLICT", "领取请求内容发生变化", 409)
            return _public(replay, now)
        ticket = conn.execute("SELECT * FROM search_tickets WHERE token_hash=? AND tenant_id=? AND visitor_ref=?",
                              (result_ref, tenant_id, ref)).fetchone()
        if not ticket:
            raise DistributionError("RESULT_NOT_FOUND", "搜索结果无效，请重新搜索", 404)
        if ticket["expires_at"] <= now:
            raise DistributionError("RESULT_EXPIRED", "搜索结果已过期，请重新搜索", 410)
        admit_delivery(conn, tenant_id)
        delivery_id = secrets.token_hex(16)
        conn.execute("""INSERT INTO deliveries(id,request_tenant_id,visitor_ref,result_ref,idempotency_key,request_digest,
            source_url,source_key,cloud_name,title,source_state,status,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,'pending',?,?)""", (delivery_id, tenant_id, ref, result_ref, idempotency_key, digest,
                       ticket["source_url"], ticket["source_key"], ticket["cloud_name"], ticket["title"], ticket["source_state"], now, now))
        row = _delivery(conn, delivery_id)
        if row["source_state"] in {"bad", "locked"}:
            _fail(conn, row, "SOURCE_UNAVAILABLE", now)
        else:
            _route(conn, row, tenant_id, "AGENT_SELECTED", now)
        return _public(_delivery(conn, delivery_id), now)


def get_delivery(tenant_id, visitor, delivery_id, path=None, *, now=None):
    now = int(time.time() if now is None else now)
    if not isinstance(delivery_id, str) or not re.fullmatch(r"[a-f0-9]{32}", delivery_id):
        raise DistributionError("NOT_FOUND", "领取记录不存在", 404)
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        ref = visitor_ref(conn, tenant_id, visitor, now)
        row = conn.execute("SELECT * FROM deliveries WHERE id=? AND request_tenant_id=? AND visitor_ref=?",
                           (delivery_id, tenant_id, ref)).fetchone()
        if not row:
            raise DistributionError("NOT_FOUND", "领取记录不存在", 404)
        return _public(row, now)


def recent_deliveries(tenant_id, visitor, path=None, *, now=None):
    """List recoverable receipts only. The single-receipt endpoint releases the URL."""
    now = int(time.time() if now is None else now)
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        ref = visitor_ref(conn, tenant_id, visitor, now)
        rows = conn.execute("""SELECT id AS delivery_id,title,cloud_name,status,created_at,replay_until
            FROM deliveries WHERE request_tenant_id=? AND visitor_ref=?
              AND (status IN ('pending','reconciliation') OR replay_until>?)
            ORDER BY created_at DESC,rowid DESC LIMIT 20""", (tenant_id, ref, now))
        return [dict(row) for row in rows]
