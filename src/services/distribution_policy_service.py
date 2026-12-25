"""One versioned MAIN policy, read in the caller's transaction without caching."""
import json

from src.db.distribution import DistributionError, read_connection

CONFIG_KEY = "distribution_runtime_policy"
DEFAULT_HOURS = 168


def read_policy(conn):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='system_config'").fetchone():
        return {"version": 1, "depleted_notice_hours": DEFAULT_HOURS}
    row = conn.execute("SELECT config_value FROM system_config WHERE config_key=?", (CONFIG_KEY,)).fetchone()
    if row is None:
        return {"version": 1, "depleted_notice_hours": DEFAULT_HOURS}
    try:
        data = json.loads(row[0])
        if (not isinstance(data, dict) or set(data) != {"version", "depleted_notice_hours"}
                or type(data["version"]) is not int or not 1 <= data["version"] < 2**53
                or type(data["depleted_notice_hours"]) is not int or not 1 <= data["depleted_notice_hours"] <= 8760):
            raise ValueError()
        return data
    except (ValueError, TypeError, RecursionError) as exc:
        raise DistributionError("POLICY_INVALID", "分销策略配置异常，请由总站核查", 503) from exc


def current_policy(path=None):
    with read_connection(path) as conn:
        return read_policy(conn)


def publish_policy(expected, hours, reason, actor, key, path=None, now=None):
    if type(expected) is not int or not 1 <= expected < 2**53 - 1 or type(hours) is not int or not 1 <= hours <= 8760:
        raise DistributionError("INVALID_ARGUMENT", "策略版本或提示时长无效（1-8760 小时）")
    def work(conn, timestamp):
        policy = read_policy(conn)
        if policy["version"] != expected:
            raise DistributionError("VERSION_CONFLICT", "策略版本已变化，请刷新", 409)
        value = {"version": expected + 1, "depleted_notice_hours": hours}
        conn.execute("""INSERT INTO system_config(config_key,config_value) VALUES(?,?)
            ON CONFLICT(config_key) DO UPDATE SET config_value=excluded.config_value,updated_at=CURRENT_TIMESTAMP""",
                     (CONFIG_KEY, json.dumps(value, separators=(",", ":"))))
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,'MAIN','policy.published',?)", (actor, str(value["version"])))
        return value
    from src.services.distribution_admin_service import _operation
    return _operation(actor, key, "policy.publish", "MAIN", reason,
                      {"expected": expected, "depleted_notice_hours": hours}, work, path, now)
