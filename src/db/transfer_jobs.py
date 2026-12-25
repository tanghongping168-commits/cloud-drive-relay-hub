"""Durable transfer state machine with fencing and bounded frozen balances."""
import json
import re
import secrets
import time

from src.db.distribution import DistributionError, transaction
from src.db import tenant_resources as registry
from src.services import delivery_service as deliveries
from src.services.share_source_service import validated_share_url
from src.services.distribution_limits_service import limit
from src.utils.remote_file_refs import valid_result_reference

SHARE_RETRY_DELAYS = (15, 45, 90)


def _now(now):
    return int(time.time() if now is None else now)


def _leased(conn, job_id, lease_token, now):
    row = conn.execute("""SELECT * FROM transfer_jobs WHERE id=? AND lease_token=? AND lease_until>?
        AND deadline>? AND status IN ('running','remote_done')""", (job_id, lease_token, now, now)).fetchone()
    if not row:
        raise DistributionError("JOB_LEASE_LOST", "任务执行权已失效", 409)
    return row


def _owner_current(conn, row, generation=None):
    return conn.execute("""SELECT 1 FROM cloud_accounts a JOIN tenants t ON t.id=a.tenant_id
        WHERE a.id=? AND a.tenant_id=? AND a.cloud_name=? AND a.credential_generation=?
        AND a.is_active=1 AND a.is_valid=1 AND t.status='active'""",
        (row["account_id"], row["owner_tenant_id"], row["cloud_name"],
         generation if generation is not None else row["credential_generation"])).fetchone() is not None


def _waiting(conn, job_id):
    return conn.execute("SELECT * FROM deliveries WHERE transfer_job_id=? AND status IN ('pending','reconciliation') ORDER BY created_at,id", (job_id,)).fetchall()


def _isolated_delivery(conn, row, operation, now):
    # One locked/suspended wallet must not prevent unrelated waiters settling.
    conn.execute("SAVEPOINT waiter")
    try:
        operation()
        conn.execute("RELEASE waiter")
    except DistributionError as exc:
        conn.execute("ROLLBACK TO waiter")
        conn.execute("RELEASE waiter")
        if exc.code not in {"LEDGER_LOCKED", "TENANT_SUSPENDED", "SHOP_UNAVAILABLE", "RESOURCE_OWNER_CHANGED", "RESOURCE_NOT_READY"}:
            raise
        if exc.code == "SHOP_UNAVAILABLE":
            try:
                deliveries._fail(conn, row, "SHOP_UNAVAILABLE", now)
                return
            except DistributionError as release_error:
                if release_error.code != "LEDGER_LOCKED":
                    raise
        conn.execute("UPDATE deliveries SET status='reconciliation',reason=?,updated_at=? WHERE id=?", (exc.code, now, row["id"]))
        deliveries._event(conn, deliveries._delivery(conn, row["id"]), "delivery.reconciliation", now)


def _recover(conn, now):
    expired = conn.execute("""SELECT * FROM transfer_jobs WHERE deadline<=?
        AND (status IN ('queued','running','remote_done') OR EXISTS(
            SELECT 1 FROM deliveries d WHERE d.transfer_job_id=transfer_jobs.id AND d.status IN ('pending','reconciliation')))""", (now,)).fetchall()
    for row in expired:
        uncertain = row["stage"] in {"remote_started", "remote_done"} or row["status"] == "reconciliation"
        if row["status"] != "succeeded":
            conn.execute("""UPDATE transfer_jobs SET status=?,error_code='TRANSFER_DEADLINE',lease_token=NULL,
                lease_until=NULL,updated_at=? WHERE id=?""", ("reconciliation" if uncertain else "failed", now, row["id"]))
        conn.execute("DELETE FROM transfer_share_checks WHERE job_id=?", (row["id"],))
        for waiter in _waiting(conn, row["id"]):
            _isolated_delivery(conn, waiter, lambda w=waiter: deliveries._fail(conn, w, "TRANSFER_DEADLINE", now), now)
    expired_leases = conn.execute("SELECT * FROM transfer_jobs WHERE status='running' AND lease_until<=? AND deadline>?", (now, now)).fetchall()
    for row in expired_leases:
        if row["stage"] == "remote_started":
            conn.execute("UPDATE transfer_jobs SET status='reconciliation',error_code='REMOTE_OUTCOME_UNKNOWN',lease_token=NULL,lease_until=NULL,updated_at=? WHERE id=?", (now, row["id"]))
            for waiter in _waiting(conn, row["id"]):
                conn.execute("UPDATE deliveries SET status='reconciliation',reason='REMOTE_OUTCOME_UNKNOWN',updated_at=? WHERE id=?", (now, waiter["id"]))
                deliveries._event(conn, deliveries._delivery(conn, waiter["id"]), "delivery.reconciliation", now)
        else:
            conn.execute("UPDATE transfer_jobs SET status='queued',lease_token=NULL,lease_until=NULL,updated_at=? WHERE id=?", (now, row["id"]))


def recover_jobs(path=None, *, now=None):
    with transaction(path) as conn:
        _recover(conn, _now(now))


def claim_job(path=None, *, now=None, lease_seconds=180):
    now = _now(now)
    if type(lease_seconds) is not int or not 15 <= lease_seconds <= 300:
        raise DistributionError("INVALID_ARGUMENT", "任务租期无效")
    with transaction(path) as conn:
        _recover(conn, now)
        caps = (limit("RUNNING_GLOBAL", conn), limit("RUNNING_PER_CLOUD", conn), limit("RUNNING_PER_OWNER_CLOUD", conn))
        row = conn.execute("""SELECT j.* FROM transfer_jobs j WHERE j.deadline>?
            AND (j.status='queued' OR (j.status='remote_done' AND COALESCE(j.lease_until,0)<=?))
            AND NOT EXISTS(SELECT 1 FROM transfer_share_checks c WHERE c.job_id=j.id AND c.retry_at>?)
            AND ((SELECT count(*) FROM transfer_jobs r WHERE r.status IN ('running','remote_done') AND r.lease_until>?)
                +(SELECT count(*) FROM transfer_recovery_checks p WHERE p.status='running' AND p.lease_until>?))<?
            AND (SELECT count(*) FROM transfer_jobs r WHERE r.cloud_name=j.cloud_name
                 AND r.status IN ('running','remote_done') AND r.lease_until>?)
                +(SELECT count(*) FROM transfer_recovery_checks p JOIN transfer_jobs r ON r.id=p.job_id
                  WHERE p.status='running' AND p.lease_until>? AND r.cloud_name=j.cloud_name)<?
            AND (SELECT count(*) FROM transfer_jobs r WHERE r.owner_tenant_id=j.owner_tenant_id AND r.cloud_name=j.cloud_name
                 AND r.status IN ('running','remote_done') AND r.lease_until>?)
                +(SELECT count(*) FROM transfer_recovery_checks p JOIN transfer_jobs r ON r.id=p.job_id
                  WHERE p.status='running' AND p.lease_until>? AND r.cloud_name=j.cloud_name
                    AND r.owner_tenant_id=j.owner_tenant_id)<?
            AND EXISTS(SELECT 1 FROM tenants t WHERE t.id=j.owner_tenant_id AND t.status='active')
            AND EXISTS(SELECT 1 FROM deliveries d JOIN tenants t ON t.id=d.request_tenant_id
                WHERE d.transfer_job_id=j.id AND d.status IN ('pending','reconciliation') AND t.status='active')
            ORDER BY CASE WHEN j.status='remote_done' THEN 0 ELSE 1 END,j.updated_at,j.created_at,j.id LIMIT 1""",
            (now, now, now, now, now, caps[0], now, now, caps[1], now, now, caps[2])).fetchone()
        if not row:
            return None
        token = secrets.token_hex(32)
        status = "remote_done" if row["stage"] == "remote_done" else "running"
        conn.execute("UPDATE transfer_jobs SET status=?,lease_token=?,lease_until=?,attempts=attempts+1,updated_at=? WHERE id=?",
                     (status, token, min(now + lease_seconds, row["deadline"]), now, row["id"]))
        return dict(conn.execute("SELECT * FROM transfer_jobs WHERE id=?", (row["id"],)).fetchone())


def heartbeat(job_id, lease_token, path=None, *, now=None):
    now = _now(now)
    with transaction(path) as conn:
        row = _leased(conn, job_id, lease_token, now)
        conn.execute("UPDATE transfer_jobs SET lease_until=?,updated_at=? WHERE id=?", (min(now + 180, row["deadline"]), now, job_id))


def defer_before_remote(job_id, lease_token, path=None, *, now=None):
    now = _now(now)
    with transaction(path) as conn:
        row = _leased(conn, job_id, lease_token, now)
        if row["stage"] != "prepared":
            raise DistributionError("INVALID_TRANSITION", "已开始远端操作", 409)
        conn.execute("UPDATE transfer_jobs SET status='queued',lease_token=NULL,lease_until=NULL,updated_at=? WHERE id=?", (now, job_id))


def mark_remote_started(job_id, lease_token, path=None, *, now=None):
    now = _now(now)
    with transaction(path) as conn:
        row = _leased(conn, job_id, lease_token, now)
        if row["stage"] != "prepared":
            raise DistributionError("INVALID_TRANSITION", "任务已开始远端操作", 409)
        if not _owner_current(conn, row):
            raise DistributionError("RESOURCE_OWNER_CHANGED", "账号状态已变化", 409)
        subject = conn.execute("SELECT provider_subject FROM cloud_accounts WHERE id=?", (row["account_id"],)).fetchone()[0]
        conn.execute("INSERT INTO transfer_remote_intents VALUES(?,?,?,?,?,?)", (
            job_id, row["owner_tenant_id"], row["account_id"], row["credential_generation"], subject, now))
        conn.execute("UPDATE transfer_jobs SET stage='remote_started',updated_at=? WHERE id=?", (now, job_id))


def _validated_result(row, result):
    if not isinstance(result, dict) or set(result) != {"file_id", "share_link", "name", "credential_generation"}:
        raise DistributionError("INVALID_REMOTE_RESULT", "远端结果需要人工核对", 409)
    generation, file_id, name = result["credential_generation"], result["file_id"], result["name"]
    if (type(generation) is not int or not 1 <= generation <= 2**63 - 1
            or not valid_result_reference(file_id, row["cloud_name"])
            or not isinstance(name, str) or len(name) > 1024):
        raise DistributionError("INVALID_REMOTE_RESULT", "远端结果需要人工核对", 409)
    url, _ = validated_share_url(result["share_link"], row["cloud_name"])
    # Historical jobs may carry a key made by an older canonicalizer. Also
    # compare their original URL so a provider cannot return that source as new.
    if registry.source_digest(url) in {row["source_key"], registry.source_digest(row["source_url"])}:
        raise DistributionError("INVALID_REMOTE_RESULT", "远端未生成新分享", 409)
    try:
        file_id.encode("utf-8"), name.encode("utf-8")
    except UnicodeError as exc:
        raise DistributionError("INVALID_REMOTE_RESULT", "远端结果编码无效", 409) from exc
    return {"file_id": file_id, "share_link": url, "name": name, "credential_generation": generation}


def record_remote_result(job_id, lease_token, result, path=None, *, now=None, handle=None):
    """Durably save provider evidence before registry/ledger writes can fail."""
    now = _now(now)
    with transaction(path) as conn:
        row = _leased(conn, job_id, lease_token, now)
        if row["stage"] != "remote_started":
            raise DistributionError("INVALID_TRANSITION", "任务未进入远端操作", 409)
        result = _validated_result(row, result)
        if not _owner_current(conn, row, result["credential_generation"]):
            raise DistributionError("RESOURCE_OWNER_CHANGED", "远端完成时账号已变化", 409)
        if handle is not None and ((handle.tenant_id, handle.account_id, handle.generation) != (
                row["owner_tenant_id"], row["account_id"], row["credential_generation"])
                or not conn.execute("""SELECT 1 FROM agent_account_leases WHERE tenant_id=? AND account_id=?
                    AND token=? AND expires_at>?""", (handle.tenant_id,handle.account_id,handle.lease,now)).fetchone()):
            raise DistributionError("ACCOUNT_LEASE_LOST", "远端结果留证的账号操作权已变化", 409)
        conn.execute("""UPDATE transfer_jobs SET status='remote_done',stage='remote_done',remote_result=?,
            credential_generation=?,updated_at=? WHERE id=?""", (json.dumps(result, ensure_ascii=True), result["credential_generation"], now, job_id))


def complete_job(job_id, lease_token, path=None, *, now=None):
    now = _now(now)
    with transaction(path) as conn:
        row = _leased(conn, job_id, lease_token, now)
        if row["status"] != "remote_done" or not row["remote_result"]:
            raise DistributionError("INVALID_TRANSITION", "任务尚无可靠远端结果", 409)
        result = _validated_result(row, json.loads(row["remote_result"]))
        return _complete_remote(conn, row, result, now)


def _complete_remote(conn, row, result, now):
    """Shared atomic posting; recovered late results never charge old deliveries."""
    resource_id = registry.register_resource(conn, row["owner_tenant_id"], row["account_id"], result["credential_generation"],
                      row["source_url"], row["cloud_name"], result["file_id"], result["share_link"], result["name"],
                      now=now, creation_job_id=row["id"])
    for waiter in _waiting(conn, row["id"]):
        def finish(w=waiter):
            if row["deadline"] <= now:
                deliveries._fail(conn, w, "TRANSFER_DEADLINE", now)
            else:
                deliveries._succeed(conn, w, row["owner_tenant_id"], resource_id, "TRANSFER_SUCCEEDED", now)
        _isolated_delivery(conn, waiter, finish, now)
    conn.execute("DELETE FROM transfer_share_checks WHERE job_id=?", (row["id"],))
    conn.execute("UPDATE transfer_jobs SET status='succeeded',resource_id=?,lease_token=NULL,lease_until=NULL,error_code=NULL,updated_at=? WHERE id=?",
                 (resource_id, now, row["id"]))
    return resource_id


def fail_before_remote(job_id, lease_token, *, source_bad=False, path=None, now=None):
    """Only failures before the side-effect fence may trigger automatic fallback."""
    if type(source_bad) is not bool:
        raise DistributionError("INVALID_ARGUMENT", "来源状态无效")
    now = _now(now)
    with transaction(path) as conn:
        row = _leased(conn, job_id, lease_token, now)
        if row["stage"] != "prepared":
            raise DistributionError("INVALID_TRANSITION", "远端操作可能已生效，不能盲目重试", 409)
        _known_failure(conn, row, source_bad, now)


def fail_without_mutation(job_id, lease_token, path=None, *, now=None):
    """Trusted worker proof from an audited adapter trace, not a visitor flag."""
    now = _now(now)
    with transaction(path) as conn:
        row = _leased(conn, job_id, lease_token, now)
        if row["stage"] != "remote_started":
            raise DistributionError("INVALID_TRANSITION", "任务阶段不匹配", 409)
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES('worker',?,'job.no_mutation_v1',?)", (row["owner_tenant_id"], job_id))
        _known_failure(conn, row, False, now)


def _known_failure(conn, row, source_bad, now):
    reason = "SOURCE_UNAVAILABLE" if source_bad else "ACCOUNT_UNAVAILABLE"
    conn.execute("UPDATE transfer_jobs SET status='failed',error_code=?,lease_token=NULL,lease_until=NULL,updated_at=? WHERE id=?", (reason, now, row["id"]))
    for waiter in _waiting(conn, row["id"]):
        def finish(w=waiter):
            deliveries.active_shop(conn, w["request_tenant_id"])
            if source_bad:
                deliveries._fail(conn, w, reason, now)
            else:
                deliveries._release(conn, w, now)
                if row["owner_tenant_id"] == "MAIN":
                    deliveries._succeed(conn, w, None, None, "PLATFORM_FAILED", now)
                else:
                    deliveries._route(conn, w, "MAIN", "AGENT_FAILED", now)
        _isolated_delivery(conn, waiter, finish, now)


def mark_uncertain(job_id, lease_token, path=None, *, now=None):
    now = _now(now)
    with transaction(path) as conn:
        row = _leased(conn, job_id, lease_token, now)
        if row["stage"] not in {"remote_started", "remote_done"}:
            raise DistributionError("INVALID_TRANSITION", "尚未开始远端操作", 409)
        _mark_uncertain(conn, job_id, "REMOTE_OUTCOME_UNKNOWN", now)


def _mark_uncertain(conn, job_id, reason, now):
    conn.execute("DELETE FROM transfer_share_checks WHERE job_id=?", (job_id,))
    conn.execute("""UPDATE transfer_jobs SET status='reconciliation',error_code=?,lease_token=NULL,
        lease_until=NULL,updated_at=? WHERE id=?""", (reason, now, job_id))
    for waiter in _waiting(conn, job_id):
        conn.execute("UPDATE deliveries SET status='reconciliation',reason=?,updated_at=? WHERE id=?",
                     (reason, now, waiter["id"]))
        deliveries._event(conn, deliveries._delivery(conn, waiter["id"]), "delivery.reconciliation", now)


def defer_share_verification(job_id, lease_token, path=None, *, definitive=False, now=None):
    """Retry only the access check for an existing share; retain its write receipt."""
    now = _now(now)
    with transaction(path) as conn:
        row = _leased(conn, job_id, lease_token, now)
        if row["status"] != "remote_done" or not row["remote_result"]:
            raise DistributionError("INVALID_TRANSITION", "任务尚无可复核的分享回执", 409)
        saved = conn.execute("SELECT attempts FROM transfer_share_checks WHERE job_id=?", (job_id,)).fetchone()
        attempts = saved[0] if saved else 0
        if definitive or attempts == len(SHARE_RETRY_DELAYS) or now + SHARE_RETRY_DELAYS[attempts] >= row["deadline"]:
            _mark_uncertain(conn, job_id, "SHARE_NOT_VERIFIED", now)
            return
        conn.execute("""INSERT INTO transfer_share_checks(job_id,attempts,retry_at) VALUES(?,?,?)
            ON CONFLICT(job_id) DO UPDATE SET attempts=excluded.attempts,retry_at=excluded.retry_at""",
                     (job_id, attempts + 1, now + SHARE_RETRY_DELAYS[attempts]))
        conn.execute("""UPDATE transfer_jobs SET lease_token=NULL,lease_until=NULL,error_code='SHARE_CHECK_PENDING',
            updated_at=? WHERE id=?""", (now, job_id))


def resolve_uncertain(job_id, actor, *, confirmed_failure=False, result=None, path=None, now=None):
    """Trusted operations only; the MAIN workbench must authenticate evidence."""
    now = _now(now)
    with transaction(path) as conn:
        return _resolve_uncertain(conn, job_id, actor, confirmed_failure=confirmed_failure, result=result, now=now)


def _resolve_uncertain(conn, job_id, actor, *, confirmed_failure=False, result=None, now):
    if not conn.in_transaction:
        raise RuntimeError("Recovery requires the caller's transaction")
    if (not isinstance(actor, str) or not re.fullmatch(r"[a-zA-Z0-9_:@.-]{1,128}", actor)
            or type(confirmed_failure) is not bool or confirmed_failure == (result is not None)):
        raise DistributionError("INVALID_ARGUMENT", "请选择有证据的成功或确定失败")
    row = conn.execute("SELECT * FROM transfer_jobs WHERE id=? AND status='reconciliation'", (job_id,)).fetchone()
    if not row:
        raise DistributionError("INVALID_TRANSITION", "任务不在待核对状态", 409)
    conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'job.reconciled',?)", (actor, row["owner_tenant_id"], job_id))
    if confirmed_failure:
        if row["deadline"] <= now:
            conn.execute("UPDATE transfer_jobs SET status='failed',error_code='TRANSFER_DEADLINE',updated_at=? WHERE id=?", (now, job_id))
            for waiter in _waiting(conn, job_id):
                _isolated_delivery(conn, waiter, lambda w=waiter: deliveries._fail(conn, w, "TRANSFER_DEADLINE", now), now)
        else:
            _known_failure(conn, row, False, now)
        return
    result = _validated_result(row, result)
    resource_id = registry.register_resource(conn, row["owner_tenant_id"], row["account_id"], result["credential_generation"],
                      row["source_url"], row["cloud_name"], result["file_id"], result["share_link"], result["name"], now=now)
    for waiter in _waiting(conn, job_id):
        def finish(w=waiter):
            if row["deadline"] <= now:
                deliveries._fail(conn, w, "TRANSFER_DEADLINE", now)
            else:
                deliveries._succeed(conn, w, row["owner_tenant_id"], resource_id, "RECONCILED", now)
        _isolated_delivery(conn, waiter, finish, now)
    conn.execute("UPDATE transfer_jobs SET status='succeeded',stage='remote_done',remote_result=?,resource_id=?,updated_at=? WHERE id=?",
                 (json.dumps(result, ensure_ascii=True), resource_id, now, job_id))
