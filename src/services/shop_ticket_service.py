"""Server-side discovery references. Public tokens never contain source URLs."""
import hashlib
import re
import secrets
import time

from src.db.distribution import DistributionError, transaction
from src.db.tenant_resources import source_digest
from src.services.share_source_service import validated_source_url


def token_hash(token):
    if not isinstance(token, str) or not re.fullmatch(r"[a-f0-9]{64}", token):
        raise DistributionError("INVALID_TOKEN", "访问凭证无效", 403)
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def active_shop(conn, tenant_id):
    row = conn.execute("SELECT id FROM tenants WHERE id=? AND kind='agent' AND status='active'", (tenant_id,)).fetchone()
    if not row:
        raise DistributionError("SHOP_UNAVAILABLE", "店铺暂不可用", 403)


def visitor_ref(conn, tenant_id, token, now):
    active_shop(conn, tenant_id)
    digest = token_hash(token)
    if not conn.execute("SELECT 1 FROM shop_visitors WHERE tenant_id=? AND token_hash=? AND expires_at>?",
                        (tenant_id, digest, now)).fetchone():
        raise DistributionError("VISITOR_EXPIRED", "访问已过期，请刷新页面", 403)
    return digest


def create_visitor(tenant_id, path=None, *, now=None):
    now = int(time.time() if now is None else now)
    token = secrets.token_hex(32)
    with transaction(path) as conn:
        active_shop(conn, tenant_id)
        conn.execute("INSERT INTO shop_visitors VALUES(?,?,?,?)", (token_hash(token), tenant_id, now + 86400, now))
        conn.execute("""INSERT INTO shop_visitor_days(tenant_id,day,started) VALUES(?,?,1)
            ON CONFLICT(tenant_id,day) DO UPDATE SET started=started+1""", (tenant_id, now // 86400))
    return token


def renew_visitor(tenant_id, token, path=None, *, now=None):
    """Extend the same live identity; expired tokens must never be resurrected."""
    now = int(time.time() if now is None else now)
    with transaction(path) as conn:
        digest = visitor_ref(conn, tenant_id, token, now)
        conn.execute("UPDATE shop_visitors SET expires_at=MAX(expires_at,?) WHERE tenant_id=? AND token_hash=?",
                     (now + 86400, tenant_id, digest))


def issue_tickets(tenant_id, visitor, items, path=None, *, now=None):
    """Trusted discovery input only, never populated from a public URL parameter."""
    now = int(time.time() if now is None else now)
    if not isinstance(items, list) or len(items) > 100:
        raise DistributionError("INVALID_ARGUMENT", "搜索结果数量无效")
    prepared = []
    for item in items:
        if not isinstance(item, dict) or set(item) - {"source_url", "cloud_name", "title", "source_state"}:
            raise DistributionError("INVALID_ARGUMENT", "搜索结果字段无效")
        url, cloud = validated_source_url(item.get("source_url"), item.get("cloud_name"))
        title, state = item.get("title", ""), item.get("source_state", "unknown")
        if (not isinstance(title, str) or len(title) > 1024 or state not in {"unknown", "ok", "bad", "locked"}
                or any(ord(c) < 32 or ord(c) == 127 for c in title)):
            raise DistributionError("INVALID_ARGUMENT", "搜索结果无效")
        try:
            title.encode("utf-8")
        except UnicodeError as exc:
            raise DistributionError("INVALID_ARGUMENT", "搜索结果编码无效") from exc
        prepared.append((url, cloud, title or "未命名资源", state))
    public = []
    with transaction(path) as conn:
        visitor_digest = visitor_ref(conn, tenant_id, visitor, now)
        for url, cloud, title, state in prepared:
            token = secrets.token_hex(32)
            conn.execute("""INSERT INTO search_tickets VALUES(?,?,?,?,?,?,?,?,?,?)""",
                         (token_hash(token), tenant_id, visitor_digest, url, source_digest(url), cloud, title, state, now + 900, now))
            public.append({"result_id": token, "title": title, "cloud_name": cloud, "expires_at": now + 900})
    return public
