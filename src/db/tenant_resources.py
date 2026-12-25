"""Scoped owned-share registry. Caller controls the transaction and billing."""
import hashlib
from functools import wraps
import secrets
import time

from src.db.distribution import DistributionError
from src.utils.netdisk_utils import share_request_key
from src.services.share_source_service import validated_share_url
from src.utils.remote_file_refs import valid_result_reference


def source_digest(source_url):
    if not isinstance(source_url, str) or not 1 <= len(source_url) <= 4096:
        raise DistributionError("INVALID_ARGUMENT", "来源链接无效")
    try:
        return hashlib.sha256(share_request_key(source_url).encode("utf-8")).hexdigest()
    except UnicodeError as exc:
        raise DistributionError("INVALID_ARGUMENT", "来源链接编码无效") from exc


def _transaction(conn):
    if not conn.in_transaction:
        raise RuntimeError("Owned resource operations require a caller-owned transaction")


def atomic_registry(function):
    @wraps(function)
    def execute(conn, *args, **kwargs):
        _transaction(conn)
        name = "resource_" + secrets.token_hex(8)
        conn.execute("SAVEPOINT " + name)
        try:
            result = function(conn, *args, **kwargs)
            conn.execute("RELEASE " + name)
            return result
        except BaseException:
            conn.execute("ROLLBACK TO " + name)
            conn.execute("RELEASE " + name)
            raise
    return execute


def _account(conn, tenant_id, account_id, generation, cloud_name):
    if (not isinstance(tenant_id, str) or type(account_id) is not int or not 1 <= account_id <= 2**63 - 1
            or type(generation) is not int or not 1 <= generation <= 2**63 - 1):
        raise DistributionError("INVALID_ARGUMENT", "账号归属参数无效")
    row = conn.execute("""SELECT a.* FROM cloud_accounts a JOIN tenants t ON t.id=a.tenant_id
        WHERE a.tenant_id=? AND a.id=? AND a.cloud_name=? AND a.credential_generation=?
        AND a.is_active=1 AND a.is_valid=1 AND t.status='active'""", (tenant_id, account_id, cloud_name, generation)).fetchone()
    if not row:
        raise DistributionError("RESOURCE_OWNER_CHANGED", "账号归属或凭证状态已变化", 409)
    return row


def cached_resource(conn, tenant_id, source_url, cloud_name, *, now=None, health_ttl=300):
    """No implicit MAIN fallback. Current owner/account/generation must all match."""
    now = int(time.time() if now is None else now)
    return conn.execute("""SELECT r.*,s.id AS temp_share_id FROM resources r
        JOIN cloud_accounts a ON a.id=r.account_id AND a.tenant_id=r.tenant_id
        JOIN tenants t ON t.id=r.tenant_id
        JOIN temp_share s ON s.tenant_id=r.tenant_id AND s.account_id=r.account_id
          AND s.credential_generation=r.credential_generation AND s.file_id=r.file_id
          AND s.temp_share_url=r.share_link AND s.original_key=r.source_key
        WHERE r.tenant_id=? AND r.source_key=? AND r.cloud_name=?
          AND a.cloud_name=r.cloud_name AND a.credential_generation=r.credential_generation
          AND a.is_active=1 AND a.is_valid=1 AND t.status='active'
          AND r.health_status='ok' AND r.is_replaced=1 AND r.file_id IS NOT NULL AND r.file_id!=''
          AND s.status='active' AND s.expires_at>datetime(?,'unixepoch')
          AND r.checked_at>=datetime(?,'unixepoch') AND r.checked_at<=datetime(?,'unixepoch')
          AND NOT EXISTS(SELECT 1 FROM resource_cleanup_jobs c WHERE c.resource_id=r.id)
        ORDER BY r.checked_at DESC,r.id DESC LIMIT 1""",
                        (tenant_id, source_digest(source_url), cloud_name, now, now - health_ttl, now)).fetchone()


@atomic_registry
def register_resource(conn, tenant_id, account_id, generation, source_url, cloud_name,
                      file_id, share_link, name, *, now=None, ttl_seconds=21600, creation_job_id=None):
    _transaction(conn)
    now = int(time.time() if now is None else now)
    if type(ttl_seconds) is not int or not 300 <= ttl_seconds <= 604800:
        raise DistributionError("INVALID_ARGUMENT", "分享有效期无效")
    if (not valid_result_reference(file_id, cloud_name)
            or not isinstance(share_link, str) or not share_link or len(share_link) > 4096
            or not isinstance(name, str) or len(name) > 1024):
        raise DistributionError("INVALID_ARGUMENT", "转存结果无效")
    _account(conn, tenant_id, account_id, generation, cloud_name)
    source_url, _ = validated_share_url(source_url, cloud_name)
    share_link, _ = validated_share_url(share_link, cloud_name)
    key = source_digest(source_url)
    existing = conn.execute("SELECT id,account_id,file_id FROM resources WHERE tenant_id=? AND share_link=?", (tenant_id, share_link)).fetchone()
    if existing and (existing["account_id"] != account_id or existing["file_id"] != file_id):
        raise DistributionError("RESOURCE_CONFLICT", "分享归属冲突，请稍后重试", 409)
    if not existing:
        existing = conn.execute("SELECT id,account_id,file_id FROM resources WHERE tenant_id=? AND account_id=? AND cloud_name=? AND file_id=?",
                                (tenant_id, account_id, cloud_name, file_id)).fetchone()
    if existing:
        resource_id = existing["id"]
        if conn.execute("SELECT 1 FROM resource_cleanup_jobs WHERE resource_id=?",(resource_id,)).fetchone():
            raise DistributionError("RESOURCE_NOT_READY", "分享正在清理或已回收",409)
        conn.execute("""UPDATE resources SET source_key=?,credential_generation=?,name=?,share_link=?,is_replaced=1,
            origin_type='relay',health_status='ok',health_message=NULL,checked_at=datetime(?,'unixepoch'),
            updated_at=datetime(?,'unixepoch') WHERE tenant_id=? AND id=?""", (key, generation, name, share_link, now, now, tenant_id, resource_id))
    else:
        cursor = conn.execute("""INSERT INTO resources(tenant_id,account_id,credential_generation,source_key,
            file_id,name,share_link,cloud_name,is_replaced,origin_type,health_status,checked_at,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,1,'relay','ok',datetime(?,'unixepoch'),datetime(?,'unixepoch'),datetime(?,'unixepoch'))""",
                              (tenant_id, account_id, generation, key, file_id, name or "未命名资源", share_link, cloud_name, now, now, now))
        resource_id = cursor.lastrowid
        if tenant_id!="MAIN" and creation_job_id is not None:
            from src.services.agent_cleanup_service import record_creation
            record_creation(conn,resource_id,creation_job_id,now)
    previous = conn.execute("""SELECT id FROM temp_share WHERE tenant_id=? AND account_id=? AND credential_generation=?
        AND original_key=? AND temp_share_url=? AND file_id=? AND status='active' ORDER BY id DESC LIMIT 1""",
                            (tenant_id, account_id, generation, key, share_link, file_id)).fetchone()
    if previous:
        conn.execute("UPDATE temp_share SET expires_at=datetime(?,'unixepoch'),last_accessed_at=datetime(?,'unixepoch') WHERE tenant_id=? AND id=?",
                     (now + ttl_seconds, now, tenant_id, previous[0]))
    else:
        conn.execute("""INSERT INTO temp_share(tenant_id,account_id,credential_generation,original_key,original_url,
            title,cloud_name,temp_share_url,file_id,status,expires_at,last_accessed_at,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,'active',datetime(?,'unixepoch'),datetime(?,'unixepoch'),datetime(?,'unixepoch'),datetime(?,'unixepoch'))""",
                     (tenant_id, account_id, generation, key, source_url, name, cloud_name, share_link, file_id, now + ttl_seconds, now, now, now))
    return resource_id


def resource_for_settlement(conn, tenant_id, resource_id, *, now=None):
    _transaction(conn)
    row = conn.execute("SELECT * FROM resources WHERE tenant_id=? AND id=?", (tenant_id, resource_id)).fetchone()
    if not row or row["health_status"] != "ok" or not row["is_replaced"] or not row["file_id"]:
        raise DistributionError("RESOURCE_NOT_READY", "分享暂不可用", 409)
    if conn.execute("SELECT 1 FROM resource_cleanup_jobs WHERE resource_id=?",(resource_id,)).fetchone():
        raise DistributionError("RESOURCE_NOT_READY", "分享正在清理或已回收",409)
    _account(conn, tenant_id, row["account_id"], row["credential_generation"], row["cloud_name"])
    now = int(time.time() if now is None else now)
    live = conn.execute("""SELECT 1 FROM temp_share WHERE tenant_id=? AND account_id=? AND credential_generation=?
        AND file_id=? AND temp_share_url=? AND original_key=? AND status='active' AND expires_at>datetime(?,'unixepoch') LIMIT 1""",
                        (tenant_id, row["account_id"], row["credential_generation"], row["file_id"], row["share_link"], row["source_key"], now)).fetchone()
    if not live:
        raise DistributionError("RESOURCE_NOT_READY", "分享已过期或正在清理", 409)
    return row


@atomic_registry
def mark_resource_bad(conn, tenant_id, resource_id):
    _transaction(conn)
    row = conn.execute("SELECT account_id,file_id,cloud_name,share_link FROM resources WHERE tenant_id=? AND id=?", (tenant_id, resource_id)).fetchone()
    if not row:
        raise DistributionError("NOT_FOUND", "资源不存在", 404)
    conn.execute("UPDATE resources SET health_status='bad',checked_at=CURRENT_TIMESTAMP WHERE tenant_id=? AND id=?", (tenant_id, resource_id))
    conn.execute("UPDATE temp_share SET status='invalid',updated_at=CURRENT_TIMESTAMP WHERE tenant_id=? AND account_id=? AND file_id=? AND cloud_name=? AND temp_share_url=? AND status='active'",
                 (tenant_id, row["account_id"], row["file_id"], row["cloud_name"], row["share_link"]))
