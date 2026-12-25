"""ReadyKit-derived workspace creation, adapted to caller-owned sqlite3.

Upstream: level09/readykit, 5e52dbcbb51aedff3bfaf2e04131d86168a873ad,
enferno/services/workspace.py (MIT). See THIRD-PARTY-NOTICES.md.
"""
import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time

from werkzeug.security import generate_password_hash

from src.db.distribution import DistributionError, read_connection, transaction
from src.services.domain_service import normalize_hostname
from src.services.password_work_service import password_work

KEY_RE = re.compile(r"[A-Za-z0-9_-]{16,128}\Z")
LOGIN_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{2,63}\Z")


def validate_key(key):
    if not isinstance(key, str) or not KEY_RE.fullmatch(key):
        raise DistributionError("INVALID_ARGUMENT", "请求标识无效，请重试")
    return key


def registration_digest(login, password, secret):
    return hmac.new(secret.encode(), json.dumps([login, password], ensure_ascii=True).encode(), hashlib.sha256).hexdigest()


def validate_password(password):
    if not isinstance(password, str) or not 12 <= len(password) <= 128:
        raise DistributionError("INVALID_ARGUMENT", "密码长度需为 12-128 位")
    try:
        password.encode("utf-8")
    except UnicodeError as exc:
        raise DistributionError("INVALID_ARGUMENT", "密码包含无效字符") from exc


def register_agent(login, password, key, domain_root, secret, domains_ready=False, path=None, *, now=None):
    validate_key(key)
    if not isinstance(login, str) or not LOGIN_RE.fullmatch(login.lower()):
        raise DistributionError("INVALID_ARGUMENT", "用户名需为 3-64 位字母、数字、点、横线或下划线")
    login = login.lower()
    validate_password(password)
    if not isinstance(secret, str) or len(secret) < 32:
        raise DistributionError("INSECURE_CONFIGURATION", "代理系统需要独立的强密钥", 503)
    domain_root = normalize_hostname(domain_root)
    if len(domain_root) > 230:
        raise DistributionError("INVALID_DOMAIN", "平台域名过长")
    digest = registration_digest(login, password, secret)
    timestamp = int(time.time()) if now is None else int(now)
    from src.services.public_access_service import admit_registration
    # Reject exhausted budgets and replay committed requests before expensive
    # password hashing. Recheck under the writer lock before creating the shop.
    with read_connection(path) as conn:
        conn.execute("BEGIN")
        previous = conn.execute("SELECT * FROM agent_registrations WHERE idempotency_key=?", (key,)).fetchone()
        if previous:
            if not hmac.compare_digest(digest, previous["request_digest"]):
                raise DistributionError("IDEMPOTENCY_CONFLICT", "相同请求标识不能用于其他注册信息", 409)
            return _user_shop(conn, previous["user_id"])
        admit_registration(conn, timestamp)
    with password_work():
        password_hash = generate_password_hash(password)
    try:
        with transaction(path) as conn:
            previous = conn.execute("SELECT * FROM agent_registrations WHERE idempotency_key=?", (key,)).fetchone()
            if previous:
                if not hmac.compare_digest(digest, previous["request_digest"]):
                    raise DistributionError("IDEMPOTENCY_CONFLICT", "相同请求标识不能用于其他注册信息", 409)
                return _user_shop(conn, previous["user_id"])
            admit_registration(conn, timestamp)
            tenant_id, user_id = secrets.token_hex(16), secrets.token_hex(16)
            # Only retry the slug constraint, not arbitrary integrity errors.
            for _ in range(5):
                slug = "s" + secrets.token_hex(6)
                try:
                    conn.execute("INSERT INTO tenants(id,slug,kind,status,depleted_since,created_at) VALUES(?,?,'agent','active',?,datetime(?,'unixepoch'))", (tenant_id, slug, timestamp, timestamp))
                    break
                except sqlite3.IntegrityError as exc:
                    if (getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_CONSTRAINT_UNIQUE
                            or str(exc) != "UNIQUE constraint failed: tenants.slug"):
                        raise
            else:
                raise DistributionError("SLUG_EXHAUSTED", "暂时无法分配域名，请稍后重试", 503)
            conn.execute("INSERT INTO agent_users(id,tenant_id,login_name,password_hash,auth_version) VALUES(?,?,?,?,?)",
                         (user_id, tenant_id, login, password_hash, secrets.token_hex(16)))
            available, reserved = tenant_id + ":available", tenant_id + ":reserved"
            conn.executemany("INSERT INTO point_accounts(id,tenant_id,kind) VALUES(?,?,?)",
                             [(available, tenant_id, "available"), (reserved, tenant_id, "reserved")])
            conn.execute("INSERT INTO wallets(tenant_id,available_account_id,reserved_account_id) VALUES(?,?,?)", (tenant_id, available, reserved))
            domain_id = conn.execute("INSERT INTO tenant_domains(tenant_id,hostname,kind,status) VALUES(?,?,'managed',?)",
                         (tenant_id, slug + "." + domain_root, "active" if domains_ready else "provisioning")).lastrowid
            if not domains_ready:
                conn.execute("INSERT INTO domain_checks(domain_id,generation,updated_at) VALUES(?,?,?)",
                             (domain_id, secrets.token_hex(16), int(time.time())))
            conn.execute("INSERT INTO agent_registrations VALUES(?,?,?)", (key, digest, user_id))
            conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'shop.created',?)", (user_id, tenant_id, tenant_id))
            return _user_shop(conn, user_id)
    except sqlite3.IntegrityError as exc:
        if (getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_CONSTRAINT_UNIQUE
                and str(exc) == "UNIQUE constraint failed: agent_users.login_name"):
            raise DistributionError("USERNAME_IN_USE", "用户名已被使用", 409) from exc
        raise


def _user_shop(conn, user_id):
    row = conn.execute("""SELECT u.id,u.login_name,u.tenant_id,t.slug,t.status,t.contact,d.hostname,d.status AS domain_status
        FROM agent_users u JOIN tenants t ON t.id=u.tenant_id
        JOIN tenant_domains d ON d.tenant_id=t.id AND d.kind='managed' WHERE u.id=?""", (user_id,)).fetchone()
    if not row:
        raise DistributionError("NOT_FOUND", "代理不存在", 404)
    return dict(row)


def get_agent(user_id, path=None):
    with read_connection(path) as conn:
        return _user_shop(conn, user_id)


def update_contact(tenant_id, data, actor, path=None):
    if not isinstance(data, dict) or set(data) != {"contact"}:
        raise DistributionError("INVALID_ARGUMENT", "仅允许修改联系方式")
    contact = data["contact"]
    if not isinstance(contact, str) or len(contact) > 200 or any(ord(c) < 32 for c in contact) or any(c in contact for c in "<>"):
        raise DistributionError("INVALID_ARGUMENT", "联系方式格式无效")
    with transaction(path) as conn:
        user = conn.execute("SELECT 1 FROM agent_users WHERE id=? AND tenant_id=? AND status='active'", (actor, tenant_id)).fetchone()
        if not user:
            raise DistributionError("FORBIDDEN", "没有修改权限", 403)
        conn.execute("UPDATE tenants SET contact=? WHERE id=? AND kind='agent'", (contact, tenant_id))
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'contact.updated',?)", (actor, tenant_id, tenant_id))
