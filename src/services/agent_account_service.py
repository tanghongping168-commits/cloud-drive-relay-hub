"""Tenant-scoped cloud account lifecycle, reusing the existing cloud adapters."""
from contextlib import contextmanager
import hashlib
import hmac
import json
import re
import secrets
import time

from src.db.distribution import DistributionError, read_connection, transaction
from src.services.credential_vault import CredentialVault, private_cloud_operation
from src.db.main_credentials import read_main_payload, stored_main_payload

PLATFORMS = ("夸克网盘", "百度网盘", "阿里云盘", "UC网盘", "迅雷网盘", "光鸭云盘", "悟空网盘", "移动云盘")
PUBLIC_FIELDS = ("id", "cloud_name", "account_name", "username", "is_active", "is_valid",
                 "invalid_reason", "total_space_bytes", "used_space_bytes", "left_space_bytes",
                 "credential_generation", "created_at", "updated_at", "last_keepalive_at")
PUBLIC_SELECT = ",".join(PUBLIC_FIELDS)


def _authorize(conn, tenant_id, actor=None):
    if not isinstance(tenant_id, str) or tenant_id == "MAIN":
        raise DistributionError("FORBIDDEN", "仅支持管理自己的代理账号", 403)
    tenant = conn.execute("SELECT status FROM tenants WHERE id=? AND kind='agent'", (tenant_id,)).fetchone()
    if not tenant or tenant[0] != "active":
        raise DistributionError("TENANT_UNAVAILABLE", "店铺暂不可用", 403)
    if actor is not None and not conn.execute(
            "SELECT 1 FROM agent_users WHERE id=? AND tenant_id=? AND status='active'", (actor, tenant_id)).fetchone():
        raise DistributionError("FORBIDDEN", "无权管理此账号", 403)


def _row(conn, tenant_id, account_id):
    if type(account_id) is not int or not 1 <= account_id <= 2**63 - 1:
        raise DistributionError("INVALID_ARGUMENT", "账号编号无效")
    row = conn.execute("SELECT * FROM cloud_accounts WHERE tenant_id=? AND id=?", (tenant_id, account_id)).fetchone()
    if not row:
        raise DistributionError("ACCOUNT_NOT_FOUND", "账号不存在", 404)
    return row


def _audit(conn, actor, tenant_id, action, account_id):
    conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,?,?)",
                 (actor or "system", tenant_id, action, str(account_id)))


def _text(value, maximum, allow_empty=False):
    if not isinstance(value, str):
        raise DistributionError("INVALID_ARGUMENT", "账号字段无效")
    try:
        raw = value.encode("utf-8")
    except UnicodeError as exc:
        raise DistributionError("INVALID_ARGUMENT", "账号字段编码无效") from exc
    if (len(raw) > maximum or (not allow_empty and not value.strip())
            or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise DistributionError("INVALID_ARGUMENT", "账号字段长度或格式无效")
    return value.strip()


def _credential(credential, extra_data):
    if isinstance(credential, str) and credential.lstrip().startswith("{"):
        try:
            parsed = json.loads(credential)
            if not isinstance(parsed, dict):
                raise ValueError()
            credential = json.dumps(parsed, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
        except (ValueError, TypeError, RecursionError) as exc:
            raise DistributionError("INVALID_ARGUMENT", "凭证 JSON 格式无效") from exc
    credential = _text(credential, 16384)
    if extra_data is not None:
        allowed = {"refresh_token", "captcha_sign", "user_id", "client_id", "device_id"}
        if not isinstance(extra_data, dict) or set(extra_data) - allowed:
            raise DistributionError("INVALID_ARGUMENT", "扩展凭证字段无效")
        extra_data = {key: _text(value, 4096, True) for key, value in extra_data.items()}
        if len(json.dumps(extra_data).encode()) > 8192:
            raise DistributionError("INVALID_ARGUMENT", "扩展凭证过长")
    return {"credential": credential, "extra_data": extra_data}


def list_accounts(tenant_id, actor=None, path=None):
    with read_connection(path) as conn:
        _authorize(conn, tenant_id, actor)
        return [dict(row) for row in conn.execute(
            f"SELECT {PUBLIC_SELECT} FROM cloud_accounts WHERE tenant_id=? ORDER BY id", (tenant_id,))]


def create_account(tenant_id, data, actor, path=None, vault=None, *, request_key=None, request_secret=None, conn=None):
    if not isinstance(data, dict) or set(data) != {"cloud_name", "account_name", "credential", "extra_data"}:
        raise DistributionError("INVALID_ARGUMENT", "账号字段不正确")
    if data["cloud_name"] not in PLATFORMS:
        raise DistributionError("INVALID_ARGUMENT", "不支持的网盘平台")
    name = _text(data["account_name"], 160)
    payload = _credential(data["credential"], data["extra_data"])
    if not isinstance(request_key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{16,128}", request_key):
        raise DistributionError("INVALID_ARGUMENT", "请提供有效的幂等键")
    if not isinstance(request_secret, str) or len(request_secret) < 32:
        raise DistributionError("INSECURE_CONFIGURATION", "代理系统安全配置未完成", 503)
    digest = hmac.new(request_secret.encode(), json.dumps([tenant_id, data["cloud_name"], name, payload],
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(), hashlib.sha256).hexdigest()
    vault = vault or CredentialVault.configured()
    def work(conn):
        _authorize(conn, tenant_id, actor)
        replay = conn.execute("SELECT request_digest,account_id FROM agent_account_requests WHERE tenant_id=? AND idempotency_key=?",
                              (tenant_id, request_key)).fetchone()
        if replay:
            if not hmac.compare_digest(replay[0], digest):
                raise DistributionError("IDEMPOTENCY_CONFLICT", "请求内容已变化，请重新提交", 409)
            return {key: _row(conn, tenant_id, replay[1])[key] for key in PUBLIC_FIELDS}
        if conn.execute("SELECT count(*) FROM cloud_accounts WHERE tenant_id=?", (tenant_id,)).fetchone()[0] >= 16:
            raise DistributionError("ACCOUNT_LIMIT", "每个店铺最多配置 16 个网盘账号", 409)
        cursor = conn.execute("INSERT INTO cloud_accounts(tenant_id,cloud_name,account_name,credential,is_valid,invalid_reason) VALUES(?,?,?,'',0,?)",
                              (tenant_id, data["cloud_name"], name, "待检测"))
        account_id = cursor.lastrowid
        encrypted, version = vault.encrypt(tenant_id, account_id, 1, payload)
        conn.execute("UPDATE cloud_accounts SET credential=?,credential_key_version=? WHERE tenant_id=? AND id=?",
                     (encrypted, version, tenant_id, account_id))
        _audit(conn, actor, tenant_id, "account.create", account_id)
        conn.execute("INSERT INTO agent_account_requests VALUES(?,?,?,?)", (tenant_id, request_key, digest, account_id))
        return {key: _row(conn, tenant_id, account_id)[key] for key in PUBLIC_FIELDS}
    if conn is not None:
        if not conn.in_transaction:
            raise RuntimeError("Account creation requires the caller's transaction")
        return work(conn)
    with transaction(path) as connection:
        return work(connection)


def update_account(tenant_id, account_id, generation, data, actor, path=None, vault=None):
    if type(generation) is not int or generation < 1:
        raise DistributionError("INVALID_ARGUMENT", "凭证版本无效")
    if (not isinstance(data, dict) or not data or set(data) - {"account_name", "credential", "extra_data", "is_active"}
            or ("extra_data" in data and "credential" not in data)):
        raise DistributionError("INVALID_ARGUMENT", "账号字段不正确")
    values = {}
    if "account_name" in data:
        values["account_name"] = _text(data["account_name"], 160)
    if "is_active" in data:
        if type(data["is_active"]) is not bool:
            raise DistributionError("INVALID_ARGUMENT", "启用状态无效")
        values["is_active"] = int(data["is_active"])
    payload = _credential(data["credential"], data.get("extra_data")) if "credential" in data else None
    with transaction(path) as conn:
        _authorize(conn, tenant_id, actor)
        row = _row(conn, tenant_id, account_id)
        if row["credential_generation"] != generation:
            raise DistributionError("ACCOUNT_CHANGED", "账号已更新，请刷新后重试", 409)
        if payload is not None:
            vault = vault or CredentialVault.configured()
            encrypted, version = vault.encrypt(tenant_id, account_id, generation + 1, payload)
            values.update(credential=encrypted, extra_data=None, credential_generation=generation + 1,
                          credential_key_version=version, is_valid=0, invalid_reason="待检测",
                          username=None, total_space_bytes=0, used_space_bytes=0, left_space_bytes=0)
        assignments = ",".join(key + "=?" for key in values)
        conn.execute(f"UPDATE cloud_accounts SET {assignments},updated_at=CURRENT_TIMESTAMP WHERE tenant_id=? AND id=?",
                     (*values.values(), tenant_id, account_id))
        _audit(conn, actor, tenant_id, "account.update", account_id)
        return {key: _row(conn, tenant_id, account_id)[key] for key in PUBLIC_FIELDS}


def delete_account(tenant_id, account_id, generation, actor, path=None):
    with transaction(path) as conn:
        _authorize(conn, tenant_id, actor)
        row = _row(conn, tenant_id, account_id)
        if type(generation) is not int or row["credential_generation"] != generation:
            raise DistributionError("ACCOUNT_CHANGED", "账号已更新，请刷新后重试", 409)
        now = int(time.time())
        if conn.execute("SELECT 1 FROM agent_account_leases WHERE tenant_id=? AND account_id=? AND expires_at>?",
                        (tenant_id, account_id, now)).fetchone():
            raise DistributionError("ACCOUNT_BUSY", "账号正在使用，请稍后重试", 409)
        if _has_references(conn, account_id):
            raise DistributionError("ACCOUNT_IN_USE", "账号仍有关联分享，请先停用并完成清理", 409)
        conn.execute("DELETE FROM agent_account_leases WHERE tenant_id=? AND account_id=?", (tenant_id, account_id))
        conn.execute("DELETE FROM cloud_accounts WHERE tenant_id=? AND id=?", (tenant_id, account_id))
        _audit(conn, actor, tenant_id, "account.delete", account_id)


def _has_references(conn, account_id):
    for table in ("resources", "temp_share", "transfer_jobs"):
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            if conn.execute(f"SELECT 1 FROM {table} WHERE account_id=? LIMIT 1", (account_id,)).fetchone():
                return True
    return False


def _rotate_token(handle, new_token, old_token):
    new_token = _text(new_token, 16384)
    with transaction(handle.path) as conn:
        if handle.tenant_id != "MAIN":
            _authorize(conn, handle.tenant_id, handle.actor)
        elif not conn.execute("SELECT 1 FROM tenants WHERE id='MAIN' AND status='active'").fetchone():
            return False
        row = _row(conn, handle.tenant_id, handle.account_id)
        if (row["cloud_name"] not in {"迅雷网盘", "阿里云盘"} or row["cloud_name"] != handle.row["cloud_name"] or row["credential_generation"] != handle.generation
                or not row["is_active"] or row["provider_subject"] != handle.row["provider_subject"]):
            return False
        if row["provider_subject"] and getattr(handle.client, "authenticated_user_id", None) != row["provider_subject"]:
            # Inspection may rebind an unused account. Recheck references in
            # this transaction; a transfer handle never has this authority.
            if not handle.allow_subject_rebinding or _has_references(conn, handle.account_id):
                return False
        if not _has_lease(conn, handle):
            return False
        payload = read_main_payload(row) if handle.tenant_id == "MAIN" else handle.vault.decrypt(row)
        extra = None
        if row["cloud_name"] == "迅雷网盘":
            from src.services.account_pool_manager import _parse_xunlei_credential_dict
            current = _parse_xunlei_credential_dict(payload["credential"], payload["extra_data"])
            if current["refresh_token"] != old_token:
                return False
            current["refresh_token"] = new_token
            credential = json.dumps(current)
        else:
            from src.services.account_pool_manager import _aliyun_rotated_fields
            try:
                credential, extra = _aliyun_rotated_fields(payload["credential"], payload["extra_data"], old_token, new_token)
            except (ValueError, TypeError, RecursionError):
                return False
        if handle.tenant_id == "MAIN":
            encrypted, stored_extra, version = stored_main_payload(
                handle.account_id, handle.generation, credential, extra, existing_version=row["credential_key_version"])
        else:
            encrypted, version = handle.vault.encrypt(handle.tenant_id, handle.account_id, handle.generation,
                                                      {"credential": credential, "extra_data": extra})
            stored_extra = None
        # A lease-bound refresh of this authenticated principal changes token
        # material, not the identity fenced by jobs/resources/immutable receipts.
        # Manual replacement still increments generation in update_account.
        conn.execute("UPDATE cloud_accounts SET credential=?,extra_data=?,credential_key_version=?,updated_at=CURRENT_TIMESTAMP WHERE tenant_id=? AND id=?",
                     (encrypted, stored_extra, version, handle.tenant_id, handle.account_id))
        _audit(conn, handle.actor, handle.tenant_id, "account.token_rotated", handle.account_id)
    return True


def _has_lease(conn, handle):
    return conn.execute("SELECT 1 FROM agent_account_leases WHERE account_id=? AND tenant_id=? AND token=? AND expires_at>?",
                        (handle.account_id, handle.tenant_id, handle.lease, int(time.time()))).fetchone() is not None


class AccountHandle:
    def __init__(self, tenant_id, account_id, row, actor, path, vault, lease):
        self.tenant_id, self.account_id, self.row = tenant_id, account_id, dict(row)
        self.actor, self.path, self.vault = actor, path, vault
        self.generation = row["credential_generation"]
        self.lease = lease
        self.client = None
        self.allow_subject_rebinding = False


@contextmanager
def account_client(tenant_id, account_id, actor=None, path=None, vault=None, require_valid=True):
    with _account_client(tenant_id, account_id, actor, path, vault, require_valid) as handle:
        yield handle


@contextmanager
def transfer_account_client(tenant_id, account_id, path=None, vault=None):
    """Internal worker entry; MAIN selection must already be explicit in the job."""
    with _account_client(tenant_id, account_id, None, path, vault, True, main=tenant_id == "MAIN") as handle:
        yield handle


@contextmanager
def _account_client(tenant_id, account_id, actor=None, path=None, vault=None, require_valid=True, *, main=False):
    """Exclusive bounded lease. No database write lock is held over provider I/O."""
    vault = (vault or CredentialVault.configured()) if not main else None
    lease = secrets.token_hex(24)
    now = int(time.time())
    with transaction(path) as conn:
        if main:
            if tenant_id != "MAIN" or not conn.execute("SELECT 1 FROM tenants WHERE id='MAIN' AND status='active'").fetchone():
                raise DistributionError("ACCOUNT_UNAVAILABLE", "总站账号不可用", 409)
        else:
            _authorize(conn, tenant_id, actor)
        row = _row(conn, tenant_id, account_id)
        if not row["is_active"] or (require_valid and not row["is_valid"]):
            raise DistributionError("ACCOUNT_UNAVAILABLE", "账号未启用或尚未通过检测", 409)
        conn.execute("DELETE FROM agent_account_leases WHERE account_id=? AND expires_at<=?", (account_id, now))
        if conn.execute("SELECT 1 FROM agent_account_leases WHERE account_id=?", (account_id,)).fetchone():
            raise DistributionError("ACCOUNT_BUSY", "账号正在使用，请稍后重试", 409)
        conn.execute("INSERT INTO agent_account_leases VALUES(?,?,?,?)", (account_id, tenant_id, lease, now + 300))
        allow_subject_rebinding = not main and not require_valid and not _has_references(conn, account_id)
    handle = AccountHandle(tenant_id, account_id, row, actor, path, vault, lease)
    handle.allow_subject_rebinding = allow_subject_rebinding
    try:
        payload = read_main_payload(row) if main else vault.decrypt(row)
        from src.services.account_pool_manager import AccountPoolManager
        plain = dict(row)
        plain.update(credential=payload["credential"], extra_data=payload["extra_data"])
        if isinstance(plain["extra_data"], dict):
            plain["extra_data"] = json.dumps(plain["extra_data"])
        with private_cloud_operation():
            handle.client = AccountPoolManager.get_instance().create_client_for_account(plain)
            if handle.client is None:
                raise DistributionError("ACCOUNT_INITIALIZATION_FAILED", "账号初始化失败，请检查凭证或稍后重试", 409)
            handle.client.account_id = account_id
            handle.client.tenant_id = tenant_id
            if row["cloud_name"] in {"迅雷网盘", "阿里云盘"}:
                handle.client.expected_provider_subject = None if allow_subject_rebinding else row["provider_subject"]
            handle.client.credential_update_handler = lambda new, old: _rotate_token(handle, new, old)
            yield handle
    finally:
        try:
            if handle.client is not None:
                session = getattr(handle.client, "session", None)
                if session is not None and hasattr(session, "close"):
                    session.close()
        finally:
            with transaction(path) as conn:
                conn.execute("DELETE FROM agent_account_leases WHERE account_id=? AND tenant_id=? AND token=?",
                             (account_id, tenant_id, lease))


def inspect_account(tenant_id, account_id, actor, path=None, vault=None, *, main=False):
    handle = None
    success = False
    error = "检测未通过，请检查凭证或网络后重试"
    info = {}
    subject = None
    try:
        manager = (_account_client(tenant_id, account_id, actor, path, vault, require_valid=False, main=True)
                   if main else account_client(tenant_id, account_id, actor, path, vault, require_valid=False))
        with manager as handle:
            client = handle.client
            cloud = handle.row["cloud_name"]
            # Local JWT subjects or account names are not authentication evidence.
            try:
                token_verified = cloud == "迅雷网盘" and bool(client._get_access_token())
                if main and cloud == "阿里云盘":
                    client._refresh_access_token(force=True)
                live = client.get_user_and_space_info()
                if not isinstance(live, dict):
                    raise ValueError("Invalid provider response")
                success = live.get("authenticated") is True or token_verified
                if cloud not in {"光鸭云盘", "移动云盘", "迅雷网盘"}:
                    success = success or bool(live.get("username") or live.get("total_space_bytes", 0))
                if not success:
                    raise ValueError("Authentication not verified")
                total, used = live.get("total_space_bytes", 0), live.get("used_space_bytes", 0)
                vip = live.get("vip_status", 0)
                if any(type(v) is not int or not 0 <= v <= 2**63 - 1 for v in (total, used, vip)):
                    raise ValueError("Invalid provider quota")
                info = {"username": _text(live.get("username", ""), 320, True),
                        "total_space_bytes": total, "used_space_bytes": used,
                        "left_space_bytes": max(0, total - used), "vip_status": vip}
                if live.get("provider_subject"):
                    subject = _text(live["provider_subject"], 320)
            except Exception:
                success = False
            # Persist before releasing the account lease; recheck owner/version/status.
            with transaction(path) as conn:
                if main:
                    if not conn.execute("SELECT 1 FROM tenants WHERE id='MAIN' AND status='active'").fetchone():
                        raise DistributionError("ACCOUNT_UNAVAILABLE", "总站账号不可用", 409)
                else:
                    _authorize(conn, tenant_id, actor)
                current = _row(conn, tenant_id, account_id)
                if current["credential_generation"] != handle.generation or not current["is_active"] or not _has_lease(conn, handle):
                    raise DistributionError("ACCOUNT_CHANGED", "账号检测期间已更新，请重新检测", 409)
                if success and subject:
                    duplicate = conn.execute("SELECT 1 FROM cloud_accounts WHERE cloud_name=? AND provider_subject=? AND id<>?",
                                             (cloud, subject, account_id)).fetchone()
                    if duplicate:
                        success = False
                        error = "该网盘账号已绑定，不能重复使用"
                    elif current["provider_subject"] and subject != current["provider_subject"] and _has_references(conn, account_id):
                        success = False
                        error = "原账号仍有关联分享，不能换绑其他网盘账号"
                if success:
                    conn.execute("UPDATE cloud_accounts SET username=?,total_space_bytes=?,used_space_bytes=?,left_space_bytes=?,vip_status=?,is_valid=1,invalid_reason='',last_keepalive_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE tenant_id=? AND id=?",
                                 (*info.values(), tenant_id, account_id))
                    if subject:
                        conn.execute("UPDATE cloud_accounts SET provider_subject=? WHERE tenant_id=? AND id=?", (subject, tenant_id, account_id))
                else:
                    conn.execute("UPDATE cloud_accounts SET is_valid=0,invalid_reason=?,updated_at=CURRENT_TIMESTAMP WHERE tenant_id=? AND id=?",
                                 (error, tenant_id, account_id))
                _audit(conn, actor, tenant_id, "account.inspect_passed" if success else "account.inspect_failed", account_id)
    except DistributionError:
        raise
    except Exception as exc:
        # Provider exceptions can contain credentials; never reflect or log them.
        raise DistributionError("ACCOUNT_INSPECTION_FAILED", error, 503) from exc
    result = {"verified": success, "message": "账号检测通过" if success else error}
    if main:
        result["info"] = info if success else {}
    return result
