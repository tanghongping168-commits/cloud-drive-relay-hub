"""Durable bounded health checks, reusing the tenant-scoped account inspector."""
import secrets
import time

from src.db.distribution import DistributionError, transaction
from src.services.agent_account_service import inspect_account
from src.services.distribution_limits_service import limit


def _claim(path, now):
    cap = limit("MAINTENANCE_RUNNING")
    with transaction(path) as conn:
        if conn.execute("SELECT count(*) FROM agent_account_maintenance WHERE lease_until>?", (now,)).fetchone()[0] >= cap:
            return None
        row = conn.execute("""SELECT a.id,a.tenant_id FROM cloud_accounts a JOIN tenants t ON t.id=a.tenant_id
            LEFT JOIN agent_account_maintenance m ON m.account_id=a.id AND m.tenant_id=a.tenant_id
            WHERE a.tenant_id<>'MAIN' AND a.is_active=1 AND t.status='active' AND t.kind='agent'
            AND COALESCE(m.next_check_at,0)<=? AND COALESCE(m.lease_until,0)<=?
            AND NOT EXISTS(SELECT 1 FROM agent_account_leases l WHERE l.account_id=a.id AND l.expires_at>?)
            AND NOT EXISTS(SELECT 1 FROM transfer_jobs j WHERE j.account_id=a.id AND j.status IN ('queued','running','remote_done','reconciliation'))
            ORDER BY COALESCE(m.next_check_at,0),a.id LIMIT 1""", (now, now, now)).fetchone()
        if not row:
            return None
        token = secrets.token_hex(24)
        conn.execute("""INSERT INTO agent_account_maintenance(account_id,tenant_id,lease_token,lease_until,attempts,updated_at)
            VALUES(?,?,?,?,1,?) ON CONFLICT(account_id) DO UPDATE SET lease_token=excluded.lease_token,
            lease_until=excluded.lease_until,attempts=attempts+1,updated_at=excluded.updated_at""",
            (row["id"], row["tenant_id"], token, now + 300, now))
        return {"account_id": row["id"], "tenant_id": row["tenant_id"], "token": token}


def run_one(path=None, *, clock=time.time, inspector=None):
    interval = limit("ACCOUNT_CHECK_SECONDS")
    if not 300 <= interval <= 86400:
        raise DistributionError("INSECURE_CONFIGURATION", "账号检测周期必须为 300 至 86400 秒", 503)
    task = _claim(path, int(clock()))
    if not task:
        return None
    result, code = "error", "ACCOUNT_INSPECTION_FAILED"
    try:
        response = (inspector or inspect_account)(task["tenant_id"], task["account_id"], None, path=path)
        if not isinstance(response, dict) or type(response.get("verified")) is not bool:
            raise ValueError("Invalid inspection result")
        result, code = ("verified", None) if response["verified"] else ("invalid", "AUTHENTICATION_FAILED")
    except DistributionError as exc:
        if exc.code in {"ACCOUNT_BUSY", "ACCOUNT_CHANGED", "TENANT_UNAVAILABLE", "ACCOUNT_NOT_FOUND", "ACCOUNT_UNAVAILABLE"}:
            result, code = "deferred", exc.code
        elif exc.code in {"CREDENTIAL_KEYS_UNAVAILABLE", "CREDENTIAL_UNAVAILABLE"}:
            code = exc.code
    except Exception:
        pass  # Provider exception text may contain credentials.
    now = int(clock())
    with transaction(path) as conn:
        row = conn.execute("""SELECT * FROM agent_account_maintenance WHERE account_id=? AND tenant_id=?
            AND lease_token=? AND lease_until>?""", (task["account_id"], task["tenant_id"], task["token"], now)).fetchone()
        if not row:
            return {"account_id": task["account_id"], "result": "lease_lost"}
        failures = 0 if result == "verified" else row["failures"] + (result != "deferred")
        delay = interval if result == "verified" else (60 if result == "deferred" else min(3600, 300 * 2 ** min(failures - 1, 4)))
        conn.execute("""UPDATE agent_account_maintenance SET next_check_at=?,lease_token=NULL,lease_until=NULL,
            failures=?,last_result=?,error_code=?,updated_at=? WHERE account_id=? AND tenant_id=? AND lease_token=?""",
            (now + delay, failures, result, code, now, task["account_id"], task["tenant_id"], task["token"]))
    return {"account_id": task["account_id"], "result": result, "next_check_at": now + delay}
