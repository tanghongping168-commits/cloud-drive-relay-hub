import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from src.db.connection import Error, get_db_connection
from src.db.distribution import DistributionError, read_connection, transaction

logger = logging.getLogger(__name__)

REQUEST_STATUSES = {"pending", "completed", "ignored"}


def create_resource_request(
    resource_name: str,
    contact: Optional[str] = None,
    note: Optional[str] = None,
    client_ip: Optional[str] = None,
) -> Tuple[bool, str, Optional[int]]:
    """
    新建用户求片/需求提交记录。
    """
    resource_name = str(resource_name or "").strip()
    if not resource_name:
        return False, "资源名称不能为空", None

    contact = str(contact or "").strip()[:100] if contact else None
    note = str(note or "").strip()[:500] if note else None
    client_ip = str(client_ip or "").strip()[:50] if client_ip else None

    conn = get_db_connection()
    if not conn:
        return False, "数据库连接不可用", None

    try:
        cursor = conn.cursor()
        sql = (
            "INSERT INTO resource_requests (resource_name, contact, note, status, client_ip) "
            "VALUES (?, ?, ?, 'pending', ?)"
        )
        cursor.execute(sql, (resource_name, contact, note, client_ip))
        conn.commit()
        request_id = cursor.lastrowid
        logger.info(f"成功记录用户求片需求: ID={request_id}, 资源='{resource_name}', IP={client_ip}")
        return True, "求片需求已成功提交", request_id
    except Error as err:
        logger.error(f"写入求片需求失败: {err}")
        conn.rollback()
        return False, f"数据库写入失败: {err}", None
    finally:
        cursor.close()
        conn.close()


def _counts(conn, tenant_id):
    counts = {"total": 0, "pending": 0, "completed": 0, "ignored": 0}
    for status, count in conn.execute("""SELECT status, COUNT(*) FROM resource_requests
            WHERE tenant_id=? GROUP BY status""", (tenant_id,)):
        counts["total"] += count
        if status in REQUEST_STATUSES:
            counts[status] = count
    return counts


def get_resource_request_counts(*, tenant_id: str = "MAIN") -> Dict[str, int]:
    with read_connection() as conn:
        return _counts(conn, tenant_id)


def admin_request_page(status=None, keyword=None, page=1, page_size=20, *, tenant_id="MAIN"):
    """Read totals, filters and the current page from one snapshot, even after a removal."""
    page = max(1, int(page or 1))
    page_size = max(1, min(100, int(page_size or 20)))
    conditions, params = ["tenant_id=?"], [tenant_id]
    if status and status != "all":
        conditions.append("status=?")
        params.append(status)
    if keyword and keyword.strip():
        conditions.append("(resource_name LIKE ? OR contact LIKE ? OR note LIKE ?)")
        params.extend([f"%{keyword.strip()}%"] * 3)
    where = " AND ".join(conditions)
    try:
        with read_connection() as conn:
            conn.execute("BEGIN")
            counts = _counts(conn, tenant_id)
            if keyword and keyword.strip():
                total = conn.execute(f"SELECT COUNT(*) FROM resource_requests WHERE {where}", params).fetchone()[0]
            else:
                total = counts.get(status, 0) if status and status != "all" else counts["total"]
            page = min(page, max(1, (total + page_size - 1) // page_size))
            rows = conn.execute(f"""SELECT id,resource_name,COALESCE(contact,'') AS contact,
                COALESCE(note,'') AS note,status,COALESCE(client_ip,'') AS client_ip,created_at,updated_at
                FROM resource_requests WHERE {where} ORDER BY created_at DESC,id DESC LIMIT ? OFFSET ?""",
                [*params, page_size, (page - 1) * page_size])
            return {"items": [dict(row) for row in rows], "total": total, "page": page,
                    "page_size": page_size, "counts": counts}
    except Error as exc:
        raise DistributionError("TEMPORARILY_UNAVAILABLE", "求片列表暂时不可用，请重试", 503) from exc


def get_resource_requests(status: Optional[str] = None, keyword: Optional[str] = None,
                          page: int = 1, page_size: int = 20, *,
                          tenant_id: str = "MAIN") -> Tuple[List[Dict[str, Any]], int]:
    result = admin_request_page(status, keyword, page, page_size, tenant_id=tenant_id)
    return result["items"], result["total"]


def pending_request_shops(page, path=None):
    """Only MAIN can open the queue. Contacts and notes remain in the scoped detail."""
    with read_connection(path) as conn:
        rows = conn.execute("""SELECT t.id AS shop,t.slug,COUNT(*) AS pending,MIN(r.created_at) AS oldest
            FROM resource_requests r JOIN tenants t ON t.id=r.tenant_id
            WHERE r.status='pending' AND t.kind='agent'
            GROUP BY t.id ORDER BY oldest ASC,t.id ASC LIMIT 21 OFFSET ?""", ((page - 1) * 20,)).fetchall()
        return {"items": [dict(row) for row in rows[:20]], "has_more": len(rows) > 20, "page": page}


def _change_resource_request(tenant_id, request_id, expected_status, *, status=None):
    if not 1 <= request_id <= 2**63 - 1:
        return False
    try:
        with transaction() as conn:
            row = conn.execute("SELECT status FROM resource_requests WHERE tenant_id=? AND id=?",
                               (tenant_id, request_id)).fetchone()
            if not row:
                return False
            if expected_status is not None and row["status"] != expected_status:
                raise DistributionError("REQUEST_CHANGED", "该求片已由其他操作更新，请刷新后核对", 409)
            if status is None:
                conn.execute("DELETE FROM resource_requests WHERE tenant_id=? AND id=?", (tenant_id, request_id))
            elif row["status"] != status:
                conn.execute("""UPDATE resource_requests SET status=?,updated_at=CURRENT_TIMESTAMP
                    WHERE tenant_id=? AND id=?""", (status, tenant_id, request_id))
            return True
    except Error as exc:
        raise DistributionError("TEMPORARILY_UNAVAILABLE", "求片处理暂时不可用，请刷新核对", 503) from exc


def update_resource_request_status(request_id: int, status: str, *, tenant_id: str = "MAIN",
                                   expected_status: Optional[str] = None) -> bool:
    if status not in REQUEST_STATUSES:
        return False
    return _change_resource_request(tenant_id, request_id, expected_status, status=status)


def delete_resource_request(request_id: int, *, tenant_id: str = "MAIN", expected_status: Optional[str] = None) -> bool:
    return _change_resource_request(tenant_id, request_id, expected_status)


def recent_shop_requests(tenant_id, visitor, path=None):
    """The visitor sees their own progress, without contact details or internal IDs."""
    from src.services.shop_ticket_service import visitor_ref

    with read_connection(path) as conn:
        conn.execute("BEGIN")
        ref = visitor_ref(conn, tenant_id, visitor, int(time.time()))
        rows = conn.execute("""SELECT resource_name,status,created_at,updated_at
            FROM resource_requests INDEXED BY idx_resource_requests_replay
            WHERE tenant_id=? AND visitor_ref=? AND request_key IS NOT NULL
            ORDER BY id DESC LIMIT 20""", (tenant_id, ref))
        return [dict(row) for row in rows]


def submit_shop_request(tenant_id, visitor, key, data, path=None):
    from src.services.shop_ticket_service import visitor_ref

    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", key):
        raise DistributionError("INVALID_ARGUMENT", "请求编号无效，请重新打开求片表单")
    values = []
    for field, size in (("resource_name", 120), ("contact", 100), ("note", 500)):
        value = data[field]
        if not isinstance(value, str):
            raise DistributionError("INVALID_ARGUMENT", "求片内容格式不正确")
        value = value.strip()
        if (len(value) > size or field == "resource_name" and not value
                or any(ord(char) < 32 and char not in "\n\r\t" or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
            raise DistributionError("INVALID_ARGUMENT", "请填写资源名称并检查内容长度")
        values.append(value)
    with transaction(path) as conn:
        owner_ref = visitor_ref(conn, tenant_id, visitor, int(time.time()))
        existing = conn.execute("""SELECT id,resource_name,contact,note FROM resource_requests
            WHERE tenant_id=? AND visitor_ref=? AND request_key=?""", (tenant_id, owner_ref, key)).fetchone()
        if existing:
            if list(existing)[1:] != values:
                raise DistributionError("IDEMPOTENCY_CONFLICT", "提交内容已变更，请使用新的请求编号", 409)
            return False
        conn.execute("""INSERT INTO resource_requests
            (tenant_id,visitor_ref,request_key,resource_name,contact,note,status)
            VALUES (?,?,?,?,?,?,'pending')""", (tenant_id, owner_ref, key, *values))
        return True
