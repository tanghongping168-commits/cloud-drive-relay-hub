import logging
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Optional

from src.configs.app_config import SQLITE_DB_PATH, BASE_DIR

logger = logging.getLogger(__name__)
Error = sqlite3.Error


class SQLiteCursorWrapper:
    """包装 sqlite3.Cursor，提供纯净原生 SQLite 游标操作与字典行解析。"""

    def __init__(self, raw_cursor: sqlite3.Cursor, as_dict: bool = False):
        self._cursor = raw_cursor
        self.as_dict = as_dict

    def execute(self, sql: str, params=None):
        if params is None:
            return self._cursor.execute(sql)
        return self._cursor.execute(sql, params)

    def executemany(self, sql: str, params=None):
        if params is None:
            return self._cursor.executemany(sql)
        return self._cursor.executemany(sql, params)

    def fetchone(self):
        row = self._cursor.fetchone()
        if row is None:
            return None
        if self.as_dict and self._cursor.description:
            return {col[0]: row[idx] for idx, col in enumerate(self._cursor.description)}
        return row

    def fetchall(self):
        rows = self._cursor.fetchall()
        if not rows:
            return []
        if self.as_dict and self._cursor.description:
            cols = [col[0] for col in self._cursor.description]
            return [{cols[i]: val for i, val in enumerate(r)} for r in rows]
        return rows

    @property
    def rowcount(self) -> int:
        return self._cursor.rowcount

    @property
    def lastrowid(self) -> Optional[int]:
        return self._cursor.lastrowid

    def close(self):
        self._cursor.close()

    def __iter__(self):
        for row in self.fetchall():
            yield row


class SQLiteConnectionWrapper:
    """包装 sqlite3.Connection，提供便捷的 cursor/commit/rollback 行为。"""

    def __init__(self, raw_conn: sqlite3.Connection):
        self._conn = raw_conn

    def cursor(self, as_dict: bool = False) -> SQLiteCursorWrapper:
        return SQLiteCursorWrapper(self._conn.cursor(), as_dict=as_dict)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()

    def execute(self, sql: str, params=None):
        cursor = self.cursor()
        return cursor.execute(sql, params)

    def executescript(self, script: str):
        return self._conn.executescript(script)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type:
            self.rollback()
        else:
            self.commit()


_db_initialized = False


def _migrate_resource_identity(conn):
    """Replace the old global file-id constraint without losing rows or indexes."""
    indexes = list(conn.execute("PRAGMA index_list(resources)"))
    if not any(row[2] and [c[2] for c in conn.execute(f'PRAGMA index_info("{row[1]}")')] == ["file_id"] for row in indexes):
        return
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='resources'").fetchone()[0]
    sql = re.sub(r'(\bfile_id\s+TEXT(?:\s+DEFAULT\s+NULL)?)\s+UNIQUE\b', r'\1', sql, flags=re.I)
    sql = re.sub(r'CREATE TABLE\s+(?:IF NOT EXISTS\s+)?["`\[]?resources["`\]]?', 'CREATE TABLE resources_identity_migration', sql, count=1, flags=re.I)
    definitions = [r[0] for r in conn.execute("SELECT sql FROM sqlite_master WHERE tbl_name='resources' AND type IN ('index','trigger') AND sql IS NOT NULL")]
    columns = ','.join('"' + r[1] + '"' for r in conn.execute("PRAGMA table_info(resources)"))
    sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='resources'").fetchone()
    conn.execute("SAVEPOINT resource_identity")
    try:
        conn.execute(sql)
        conn.execute(f"INSERT INTO resources_identity_migration ({columns}) SELECT {columns} FROM resources")
        conn.execute("DROP TABLE resources")
        conn.execute("ALTER TABLE resources_identity_migration RENAME TO resources")
        for definition in definitions:
            conn.execute(definition)
        if sequence:
            conn.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name='resources'", sequence)
        conn.execute("RELEASE resource_identity")
    except Exception:
        conn.execute("ROLLBACK TO resource_identity")
        conn.execute("RELEASE resource_identity")
        raise


def _migrate_schema_columns(conn: sqlite3.Connection):
    """在全量建表/建索引前补齐旧版本字段，保留已有数据。"""
    from src.db.account_schema import migrate_account_ownership
    from src.db.resource_schema import add_resource_ownership_columns
    migrate_account_ownership(conn)
    add_resource_ownership_columns(conn)
    additions = {
        "resources": {
            "account_id": "INTEGER DEFAULT NULL",
            "origin_type": "TEXT NOT NULL DEFAULT 'manual'",
            "cover_url": "TEXT DEFAULT NULL",
            "health_status": "TEXT DEFAULT 'unknown'",
            "health_message": "TEXT DEFAULT NULL",
            "checked_at": "DATETIME DEFAULT NULL",
        },
        "temp_share": {"account_id": "INTEGER DEFAULT NULL", "original_key": "TEXT DEFAULT NULL"},
        "api_config": {"checked_at": "DATETIME DEFAULT NULL"},
        "telegram_channel": {"title": "TEXT DEFAULT NULL"},
    }
    for table, definitions in additions.items():
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not columns:
            continue
        for name, definition in definitions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    if conn.execute("PRAGMA table_info(resources)").fetchone():
        conn.execute("CREATE INDEX IF NOT EXISTS idx_resources_account ON resources(account_id)")
    if conn.execute("PRAGMA table_info(temp_share)").fetchone():
        from src.utils.netdisk_utils import share_request_key
        for record_id, url in conn.execute("SELECT id, original_url FROM temp_share WHERE original_key IS NULL").fetchall():
            conn.execute("UPDATE temp_share SET original_key = ? WHERE id = ?", (share_request_key(url), record_id))


def _migrate_legacy_credentials(conn: sqlite3.Connection):
    """一次性迁入旧凭证，并给旧资源关联原账号；不删除回滚所需的旧表。"""
    migration_key = "migration_cookie_config_v1"
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cookie_config'"
    ).fetchone():
        return
    if conn.execute(
        "SELECT 1 FROM system_config WHERE config_key = ?", (migration_key,)
    ).fetchone():
        return

    rows = conn.execute(
        "SELECT cloud_name, cookie, created_at, updated_at FROM cookie_config"
    ).fetchall()
    for cloud_name, credential, created_at, updated_at in rows:
        if not credential or not credential.strip():
            continue
        existing = conn.execute(
            "SELECT id FROM cloud_accounts WHERE tenant_id='MAIN' AND cloud_name = ? AND credential = ? ORDER BY id LIMIT 1",
            (cloud_name, credential),
        ).fetchone()
        if existing:
            account_id = existing[0]
        else:
            cursor = conn.execute(
                """
                INSERT INTO cloud_accounts (cloud_name, account_name, credential, created_at, updated_at)
                VALUES (?, ?, ?, COALESCE(?, CURRENT_TIMESTAMP), COALESCE(?, CURRENT_TIMESTAMP))
                """,
                (cloud_name, f"{cloud_name}-原有账号", credential, created_at, updated_at),
            )
            account_id = cursor.lastrowid
        conn.execute(
            "UPDATE resources SET account_id = ? WHERE tenant_id='MAIN' AND cloud_name = ? AND account_id IS NULL AND file_id IS NOT NULL",
            (account_id, cloud_name),
        )
        conn.execute(
            "UPDATE temp_share SET account_id = ? WHERE tenant_id='MAIN' AND cloud_name = ? AND account_id IS NULL",
            (account_id, cloud_name),
        )
    conn.execute(
        "INSERT INTO system_config (config_key, config_value) VALUES (?, ?)",
        (migration_key, '{"completed": true}'),
    )


def release_database_mode():
    return os.getenv("PAN_RELAY_RELEASE_CREDENTIALS") == "1"


def validate_existing_database(path):
    """Check the prepared MAIN tables without creating a file or running DDL."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
        for table in ("resources", "cloud_accounts", "api_config", "system_config",
                      "temp_share", "telegram_channel", "system_logs", "resource_requests",
                      "storage_cleanup_runs"):
            conn.execute(f"SELECT 1 FROM {table} LIMIT 0")


def init_sqlite_db():
    """Initialize standalone installations or validate a prepared release database."""
    global _db_initialized
    db_path = SQLITE_DB_PATH
    if release_database_mode():
        validate_existing_database(db_path)
        _db_initialized = True
        return
    db_dir = os.path.dirname(db_path)
    if db_dir and not os.path.exists(db_dir):
        os.makedirs(db_dir, exist_ok=True)

    schema_file = os.path.join(BASE_DIR, "schema_sqlite.sql")

    try:
        with closing(sqlite3.connect(db_path, timeout=30.0)) as raw_conn:
            first_setup = raw_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='api_config'"
            ).fetchone() is None
            raw_conn.execute("PRAGMA journal_mode=WAL;")
            raw_conn.execute("PRAGMA synchronous=NORMAL;")
            if not os.path.exists(schema_file):
                raise FileNotFoundError(f"未找到数据库初始化脚本: {schema_file}")
            with open(schema_file, "r", encoding="utf-8") as f:
                schema_sql = f.read()
            _migrate_schema_columns(raw_conn)
            raw_conn.executescript(schema_sql)
            _migrate_schema_columns(raw_conn)
            _migrate_legacy_credentials(raw_conn)
            _migrate_resource_identity(raw_conn)
            from src.db.resource_schema import ensure_request_ownership
            ensure_request_ownership(raw_conn)
            from src.db.storage_cleanup_jobs import ensure_schema
            ensure_schema(raw_conn)
            raw_conn.commit()
            logger.info("SQLite 数据库初始化与表结构校验完成。")
        _db_initialized = True

        if first_setup:
            try:
                from src.services.system_config_service import init_default_search_sources
                init_default_search_sources()
            except Exception as e:
                logger.warning(f"自动初始化默认全量搜索源配置失败: {e}")
    except Exception as e:
        logger.error(f"初始化 SQLite 数据库失败: {e}")
        raise


def get_db_connection() -> Optional[SQLiteConnectionWrapper]:
    """
    获取 SQLite 数据库连接。
    返回封装后的 SQLiteConnectionWrapper。
    """
    global _db_initialized
    if release_database_mode():
        try:
            if not _db_initialized:
                init_sqlite_db()
            uri = Path(SQLITE_DB_PATH).resolve().as_uri() + "?mode=rw"
            return SQLiteConnectionWrapper(sqlite3.connect(uri, uri=True, timeout=10))
        except sqlite3.Error:
            logger.error("正式运行数据库不可用")
            return None
    if not _db_initialized or not os.path.exists(SQLITE_DB_PATH):
        init_sqlite_db()
    else:
        try:
            with closing(sqlite3.connect(SQLITE_DB_PATH, timeout=5.0)) as check_conn:
                row = check_conn.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='resources';"
                ).fetchone()
                if not row or row[0] == 0:
                    init_sqlite_db()
        except Exception:
            init_sqlite_db()

    try:
        raw_conn = sqlite3.connect(SQLITE_DB_PATH, timeout=30.0)
        raw_conn.execute("PRAGMA journal_mode=WAL;")
        raw_conn.execute("PRAGMA synchronous=NORMAL;")
        return SQLiteConnectionWrapper(raw_conn)
    except sqlite3.Error as err:
        logger.error(f"连接 SQLite 数据库失败: {err}")
        return None


@contextmanager
def db_cursor(as_dict: bool = False):
    """
    统一管理连接与游标生命周期的上下文管理器。
    """
    conn = get_db_connection()
    if not conn:
        yield None
        return

    cursor = conn.cursor(as_dict=as_dict)
    try:
        yield cursor
        conn.commit()
    except Exception as err:
        logger.error(f"数据库操作出错: {err}")
        conn.rollback()
        raise
    finally:
        try:
            cursor.close()
        finally:
            conn.close()


def vacuum_db() -> bool:
    """执行 SQLite VACUUM，压缩数据库并自动归还硬盘碎片空间。"""
    try:
        raw_conn = sqlite3.connect(SQLITE_DB_PATH, timeout=60.0)
        raw_conn.execute("VACUUM;")
        raw_conn.close()
        logger.info("SQLite 数据库已成功执行 VACUUM 压缩，已归还磁盘空间。")
        return True
    except Exception as e:
        logger.error(f"执行 VACUUM 释放磁盘空间失败: {e}")
        return False

