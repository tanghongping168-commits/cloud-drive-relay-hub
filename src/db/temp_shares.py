import logging
from typing import Any, Dict, List, Optional

from src.db.connection import Error, get_db_connection, db_cursor
from src.utils.netdisk_utils import share_request_key

logger = logging.getLogger(__name__)
def get_active_temp_share(original_url: str, cloud_name: str, include_expired=False) -> Optional[Dict[str, Any]]:

    conn = get_db_connection()
    if not conn:
        return None

    try:
        cursor = conn.cursor(as_dict=True)
        cursor.execute(
            f"""
            SELECT id, original_url, title, cloud_name, temp_share_url, file_id, account_id, status, expires_at
            FROM temp_share
            WHERE tenant_id='MAIN' AND (original_url = ? OR original_key = ?)
              AND cloud_name = ?
              AND status = 'active'
              {"" if include_expired else "AND expires_at > datetime('now')"}
            ORDER BY id DESC
            LIMIT 1
            """,
            (original_url, share_request_key(original_url), cloud_name),
        )
        return cursor.fetchone()
    except Error as err:
        logger.error(f"查询有效临时分享失败: {err}")
        return None
    finally:
        cursor.close()
        conn.close()


def touch_temp_share(record_id: int) -> bool:
    conn = get_db_connection()
    if not conn:
        return False

    try:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE temp_share SET last_accessed_at = datetime('now') WHERE tenant_id='MAIN' AND id = ?",
            (record_id,),
        )
        conn.commit()
        return cursor.rowcount > 0
    except Error as err:
        logger.error(f"更新临时分享访问时间失败: {err}")
        conn.rollback()
        return False
    finally:
        cursor.close()
        conn.close()


def create_temp_share_record(
    original_url: str,
    title: str,
    cloud_name: str,
    temp_share_url: str,
    file_id: str,
    expires_in_hours: Optional[int] = None,
    expires_in_minutes: Optional[int] = None,
    account_id: Optional[int] = None,
) -> Optional[int]:
    conn = get_db_connection()
    if not conn:
        return None

    try:
        cursor = conn.cursor()
        if expires_in_minutes is not None:
            mins = max(30, int(expires_in_minutes))
            cursor.execute(
                """
                INSERT INTO temp_share (
                  original_url, original_key, title, cloud_name, temp_share_url, file_id, account_id, status, expires_at, last_accessed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', datetime('now', '+' || ? || ' minutes'), datetime('now'))
                """,
                (original_url, share_request_key(original_url), title, cloud_name, temp_share_url, file_id, account_id, mins),
            )
        else:
            hours = int(expires_in_hours) if expires_in_hours is not None else 6
            cursor.execute(
                """
                INSERT INTO temp_share (
                  original_url, original_key, title, cloud_name, temp_share_url, file_id, account_id, status, expires_at, last_accessed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'active', datetime('now', '+' || ? || ' hours'), datetime('now'))
                """,
                (original_url, share_request_key(original_url), title, cloud_name, temp_share_url, file_id, account_id, hours),
            )
        conn.commit()
        return cursor.lastrowid
    except Error as err:
        logger.error(f"创建临时分享记录失败: {err}")
        conn.rollback()
        return None
    finally:
        cursor.close()
        conn.close()


def list_expired_temp_shares(limit: int = 50, *, strict=False) -> List[Dict[str, Any]]:
    conn = get_db_connection()
    if not conn:
        if strict:
            raise RuntimeError("无法读取过期临时分享")
        return []

    try:
        cursor = conn.cursor(as_dict=True)
        cursor.execute(
            """
            SELECT id, original_url, title, cloud_name, temp_share_url, file_id, account_id
            FROM temp_share
            WHERE tenant_id='MAIN' AND status = 'active'
              AND expires_at <= datetime('now')
            ORDER BY expires_at ASC
            LIMIT ?
            """,
            (limit,),
        )
        return cursor.fetchall()
    except Error as err:
        if strict:
            raise
        logger.error(f"查询过期临时分享失败: {err}")
        return []
    finally:
        cursor.close()
        conn.close()


def mark_temp_share_deleted(record_id: int) -> bool:
    conn = get_db_connection()
    if not conn:
        return False

    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            UPDATE temp_share
            SET status = 'deleted', deleted_at = datetime('now')
            WHERE tenant_id='MAIN' AND id = ?
            """,
            (record_id,),
        )
        conn.commit()
        return cursor.rowcount > 0
    except Error as err:
        logger.error(f"标记临时分享已删除失败: {err}")
        conn.rollback()
        return False
    finally:
        cursor.close()
        conn.close()


def mark_temp_share_deleted_by_url_or_file(url: Optional[str] = None, file_id: Optional[str] = None,
                                           account_id=None, cloud_name=None, *, strict=False) -> int:
    """根据 temp_share_url、original_url 或 file_id 将有效临时分享记录标记为已删除"""
    if not url and not file_id:
        return 0

    conn = get_db_connection()
    if not conn:
        if strict:
            raise RuntimeError("无法保存临时分享清理状态")
        return 0

    try:
        cursor = conn.cursor()
        clauses = []
        params = []
        if url:
            clauses.append("(temp_share_url = ? OR original_url = ?)")
            params.extend([url, url])
        if file_id and cloud_name:
            clauses.append("file_id = ?")
            params.append(str(file_id))
        if not clauses:
            return 0
        scope = ""
        if cloud_name:
            scope = " AND cloud_name = ? AND account_id IS ?"
            params.extend([cloud_name, account_id])

        sql = f"""
        UPDATE temp_share
        SET status = 'deleted', deleted_at = datetime('now')
        WHERE tenant_id='MAIN' AND status = 'active' AND ({' OR '.join(clauses)}) {scope}
        """
        cursor.execute(sql, params)
        conn.commit()
        return cursor.rowcount
    except Error as err:
        conn.rollback()
        if strict:
            raise
        logger.error(f"按 URL/file_id 标记临时分享已删除失败: {err}")
        return 0
    finally:
        cursor.close()
        conn.close()


def renew_temp_share(record_id, minutes):
    with db_cursor() as cursor:
        if cursor is None:
            return False
        cursor.execute("""UPDATE temp_share SET expires_at=datetime('now', '+' || ? || ' minutes'),
                          last_accessed_at=datetime('now'), updated_at=datetime('now')
                          WHERE tenant_id='MAIN' AND id=? AND status='active'""", (max(30, int(minutes)), record_id))
        return cursor.rowcount == 1


def has_live_temp_reference(file_id, cloud_name, account_id=None, exclude_id=-1):
    with db_cursor() as cursor:
        if cursor is None:
            raise RuntimeError("无法确认分享引用，暂缓物理删除")
        cursor.execute("""SELECT 1 FROM temp_share WHERE tenant_id='MAIN' AND file_id=? AND cloud_name=? AND account_id IS ?
                          AND id != ? AND status='active' AND expires_at > datetime('now') LIMIT 1""",
                       (str(file_id), cloud_name, account_id, exclude_id))
        return cursor.fetchone() is not None


def get_expired_temp_share(record_id, *, strict=False):
    with db_cursor(as_dict=True) as cursor:
        if cursor is None:
            if strict:
                raise RuntimeError("无法核对过期临时分享")
            return None
        cursor.execute("SELECT * FROM temp_share WHERE tenant_id='MAIN' AND id=? AND status='active' AND expires_at <= datetime('now')", (record_id,))
        return cursor.fetchone()
