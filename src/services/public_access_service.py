"""Durable public admission budgets; separate from points and cloud job limits."""
import json
import os
import time

from src.db.distribution import DistributionError, read_connection, transaction

POLICY_KEY = "distribution_public_access_policy"
DEFAULTS = {
    "REGISTRATIONS_PER_UTC_DAY": 1000,
    "SEARCHES_PER_UTC_DAY": 10000,
    "SEARCHES_PER_SHOP_UTC_DAY": 1000,
    "SEARCHES_PER_5_MINUTES": 200,
}
SEARCH_SCOPES = (
    ("SEARCHES_PER_UTC_DAY", "public-search-day", 86400),
    ("SEARCHES_PER_SHOP_UTC_DAY", "public-search-shop-day", 86400),
    ("SEARCHES_PER_5_MINUTES", "public-search-burst", 300),
)


def configured_limit(name, settings=None):
    key = "DISTRIBUTION_PUBLIC_" + name
    if settings is None:
        from flask import current_app, has_app_context
        raw = current_app.config.get(key) if has_app_context() else None
        if raw is None:
            raw = os.getenv(key, DEFAULTS[name])
    else:
        raw = settings.get(key, DEFAULTS[name])
    text = str(raw)
    if isinstance(raw, bool) or not text.isascii() or not text.isdigit() or len(text) > 6 or not 0 <= int(text) <= 100000:
        raise DistributionError("INSECURE_CONFIGURATION", "公开访问预算配置无效", 503)
    return int(text)


def _valid_overrides(values):
    return (isinstance(values, dict) and set(values) == set(DEFAULTS)
            and all(value is None or type(value) is int and 0 <= value <= 100000 for value in values.values()))


def read_policy(conn):
    default = {"version": 1, "overrides": dict.fromkeys(DEFAULTS)}
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='system_config'").fetchone():
        return default
    row = conn.execute("SELECT config_value FROM system_config WHERE config_key=?", (POLICY_KEY,)).fetchone()
    if row is None:
        return default
    try:
        data = json.loads(row[0])
        if (not isinstance(data, dict) or set(data) != {"version", "overrides"}
                or type(data["version"]) is not int or not 1 <= data["version"] < 2**53
                or not _valid_overrides(data["overrides"])):
            raise ValueError()
        return data
    except (TypeError, ValueError, RecursionError) as exc:
        raise DistributionError("PUBLIC_POLICY_INVALID", "公开访问策略异常，请由总站核查", 503) from exc


def _effective(policy, name):
    ceiling = configured_limit(name)
    override = policy["overrides"][name]
    return ceiling if override is None else min(ceiling, override)


def _registrations(conn, now):
    start = now - now % 86400
    return conn.execute("""SELECT count(*) FROM tenants WHERE kind='agent'
        AND created_at>=datetime(?,'unixepoch') AND created_at<datetime(?,'unixepoch')""",
        (start, start+86400)).fetchone()[0]


def _exhausted(code, message, window, now):
    error = DistributionError(code, message, 429)
    error.retry_after = window - now % window
    return error


def admit_registration(conn, now):
    if not conn.in_transaction:
        raise RuntimeError("Registration admission requires the account transaction")
    budget = _effective(read_policy(conn), "REGISTRATIONS_PER_UTC_DAY")
    if _registrations(conn, now) >= budget:
        raise _exhausted("REGISTRATION_BUDGET_EXHAUSTED", "今日开店名额已用尽，请稍后再试", 86400, now)


def admit_search(tenant_id, visitor, path=None, now=None):
    from src.services.shop_ticket_service import visitor_ref
    now = int(time.time()) if now is None else int(now)
    with transaction(path) as conn:
        visitor_ref(conn, tenant_id, visitor, now)
        policy = read_policy(conn)
        # All counters commit together, before any upstream work and without a
        # write lock over network I/O. An accepted failed/empty search still costs capacity.
        for name, scope, window in SEARCH_SCOPES:
            identity = tenant_id if name == "SEARCHES_PER_SHOP_UTC_DAY" else "all"
            bucket = now // window
            row = conn.execute("SELECT hits FROM distribution_limits WHERE scope=? AND identity=? AND bucket=?",
                               (scope, identity, bucket)).fetchone()
            if (row[0] if row else 0) >= _effective(policy, name):
                code = "SHOP_SEARCH_BUDGET_EXHAUSTED" if name == "SEARCHES_PER_SHOP_UTC_DAY" else "SEARCH_BUDGET_EXHAUSTED"
                message = "本店今日搜索预算已用尽" if name == "SEARCHES_PER_SHOP_UTC_DAY" else "全站搜索繁忙或预算已用尽，请稍后重试"
                raise _exhausted(code, message, window, now)
            conn.execute("""INSERT INTO distribution_limits(scope,identity,bucket,hits,expires_at) VALUES(?,?,?,1,?)
                ON CONFLICT(scope,identity,bucket) DO UPDATE SET hits=hits+1""",
                (scope, identity, bucket, (bucket+1)*window))


def current_policy(path=None, now=None):
    now = int(time.time()) if now is None else int(now)
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        policy = read_policy(conn)
        limits = []
        for name, override in policy["overrides"].items():
            ceiling = configured_limit(name)
            limits.append({"name": name, "override": override, "ceiling": ceiling,
                           "effective": ceiling if override is None else min(ceiling, override)})
        usage = {"registrations_utc_day": str(_registrations(conn, now)), "day_start": now-now%86400,
                 "day_end": now-now%86400+86400, "burst_start": now-now%300, "burst_end": now-now%300+300, "as_of": now}
        for name, scope, window in SEARCH_SCOPES:
            row = conn.execute("SELECT COALESCE(max(hits),0) FROM distribution_limits WHERE scope=? AND bucket=?",
                               (scope, now//window)).fetchone()
            key = {"SEARCHES_PER_UTC_DAY": "searches_utc_day", "SEARCHES_PER_SHOP_UTC_DAY": "busiest_shop_searches_utc_day",
                   "SEARCHES_PER_5_MINUTES": "searches_5_minutes"}[name]
            usage[key] = str(row[0])
        return {"version": policy["version"], "limits": limits, "usage": usage}


def publish_policy(expected, overrides, reason, actor, key, path=None, now=None):
    if type(expected) is not int or not 1 <= expected < 2**53-1 or not _valid_overrides(overrides):
        raise DistributionError("INVALID_ARGUMENT", "访问预算版本或限制无效，请使用整数或恢复部署值")
    def work(conn, timestamp):
        if read_policy(conn)["version"] != expected:
            raise DistributionError("VERSION_CONFLICT", "访问预算已变化，请刷新后重新核对", 409)
        for name, value in overrides.items():
            if value is not None and value > configured_limit(name):
                raise DistributionError("PUBLIC_BUDGET_CEILING", "不能超过部署访问预算上限", 409)
        result = {"version": expected+1, "overrides": overrides}
        conn.execute("""INSERT INTO system_config(config_key,config_value) VALUES(?,?)
            ON CONFLICT(config_key) DO UPDATE SET config_value=excluded.config_value,updated_at=CURRENT_TIMESTAMP""",
            (POLICY_KEY, json.dumps(result, separators=(",", ":"))))
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,'MAIN','public_access.published',?)",
                     (actor, str(result["version"])))
        return result
    from src.services.distribution_admin_service import _operation
    return _operation(actor, key, "public_access.publish", "MAIN", reason, {"expected": expected, "overrides": overrides}, work, path, now)
