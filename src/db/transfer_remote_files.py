"""Immutable per-attempt owner snapshots and partial-save receipts for all adapters."""
import re

from src.db.distribution import DistributionError, transaction
from src.db import transfer_jobs as jobs


def schema_present(conn):
    expected = {
        "transfer_remote_intents": {"job_id", "owner_tenant_id", "account_id", "credential_generation", "provider_subject", "created_at"},
        "transfer_remote_files": {"id", "job_id", "ref_kind", "file_ref", "provenance", "name", "created_at"},
        "transfer_orphan_reviews": {"file_record_id", "fingerprint", "decision", "resource_id", "actor", "reviewed_at"},
        "transfer_orphan_cleanup": {"file_record_id", "status", "stage", "approval_fingerprint", "lease_token", "lease_until", "error_code", "created_at", "updated_at"},
        "transfer_intent_reviews": {"job_id", "fingerprint", "decision", "actor", "reviewed_at"},
    }
    triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    return all(columns <= {r["name"] for r in conn.execute("PRAGMA table_info("+table+")")} for table, columns in expected.items()) and {
        "transfer_intents_no_update", "transfer_intents_no_delete", "transfer_intents_no_replace",
        "transfer_files_no_update", "transfer_files_no_delete", "transfer_files_no_replace"} <= triggers


def valid_ref(value, kind):
    if not isinstance(value, str) or not value or len(value) > 2048:
        return False
    if kind == "id":
        return re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value) is not None and value.lower() not in {"0", "root"}
    if kind == "path":
        return (value.startswith("/") and value != "/" and not value.endswith("/")
                and all(part not in {"", ".", ".."} for part in value[1:].split("/"))
                and not any(ord(c) < 32 or c == "\\" or 0xD800 <= ord(c) <= 0xDFFF for c in value))
    return False


def record(job_id, lease_token, event, files=None, *, kind="id", provenance="provider_response", name="", path=None, now=None, handle=None):
    if event not in {"intent", "files"} or (event == "intent" and files is not None):
        raise DistributionError("INVALID_REMOTE_RECEIPT", "远端保存留证无效", 409)
    if event == "files" and (not isinstance(files, list) or not 1 <= len(files) <= 1000
            or any(not valid_ref(value, kind) for value in files) or len(set(files)) != len(files)
            or provenance not in {"provider_response", "listing_candidate"} or not isinstance(name, str) or len(name) > 1024):
        raise DistributionError("INVALID_REMOTE_RECEIPT", "远端保存留证无效", 409)
    timestamp = jobs._now(now)
    with transaction(path) as conn:
        job = jobs._leased(conn, job_id, lease_token, timestamp)
        if job["stage"] != "remote_started" or not jobs._owner_current(conn, job):
            raise DistributionError("RESOURCE_OWNER_CHANGED", "保存留证的账号或任务已变化", 409)
        if (handle is None or (handle.tenant_id, handle.account_id, handle.generation) != (
                job["owner_tenant_id"], job["account_id"], job["credential_generation"])
                or not conn.execute("SELECT 1 FROM agent_account_leases WHERE tenant_id=? AND account_id=? AND token=? AND expires_at>?",
                    (handle.tenant_id, handle.account_id, handle.lease, timestamp)).fetchone()):
            raise DistributionError("ACCOUNT_LEASE_LOST", "保存留证的账号操作权已变化", 409)
        account = conn.execute("SELECT provider_subject FROM cloud_accounts WHERE id=?", (job["account_id"],)).fetchone()
        intent = conn.execute("SELECT * FROM transfer_remote_intents WHERE job_id=?", (job_id,)).fetchone()
        if intent:
            if (intent["owner_tenant_id"], intent["account_id"], intent["credential_generation"], intent["provider_subject"]) != (
                    job["owner_tenant_id"], job["account_id"], job["credential_generation"], account[0]):
                raise DistributionError("RESOURCE_OWNER_CHANGED", "保存期间物理账号已变化", 409)
        elif event == "intent":
            conn.execute("INSERT INTO transfer_remote_intents VALUES(?,?,?,?,?,?)", (
                job_id, job["owner_tenant_id"], job["account_id"], job["credential_generation"], account[0], timestamp))
        else:
            raise DistributionError("INVALID_REMOTE_RECEIPT", "缺少远端操作前的留证", 409)
        if event == "files":
            count = conn.execute("SELECT count(*) FROM transfer_remote_files WHERE job_id=?", (job_id,)).fetchone()[0]
            for value in files:
                previous = conn.execute("SELECT provenance,name FROM transfer_remote_files WHERE job_id=? AND ref_kind=? AND file_ref=?",
                                        (job_id, kind, value)).fetchone()
                if previous:
                    if (previous[0], previous[1]) != (provenance, name):
                        raise DistributionError("INVALID_REMOTE_RECEIPT", "保存留证发生冲突", 409)
                    continue
                count += 1
                if count > 1000:
                    raise DistributionError("INVALID_REMOTE_RECEIPT", "保存留证超过单任务上限", 409)
                conn.execute("INSERT INTO transfer_remote_files(job_id,ref_kind,file_ref,provenance,name,created_at) VALUES(?,?,?,?,?,?)",
                             (job_id, kind, value, provenance, name, timestamp))
