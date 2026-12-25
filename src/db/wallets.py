"""Single point-ledger write path; no network calls or hidden commits.

Pure posting validation uses the MIT-licensed NeoCore subset. Its engine and
SQLiteStore are deliberately not used: business state shares this connection.
"""
import hashlib
import hmac
import json
import secrets
import time
import re
from contextlib import contextmanager
from functools import wraps

from src.db.distribution import DistributionError, read_connection, transaction
from src.models.point_posting import MAX_POINTS, integer_points, validate_posting


def _text(value):
    if not isinstance(value, str) or not value or len(value) > 128 or any(ord(c) < 32 for c in value):
        raise DistributionError("INVALID_ARGUMENT", "业务标识无效")
    try:
        value.encode("utf-8")
    except UnicodeError as exc:
        raise DistributionError("INVALID_ARGUMENT", "业务标识无效") from exc
    return value


@contextmanager
def _operation_connection(conn, path):
    if conn is None:
        with transaction(path) as owned:
            yield owned
        return
    if not conn.in_transaction:
        raise RuntimeError("Wallet operations require a transaction")
    name = "wallet_" + secrets.token_hex(8)
    conn.execute("SAVEPOINT " + name)
    try:
        yield conn
        conn.execute("RELEASE " + name)
    except BaseException:
        conn.execute("ROLLBACK TO " + name)
        conn.execute("RELEASE " + name)
        raise


def atomic_operation(function):
    @wraps(function)
    def execute(*args, conn=None, path=None, **kwargs):
        with _operation_connection(conn, path) as owned:
            return function(*args, conn=owned, path=path, **kwargs)
    return execute


def _fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def _price(conn):
    return conn.execute("SELECT * FROM pricing_rules ORDER BY version DESC LIMIT 1").fetchone()


def _wallet(conn, tenant_id):
    row = conn.execute("""SELECT w.*,a.balance_points AS available,r.balance_points AS reserved,
        t.status,t.depleted_since FROM wallets w JOIN point_accounts a ON a.id=w.available_account_id
        JOIN point_accounts r ON r.id=w.reserved_account_id JOIN tenants t ON t.id=w.tenant_id
        WHERE w.tenant_id=?""", (tenant_id,)).fetchone()
    if not row:
        raise DistributionError("NOT_FOUND", "钱包不存在", 404)
    return row


def _depletion(conn, tenant_id, now):
    wallet = _wallet(conn, tenant_id)
    if wallet["available"] + wallet["reserved"] < _price(conn)["delivery_cost_points"]:
        conn.execute("UPDATE tenants SET depleted_since=COALESCE(depleted_since,?) WHERE id=?", (now, tenant_id))
    else:
        conn.execute("UPDATE tenants SET depleted_since=NULL WHERE id=?", (tenant_id,))


def _post(conn, tenant_id, kind, business_ref, deltas, actor, now, price_version=None, detail=None):
    if not conn.in_transaction:
        raise RuntimeError("Point postings require a caller-owned transaction")
    _text(tenant_id), _text(business_ref), _text(actor)
    journal_id = secrets.token_hex(16)
    validate_posting(journal_id, deltas, now)
    digest = _fingerprint([tenant_id, kind, business_ref, deltas, actor, price_version, detail])
    previous = conn.execute("SELECT id,request_digest FROM point_journals WHERE tenant_id=? AND kind=? AND business_ref=?",
                            (tenant_id, kind, business_ref)).fetchone()
    if previous:
        if not hmac.compare_digest(previous["request_digest"], digest):
            raise DistributionError("IDEMPOTENCY_CONFLICT", "账务请求内容发生变化", 409)
        return previous["id"]
    if _wallet(conn, tenant_id)["locked_reason"]:
        raise DistributionError("LEDGER_LOCKED", "钱包核对异常，已暂停资金操作", 503)
    conn.execute("SAVEPOINT point_posting")
    try:
        conn.execute("INSERT INTO point_journals(id,tenant_id,kind,business_ref,request_digest,price_version,actor,created_at) VALUES(?,?,?,?,?,?,?,?)",
                     (journal_id, tenant_id, kind, business_ref, digest, price_version, actor, now))
        for account_id, delta in sorted(deltas.items()):
            account = conn.execute("SELECT * FROM point_accounts WHERE id=?", (account_id,)).fetchone()
            if not account or not (account["tenant_id"] == tenant_id or (
                account["tenant_id"] == "MAIN" and account["kind"] in {"service", "issuance", "adjustment"}
            )):
                raise DistributionError("FORBIDDEN", "积分账户归属不匹配", 403)
            minimum = 0 if account["kind"] in {"available", "reserved"} else -MAX_POINTS
            low, high = max(-MAX_POINTS, minimum - delta), min(MAX_POINTS, MAX_POINTS - delta)
            updated = conn.execute("UPDATE point_accounts SET balance_points=balance_points+?,version=version+1 WHERE id=? AND balance_points>=? AND balance_points<=?",
                                   (delta, account_id, low, high))
            if updated.rowcount != 1:
                code = "INSUFFICIENT_POINTS" if delta < 0 and account["kind"] in {"available", "reserved"} else "BALANCE_LIMIT"
                raise DistributionError(code, "积分不足或超出余额范围", 409)
            conn.execute("INSERT INTO point_entries VALUES(?,?,?)", (journal_id, account_id, delta))
        _depletion(conn, tenant_id, now)
        conn.execute("RELEASE point_posting")
    except BaseException:
        conn.execute("ROLLBACK TO point_posting")
        conn.execute("RELEASE point_posting")
        raise
    return journal_id


@atomic_operation
def credit_points(tenant_id, amount, business_ref, actor, *, kind="recharge", price_version=None, conn=None, path=None, now=None):
    """Internal trusted payment/adjustment API, never a visitor-facing endpoint."""
    integer_points(amount, positive=True)
    if kind not in {"recharge", "adjustment"}:
        raise DistributionError("INVALID_ARGUMENT", "入账类型无效")
    now = int(time.time() if now is None else now)
    wallet = _wallet(conn, tenant_id)
    control = "MAIN:issuance" if kind == "recharge" else "MAIN:adjustment"
    return _post(conn, tenant_id, kind, business_ref, {control: -amount, wallet["available_account_id"]: amount}, actor, now, price_version)


@atomic_operation
def reserve_points(tenant_id, delivery_id, request_digest, *, conn=None, path=None, now=None):
    _text(delivery_id)
    _text(request_digest)
    if not re.fullmatch(r"[a-f0-9]{64}", request_digest):
        raise DistributionError("INVALID_ARGUMENT", "请求摘要无效")
    now = int(time.time() if now is None else now)
    previous = conn.execute("SELECT * FROM point_reservations WHERE id=?", (delivery_id,)).fetchone()
    if previous:
        if previous["tenant_id"] != tenant_id:
            raise DistributionError("NOT_FOUND", "领取记录不存在", 404)
        if not hmac.compare_digest(previous["request_digest"], request_digest):
            raise DistributionError("IDEMPOTENCY_CONFLICT", "领取内容发生变化", 409)
        return dict(previous)
    wallet = _wallet(conn, tenant_id)
    if wallet["status"] != "active":
        raise DistributionError("TENANT_SUSPENDED", "店铺暂停服务", 403)
    price = _price(conn)
    cost = price["delivery_cost_points"]
    journal_id = _post(conn, tenant_id, "reserve", delivery_id,
                       {wallet["available_account_id"]: -cost, wallet["reserved_account_id"]: cost},
                       "delivery", now, price["version"], request_digest)
    conn.execute("INSERT INTO point_reservations(id,tenant_id,request_digest,cost_points,price_version,status,reserve_journal_id) VALUES(?,?,?,?,?,'reserved',?)",
                 (delivery_id, tenant_id, request_digest, cost, price["version"], journal_id))
    return dict(conn.execute("SELECT * FROM point_reservations WHERE id=?", (delivery_id,)).fetchone())


def _reservation(conn, tenant_id, delivery_id):
    row = conn.execute("SELECT * FROM point_reservations WHERE id=? AND tenant_id=?", (delivery_id, tenant_id)).fetchone()
    if not row:
        raise DistributionError("NOT_FOUND", "冻结记录不存在", 404)
    return row


@atomic_operation
def finalize_points(tenant_id, delivery_id, *, capture, beneficiary_tenant_id=None, conn=None, path=None, now=None):
    now = int(time.time() if now is None else now)
    if type(capture) is not bool:
        raise DistributionError("INVALID_ARGUMENT", "结算操作无效")
    if capture and beneficiary_tenant_id != tenant_id:
        raise DistributionError("FORBIDDEN", "非本代理链接不能收取代理积分", 403)
    reservation = _reservation(conn, tenant_id, delivery_id)
    target = "captured" if capture else "released"
    if reservation["status"] == target:
        return reservation["final_journal_id"]
    if reservation["status"] != "reserved":
        raise DistributionError("INVALID_TRANSITION", "冻结已经结束，不能重复处理", 409)
    wallet = _wallet(conn, tenant_id)
    if capture and wallet["status"] != "active":
        raise DistributionError("TENANT_SUSPENDED", "店铺暂停服务", 403)
    destination = "MAIN:service" if capture else wallet["available_account_id"]
    journal_id = _post(conn, tenant_id, "capture" if capture else "release", delivery_id,
                       {wallet["reserved_account_id"]: -reservation["cost_points"], destination: reservation["cost_points"]},
                       "delivery", now, reservation["price_version"])
    conn.execute("UPDATE point_reservations SET status=?,final_journal_id=? WHERE id=? AND tenant_id=? AND status='reserved'", (target, journal_id, delivery_id, tenant_id))
    return journal_id


@atomic_operation
def reverse_capture(tenant_id, delivery_id, actor, *, conn=None, path=None, now=None):
    """Privileged correction; no self-service cash refund policy is implied."""
    _text(actor)
    now = int(time.time() if now is None else now)
    reservation = _reservation(conn, tenant_id, delivery_id)
    if reservation["status"] == "reversed":
        return reservation["reversal_journal_id"]
    if reservation["status"] != "captured":
        raise DistributionError("INVALID_TRANSITION", "只能冲正已结算的消费", 409)
    wallet = _wallet(conn, tenant_id)
    journal_id = _post(conn, tenant_id, "reversal", delivery_id,
                       {"MAIN:service": -reservation["cost_points"], wallet["available_account_id"]: reservation["cost_points"]}, actor, now, reservation["price_version"])
    conn.execute("UPDATE point_reservations SET status='reversed',reversal_journal_id=? WHERE id=?", (journal_id, delivery_id))
    conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'points.reversed',?)", (actor, tenant_id, delivery_id))
    return journal_id


def wallet_summary(tenant_id, path=None, now=None):
    now = int(time.time() if now is None else now)
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        wallet, price = _wallet(conn, tenant_id), _price(conn)
        from src.services.distribution_policy_service import read_policy
        policy = read_policy(conn)
        depleted = wallet["available"] + wallet["reserved"] < price["delivery_cost_points"]
        return {"available": wallet["available"], "reserved": wallet["reserved"],
                "locked": bool(wallet["locked_reason"]),
                "price_version": price["version"], "delivery_cost_points": price["delivery_cost_points"],
                "points_per_yuan": price["points_per_yuan"], "depleted_since": wallet["depleted_since"],
                "show_main_entry": bool(depleted and wallet["depleted_since"] is not None and now - wallet["depleted_since"] >= policy["depleted_notice_hours"] * 3600)}


def ledger_entries(tenant_id, limit=50, before=None, path=None):
    if type(limit) is not int or not 1 <= limit <= 100 or (before is not None and (type(before) is not int or not 1 <= before <= MAX_POINTS)):
        raise DistributionError("INVALID_ARGUMENT", "分页参数无效")
    with read_connection(path) as conn:
        _wallet(conn, tenant_id)
        rows = conn.execute("""SELECT j.sequence,j.id,j.kind,j.business_ref,j.price_version,j.created_at,
            SUM(CASE WHEN a.kind='available' AND a.tenant_id=j.tenant_id THEN e.delta_points ELSE 0 END) AS available_delta,
            SUM(CASE WHEN a.kind='reserved' AND a.tenant_id=j.tenant_id THEN e.delta_points ELSE 0 END) AS reserved_delta
            FROM point_journals j JOIN point_entries e ON e.journal_id=j.id JOIN point_accounts a ON a.id=e.account_id
            WHERE j.tenant_id=? AND (? IS NULL OR j.sequence<?) GROUP BY j.id ORDER BY j.sequence DESC LIMIT ?""",
                            (tenant_id, before, before, limit)).fetchall()
        return [dict(r) for r in rows]


def publish_pricing(points_per_yuan, delivery_cost_points, actor, path=None, now=None):
    integer_points(points_per_yuan, positive=True)
    integer_points(delivery_cost_points, positive=True)
    _text(actor)
    now = int(time.time() if now is None else now)
    with transaction(path) as conn:
        return _publish_pricing(conn, points_per_yuan, delivery_cost_points, actor, now)


def _publish_pricing(conn, points_per_yuan, delivery_cost_points, actor, now):
    if not conn.in_transaction:
        raise RuntimeError("Publishing pricing requires a transaction")
    integer_points(points_per_yuan, positive=True)
    integer_points(delivery_cost_points, positive=True)
    _text(actor)
    version = _price(conn)["version"] + 1
    conn.execute("INSERT INTO pricing_rules(version,points_per_yuan,delivery_cost_points) VALUES(?,?,?)", (version, points_per_yuan, delivery_cost_points))
    for row in conn.execute("SELECT tenant_id FROM wallets").fetchall():
        _depletion(conn, row[0], now)
    conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,'MAIN','pricing.published',?)", (actor, str(version)))
    return version


def _reconcile(conn):
    balances = {r["id"]: r["balance_points"] for r in conn.execute("SELECT id,balance_points FROM point_accounts")}
    computed = {account_id: 0 for account_id in balances}
    journal_totals = {}
    for row in conn.execute("SELECT journal_id,account_id,delta_points FROM point_entries"):
        computed[row["account_id"]] += row["delta_points"]
        journal_totals[row["journal_id"]] = journal_totals.get(row["journal_id"], 0) + row["delta_points"]
    mismatches = [key for key in balances if balances[key] != computed[key]]
    unbalanced = [key for key, total in journal_totals.items() if total]
    empty = [r[0] for r in conn.execute("SELECT id FROM point_journals WHERE id NOT IN (SELECT journal_id FROM point_entries)")]
    return {"ok": not mismatches and not unbalanced and not empty,
            "account_mismatches": mismatches, "unbalanced_journals": unbalanced, "empty_journals": empty}


def reconcile_points(path=None):
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        return _reconcile(conn)


def audit_wallets(path=None):
    """Scheduled/operational audit: consistent read plus fail-closed locks."""
    with transaction(path) as conn:
        report = _reconcile(conn)
        affected = set()
        for account_id in report["account_mismatches"]:
            owner = conn.execute("SELECT tenant_id FROM point_accounts WHERE id=?", (account_id,)).fetchone()[0]
            if owner == "MAIN":
                affected.update(r[0] for r in conn.execute("SELECT tenant_id FROM wallets"))
            else:
                affected.add(owner)
        for journal_id in report["unbalanced_journals"] + report["empty_journals"]:
            affected.add(conn.execute("SELECT tenant_id FROM point_journals WHERE id=?", (journal_id,)).fetchone()[0])
        for tenant_id in affected:
            updated = conn.execute("UPDATE wallets SET locked_reason='reconciliation_failed' WHERE tenant_id=? AND locked_reason=''", (tenant_id,))
            if updated.rowcount:
                conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES('ledger-audit',?,'wallet.locked',?)", (tenant_id, tenant_id))
        # A later successful scan never silently unlocks a previously frozen wallet.
        return {**report, "affected_tenants": sorted(affected)}
