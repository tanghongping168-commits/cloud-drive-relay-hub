"""Independent, revocable agent sessions; never issue administrator tokens.

Authorization ordering adapted from ReadyKit's workspace decorator (MIT).
"""
import hashlib
import hmac
import re
import secrets
import time
from functools import wraps

from flask import current_app, g, request
from werkzeug.security import check_password_hash, generate_password_hash

from src.db.distribution import DistributionError, read_connection, transaction
from src.services.password_work_service import password_work
from src.services.tenant_service import LOGIN_RE

# Precomputed non-account hash: keep login's KDF cost without running it on import.
_DUMMY_HASH = (
    "scrypt:32768:8:1$pkAjvrwxEPtLlWqG$"
    "12d3962e03499364bbb2d36c67f1a67d238367ca999be4b565b5b88979d2730b"
    "008ec6073c1b274be539096ca8384b9691187818765d63df9a4f3acfad3225f8"
)
_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")


def digest_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def csrf_token(token, secret):
    return hmac.new(secret.encode(), ("agent-csrf:" + token).encode(), hashlib.sha256).hexdigest()


def login_agent(login, password, path=None, now=None):
    if (not isinstance(login, str) or not 3 <= len(login) <= 64
            or not LOGIN_RE.fullmatch(login.lower()) or not isinstance(password, str) or len(password) > 128):
        raise DistributionError("AUTH_FAILED", "用户名或密码错误", 401)
    try:
        password.encode("utf-8")
    except UnicodeError as exc:
        raise DistributionError("AUTH_FAILED", "用户名或密码错误", 401) from exc
    with read_connection(path) as conn:
        user = conn.execute("SELECT * FROM agent_users WHERE login_name=?", (login.lower(),)).fetchone()
    with password_work():
        matched = check_password_hash(user["password_hash"] if user else _DUMMY_HASH, password)
    if not user or not matched or user["status"] != "active":
        raise DistributionError("AUTH_FAILED", "用户名或密码错误", 401)
    now = int(time.time() if now is None else now)
    raw = secrets.token_urlsafe(32)
    with transaction(path) as conn:
        # Re-read inside the write transaction: revocation can race password work.
        live = conn.execute("SELECT status,auth_version FROM agent_users WHERE id=?", (user["id"],)).fetchone()
        if not live or live["status"] != "active" or live["auth_version"] != user["auth_version"]:
            raise DistributionError("AUTH_FAILED", "登录状态已变更，请重试", 401)
        conn.execute("DELETE FROM agent_sessions WHERE expires_at<=?", (now,))
        conn.execute("""DELETE FROM agent_sessions WHERE user_id=? AND token_hash NOT IN
            (SELECT token_hash FROM agent_sessions WHERE user_id=? ORDER BY created_at DESC,token_hash LIMIT 4)""", (user["id"], user["id"]))
        conn.execute("INSERT INTO agent_sessions VALUES(?,?,?,?,?)", (digest_token(raw), user["id"], user["auth_version"], now + 86400, now))
    return raw


def authenticate_agent(raw, path=None, now=None):
    if not isinstance(raw, str) or not _TOKEN_RE.fullmatch(raw):
        raise DistributionError("AUTH_REQUIRED", "请先登录代理后台", 401)
    now = int(time.time() if now is None else now)
    with read_connection(path) as conn:
        row = conn.execute("""SELECT u.id,u.tenant_id,u.login_name,t.status AS tenant_status
            FROM agent_sessions s JOIN agent_users u ON u.id=s.user_id JOIN tenants t ON t.id=u.tenant_id
            WHERE s.token_hash=? AND s.expires_at>? AND s.auth_version=u.auth_version AND u.status='active'""",
                           (digest_token(raw), now)).fetchone()
    if not row:
        raise DistributionError("AUTH_REQUIRED", "登录已失效，请重新登录", 401)
    return dict(row)


def logout_agent(raw, path=None):
    if isinstance(raw, str) and _TOKEN_RE.fullmatch(raw):
        with transaction(path) as conn:
            conn.execute("DELETE FROM agent_sessions WHERE token_hash=?", (digest_token(raw),))


def _password_user(user_id, old_password, path):
    if not isinstance(old_password, str) or len(old_password) > 128:
        raise DistributionError("AUTH_FAILED", "原密码错误", 401)
    try:
        old_password.encode("utf-8")
    except UnicodeError as exc:
        raise DistributionError("AUTH_FAILED", "原密码错误", 401) from exc
    with read_connection(path) as conn:
        user = conn.execute("SELECT * FROM agent_users WHERE id=? AND status='active'", (user_id,)).fetchone()
    if not user:
        raise DistributionError("AUTH_FAILED", "原密码错误", 401)
    with password_work():
        if not check_password_hash(user["password_hash"], old_password):
            raise DistributionError("AUTH_FAILED", "原密码错误", 401)
    return user


def _write_password(conn, user, new_hash):
    user_id = user["id"]
    updated = conn.execute("UPDATE agent_users SET password_hash=?,auth_version=? WHERE id=? AND auth_version=? AND status='active'",
                           (new_hash, secrets.token_hex(16), user_id, user["auth_version"]))
    if updated.rowcount != 1:
        raise DistributionError("AUTH_REQUIRED", "账号状态已变更，请重新登录", 401)
    conn.execute("DELETE FROM agent_sessions WHERE user_id=?", (user_id,))
    conn.execute("DELETE FROM agent_password_recovery WHERE user_id=?", (user_id,))


def change_password(user_id, old_password, new_password, path=None):
    from src.services.tenant_service import validate_password
    validate_password(new_password)
    user = _password_user(user_id, old_password, path)
    with password_work():
        new_hash = generate_password_hash(new_password)
    with transaction(path) as conn:
        _write_password(conn, user, new_hash)
        conn.execute("INSERT INTO distribution_audit(actor,tenant_id,action,target) VALUES(?,?,'password.changed',?)", (user_id, user["tenant_id"], user_id))


def issue_recovery_code(user_id, password, path=None):
    user = _password_user(user_id, password, path)
    code = secrets.token_urlsafe(32)
    with transaction(path) as conn:
        if not conn.execute("SELECT 1 FROM agent_users WHERE id=? AND status='active' AND auth_version=?",
                            (user_id, user["auth_version"])).fetchone():
            raise DistributionError("AUTH_REQUIRED", "账号状态已变更，请重新登录", 401)
        conn.execute("""INSERT INTO agent_password_recovery(user_id,token_hash) VALUES(?,?)
            ON CONFLICT(user_id) DO UPDATE SET token_hash=excluded.token_hash""", (user_id, digest_token(code)))
        conn.execute("""INSERT INTO distribution_audit(actor,tenant_id,action,target)
            VALUES(?,?,'password.recovery_code_issued',?)""", (user_id, user["tenant_id"], user_id))
    return code


def recover_password(login, code, new_password, path=None):
    from src.services.tenant_service import validate_password
    validate_password(new_password)
    invalid = DistributionError("AUTH_FAILED", "用户名或恢复码无效", 401)
    if (not isinstance(login, str) or not 3 <= len(login) <= 64 or not LOGIN_RE.fullmatch(login.lower())
            or not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", code)):
        raise invalid
    hashed = digest_token(code)
    with read_connection(path) as conn:
        user = conn.execute("""SELECT u.id,u.tenant_id,u.auth_version FROM agent_password_recovery r
            JOIN agent_users u ON u.id=r.user_id WHERE r.token_hash=? AND u.login_name=? AND u.status='active'""",
                            (hashed, login.lower())).fetchone()
    if not user:
        raise invalid
    with password_work():
        new_hash = generate_password_hash(new_password)
    with transaction(path) as conn:
        if not conn.execute("SELECT 1 FROM agent_password_recovery WHERE user_id=? AND token_hash=?",
                            (user["id"], hashed)).fetchone():
            raise invalid
        _write_password(conn, user, new_hash)
        conn.execute("""INSERT INTO distribution_audit(actor,tenant_id,action,target)
            VALUES(?,?,'password.recovered',?)""", (user["id"], user["tenant_id"], user["id"]))


def agent_required(function):
    @wraps(function)
    def authorized(*args, **kwargs):
        token = request.cookies.get(current_app.config["DISTRIBUTION_COOKIE_NAME"])
        identity = authenticate_agent(token)
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            supplied = request.headers.get("X-Agent-CSRF", "")
            expected = csrf_token(token, current_app.config["DISTRIBUTION_SECRET"])
            if not supplied.isascii() or len(supplied) != 64 or not hmac.compare_digest(supplied, expected):
                raise DistributionError("CSRF_FAILED", "请求验证失败，请刷新页面", 403)
        g.agent_identity = identity
        return function(*args, **kwargs)
    return authorized
