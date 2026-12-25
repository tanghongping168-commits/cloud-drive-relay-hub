"""Bounded worker. Reuses cloud adapters, not the legacy committing pipeline."""
from contextlib import contextmanager, nullcontext
import json
import threading
import time

from src.db.distribution import DistributionError, database_path, read_connection, transaction
from src.db import transfer_jobs as jobs
from src.db import transfer_checkpoints, transfer_remote_files
from src.services.agent_account_service import transfer_account_client
from src.services.credential_vault import private_cloud_operation
from src.services.distribution_provider_policy import approved_transfers


def _check_source(url):
    from src.services.link_checker import check_link
    return check_link(url, force_refresh=True)


@contextmanager
def _keepalive(job, handle, path, clock):
    stopped, lost = threading.Event(), threading.Event()

    def renew():
        while not stopped.wait(30):
            try:
                jobs.heartbeat(job["id"], job["lease_token"], path, now=int(clock()))
                now = int(time.time())
                with transaction(path) as conn:
                    changed = conn.execute("""UPDATE agent_account_leases SET expires_at=?
                        WHERE account_id=? AND tenant_id=? AND token=? AND expires_at>?""",
                        (now + 300, handle.account_id, handle.tenant_id, handle.lease, now)).rowcount
                    if changed != 1:
                        raise DistributionError("ACCOUNT_LEASE_LOST", "账号租约已失效", 409)
            except Exception:
                lost.set()
                return

    thread = threading.Thread(target=renew, name="delivery-lease", daemon=True)
    thread.start()
    try:
        yield lost
    finally:
        stopped.set()
        thread.join(timeout=12)


def _root(cloud):
    if cloud == "迅雷网盘":
        return ""
    if cloud == "百度网盘":
        return "/"
    if cloud in {"阿里云盘", "移动云盘"}:
        return "root"
    return "0"


def _proved_no_mutation(handle):
    return (handle is not None and getattr(handle.client, "distribution_transfer_trace_version", None) == 1
            and getattr(handle.client, "distribution_mutation_started", None) is False)


def _complete_verified(job_id, token, path, checker, clock):
    with read_connection(path) as conn:
        row = conn.execute("SELECT remote_result FROM transfer_jobs WHERE id=?", (job_id,)).fetchone()
        result = json.loads(row["remote_result"])
    try:
        with private_cloud_operation():
            health = checker(result["share_link"])
    except Exception:
        health = None
    state = health.get("state") if isinstance(health, dict) else None
    count = health.get("file_count") if isinstance(health, dict) else None
    if state == "ok" and (count is None or type(count) is int and count > 0):
        jobs.complete_job(job_id, token, path, now=int(clock()))
    else:
        jobs.defer_share_verification(job_id, token, path,
                                      definitive=state in ("bad", "locked") or count == 0, now=int(clock()))


def run_one(path=None, *, clock=time.time, client_context=None, checker=None):
    """Process at most one persisted job. Tests inject transport, never money."""
    path = path or database_path()
    job = jobs.claim_job(path, now=int(clock()))
    if not job:
        return False
    job_id, token = job["id"], job["lease_token"]
    checker = checker or _check_source
    if job["stage"] == "remote_done":
        _complete_verified(job_id, token, path, checker, clock)
        return True
    if job["cloud_name"] not in approved_transfers():
        jobs.fail_before_remote(job_id, token, path=path, now=int(clock()))
        return True
    handle = None
    try:
        with private_cloud_operation():
            health = checker(job["source_url"])
        if isinstance(health, dict) and (health.get("state") in {"bad", "locked"} or health.get("file_count") == 0):
            jobs.fail_before_remote(job_id, token, source_bad=True, path=path, now=int(clock()))
            return True
        context = client_context or transfer_account_client
        with context(job["owner_tenant_id"], job["account_id"], path=path) as handle:
            if handle.generation != job["credential_generation"]:
                raise DistributionError("RESOURCE_OWNER_CHANGED", "账号已更新", 409)
            with _keepalive(job, handle, path, clock) as lost:
                if getattr(handle.client, "distribution_transfer_trace_version", None) == 1:
                    handle.client.begin_transfer_trace()
                jobs.mark_remote_started(job_id, token, path, now=int(clock()))
                checkpoint_version = getattr(handle.client, "distribution_checkpoint_version", None)
                if checkpoint_version == 2:
                    from src.db import aliyun_transfer_receipts
                    checkpoint_context = handle.client._transfer_checkpoints(
                        lambda phase, evidence: aliyun_transfer_receipts.record(job_id, token, phase, evidence,
                            path, now=int(clock()), handle=handle))
                elif checkpoint_version == 1:
                    checkpoint_context = handle.client._transfer_checkpoints(
                        lambda phase, evidence: transfer_checkpoints.record(job_id, token, phase, evidence,
                                                                            path, now=int(clock()), handle=handle))
                else:
                    checkpoint_context = nullcontext()
                file_context = (handle.client._transfer_file_receipts(
                    lambda event, files, **values: transfer_remote_files.record(job_id, token, event, files,
                        **values, path=path, now=int(clock()), handle=handle))
                    if getattr(handle.client, "distribution_file_receipt_version", None) == 1 else nullcontext())
                persisted = []
                def persist_completed(result):
                    if persisted:
                        raise DistributionError("INVALID_REMOTE_RESULT", "一次转存出现多个完成结果", 409)
                    jobs.record_remote_result(job_id, token, {"file_id":str(result[0]),"name":result[1] or job["title"],
                        "share_link":result[2],"credential_generation":handle.generation},path,now=int(clock()),handle=handle)
                    persisted.append(result)
                result_context = (handle.client._transfer_result_receipt(persist_completed)
                    if getattr(handle.client,"distribution_result_receipt_version",None)==1 else nullcontext())
                with checkpoint_context, file_context, result_context, private_cloud_operation():
                    result = handle.client.store(job["source_url"], _root(job["cloud_name"]))
                if persisted:
                    result = persisted[0]
                if lost.is_set():
                    raise DistributionError("JOB_LEASE_LOST", "任务租约已失效", 409)
                if not isinstance(result, (tuple, list)) or len(result) != 3 or not result[0] or not result[2]:
                    # Existing adapters collapse timeout/partial-copy/failure to None.
                    # Never guess that a missing result proves no remote side effect.
                    if _proved_no_mutation(handle):
                        jobs.fail_without_mutation(job_id, token, path, now=int(clock()))
                    else:
                        jobs.mark_uncertain(job_id, token, path, now=int(clock()))
                    return True
                if not persisted:
                    jobs.record_remote_result(job_id, token, {"file_id": str(result[0]), "name": result[1] or job["title"],
                                              "share_link": result[2], "credential_generation": handle.generation}, path,
                                              now=int(clock()), handle=handle)
    except Exception as exc:
        # Neither exception strings nor provider responses are logged: they may
        # contain refresh tokens, cookies and extraction codes.
        with read_connection(path) as conn:
            current = conn.execute("SELECT status,stage,lease_token FROM transfer_jobs WHERE id=?", (job_id,)).fetchone()
        if not current or current["lease_token"] != token or current["status"] not in {"running", "remote_done"}:
            return True
        if current["stage"] == "prepared":
            if isinstance(exc, DistributionError) and exc.code == "ACCOUNT_BUSY":
                jobs.defer_before_remote(job_id, token, path, now=int(clock()))
            else:
                jobs.fail_before_remote(job_id, token, path=path, now=int(clock()))
            return True
        if current["stage"] == "remote_started":
            if _proved_no_mutation(handle):
                jobs.fail_without_mutation(job_id, token, path, now=int(clock()))
            else:
                jobs.mark_uncertain(job_id, token, path, now=int(clock()))
            return True
        # A session-close error must not discard already persisted remote proof.
    _complete_verified(job_id, token, path, checker, clock)
    return True
