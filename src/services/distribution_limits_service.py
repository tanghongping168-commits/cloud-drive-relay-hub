"""Cross-process limits checked in the same transaction as queue admission."""
import json
import os
import time

from src.db.distribution import DistributionError, read_connection

DEFAULTS = {
    "PENDING_PER_SHOP": 30,
    "QUEUED_GLOBAL": 500,
    "MAIN_JOBS_PER_UTC_DAY": 1000,
    "RUNNING_GLOBAL": 4,
    "RUNNING_PER_CLOUD": 2,
    "RUNNING_PER_OWNER_CLOUD": 1,
    "MAINTENANCE_RUNNING": 2,
    "ACCOUNT_CHECK_SECONDS": 21600,
}
CAPACITY_KEY = "distribution_capacity_policy"
MANAGED_LIMITS = (
    "PENDING_PER_SHOP", "QUEUED_GLOBAL", "MAIN_JOBS_PER_UTC_DAY",
    "RUNNING_GLOBAL", "RUNNING_PER_CLOUD", "RUNNING_PER_OWNER_CLOUD",
)


def configured_limit(name):
    from flask import current_app, has_app_context
    key = "DISTRIBUTION_" + name
    raw = current_app.config.get(key) if has_app_context() else None
    if raw is None:
        raw = os.getenv(key, str(DEFAULTS[name]))
    if isinstance(raw, bool) or len(str(raw)) > 6 or not str(raw).isascii() or not str(raw).isdigit():
        raise DistributionError("INSECURE_CONFIGURATION", "代理系统容量配置无效", 503)
    value = int(raw)
    if not 1 <= value <= 100000:
        raise DistributionError("INSECURE_CONFIGURATION", "代理系统容量配置无效", 503)
    return value


def _valid_overrides(values):
    return (isinstance(values, dict) and set(values) == set(MANAGED_LIMITS)
            and all(value is None or (type(value) is int
                    and (0 if name == "MAIN_JOBS_PER_UTC_DAY" else 1) <= value <= 100000)
                    for name, value in values.items()))


def read_capacity(conn):
    default = {"version": 1, "overrides": dict.fromkeys(MANAGED_LIMITS)}
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='system_config'").fetchone():
        return default
    row = conn.execute("SELECT config_value FROM system_config WHERE config_key=?", (CAPACITY_KEY,)).fetchone()
    if row is None:
        return default
    try:
        data = json.loads(row[0])
        if (not isinstance(data, dict) or set(data) != {"version", "overrides"}
                or type(data["version"]) is not int or not 1 <= data["version"] < 2**53
                or not _valid_overrides(data["overrides"])):
            raise ValueError()
        return data
    except (ValueError, TypeError, RecursionError) as exc:
        raise DistributionError("CAPACITY_INVALID", "分销容量策略异常，请由总站核查", 503) from exc


def limit(name, conn=None):
    ceiling = configured_limit(name)
    if conn is None or name not in MANAGED_LIMITS:
        return ceiling
    override = read_capacity(conn)["overrides"][name]
    return ceiling if override is None else min(ceiling, override)


def current_capacity(path=None, now=None):
    now = int(time.time()) if now is None else int(now)
    day_start = now - now % 86400
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        policy = read_capacity(conn)
        limits = []
        for name in MANAGED_LIMITS:
            ceiling, override = configured_limit(name), policy["overrides"][name]
            limits.append({"name": name, "override": override, "ceiling": ceiling,
                           "effective": ceiling if override is None else min(ceiling, override)})
        queue = conn.execute("SELECT count(*) FROM transfer_jobs WHERE status IN ('queued','running','remote_done')").fetchone()[0]
        running = conn.execute("SELECT count(*) FROM transfer_jobs WHERE status IN ('running','remote_done') AND lease_until>?", (now,)).fetchone()[0]
        main_used = conn.execute("SELECT count(*) FROM transfer_jobs WHERE owner_tenant_id='MAIN' AND created_at>=? AND created_at<?", (day_start, day_start+86400)).fetchone()[0]
        budget = next(item["effective"] for item in limits if item["name"] == "MAIN_JOBS_PER_UTC_DAY")
        return {"version": policy["version"], "limits": limits, "usage": {
            "queue_jobs": str(queue), "leased_jobs": str(running), "main_jobs_utc_day": str(main_used),
            "main_budget_remaining": str(max(0, budget-main_used)), "day_start": day_start,
            "day_end": day_start+86400, "as_of": now}}


def publish_capacity(expected, overrides, reason, actor, key, path=None, now=None):
    if type(expected) is not int or not 1 <= expected < 2**53-1 or not _valid_overrides(overrides):
        raise DistributionError("INVALID_ARGUMENT", "容量版本或限制无效，请使用整数或恢复部署值")
    def work(conn, timestamp):
        policy = read_capacity(conn)
        if policy["version"] != expected:
            raise DistributionError("VERSION_CONFLICT", "容量策略已变化，请刷新后重新核对", 409)
        for name, value in overrides.items():
            ceiling = configured_limit(name)
            if value is not None and value > ceiling:
                raise DistributionError("CAPACITY_CEILING", "不能超过部署安全上限，请先完成容量验收并调整部署配置", 409)
        result = {"version": expected+1, "overrides": overrides}
        conn.execute("""INSERT INTO system_config(config_key,config_value) VALUES(?,?)
            ON CONFLICT(config_key) DO UPDATE SET config_value=excluded.config_value,updated_at=CURRENT_TIMESTAMP""",
                     (CAPACITY_KEY, json.dumps(result, separators=(",", ":"))))
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,'MAIN','capacity.published',?)", (actor, str(result["version"])))
        return result
    from src.services.distribution_admin_service import _operation
    return _operation(actor, key, "capacity.publish", "MAIN", reason,
                      {"expected": expected, "overrides": overrides}, work, path, now)


def admit_delivery(conn, tenant_id):
    pending = conn.execute("""SELECT count(*) FROM deliveries WHERE request_tenant_id=?
        AND status IN ('pending','reconciliation')""", (tenant_id,)).fetchone()[0]
    if pending >= limit("PENDING_PER_SHOP", conn):
        raise DistributionError("SHOP_BUSY", "店铺正在处理较多领取，请稍后重试", 429)


def admit_job(conn, owner, now):
    queued = conn.execute("SELECT count(*) FROM transfer_jobs WHERE status IN ('queued','running','remote_done')").fetchone()[0]
    if queued >= limit("QUEUED_GLOBAL", conn):
        return "PLATFORM_QUEUE_FULL" if owner == "MAIN" else "QUEUE_FULL"
    if owner == "MAIN":
        day_start = now - now % 86400
        used = conn.execute("SELECT count(*) FROM transfer_jobs WHERE owner_tenant_id='MAIN' AND created_at>=? AND created_at<?",
                            (day_start, day_start + 86400)).fetchone()[0]
        if used >= limit("MAIN_JOBS_PER_UTC_DAY", conn):
            return "PLATFORM_BUDGET_EXHAUSTED"
    return None
