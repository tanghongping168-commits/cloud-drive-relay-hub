"""Explicit, caller-owned transactions for distribution data.

Importing this module never creates a database or runs migrations.
"""
from contextlib import contextmanager, closing
from pathlib import Path
import sqlite3

from src.utils.distribution_errors import DistributionError

SCHEMA_VERSION = 20


def database_path():
    from flask import current_app, has_app_context
    if has_app_context() and current_app.config.get("DISTRIBUTION_DB_PATH"):
        return current_app.config["DISTRIBUTION_DB_PATH"]
    from src.db import connection
    return connection.SQLITE_DB_PATH


def connect(path=None):
    path = Path(path or database_path()).resolve()
    conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA busy_timeout=10000")
    return conn


@contextmanager
def read_connection(path=None):
    with closing(connect(path)) as conn:
        conn.execute("PRAGMA query_only=ON")
        yield conn


@contextmanager
def transaction(path=None):
    with closing(connect(path)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise


def require_initialized(path=None):
    try:
        with read_connection(path) as conn:
            versions = [row[0] for row in conn.execute(
                "SELECT version FROM distribution_migrations ORDER BY version"
            )]
            if versions != list(range(1, SCHEMA_VERSION + 1)):
                raise sqlite3.OperationalError("Unsupported distribution schema")
    except sqlite3.Error as exc:
        raise DistributionError("DISTRIBUTION_NOT_INITIALIZED",
                                "代理系统尚未完成初始化", 503) from exc


def validate_agent_modules(conn):
    conn.execute("SELECT tenant_id,visitor_ref,request_key FROM resource_requests LIMIT 0")
    conn.execute("SELECT tenant_id,day,started FROM shop_visitor_days LIMIT 0")
    conn.execute("SELECT user_id,token_hash FROM agent_password_recovery LIMIT 0")
    return True


def migrate(path, main_host):
    """Run only from an explicit deployment command, or on an isolated test DB."""
    from src.services.domain_service import normalize_hostname
    main_host = normalize_hostname(main_host, allow_local=True)
    schema = Path(__file__).resolve().parents[2] / "schema_distribution.sql"
    # executescript commits implicitly; split complete SQL statements so the
    # DDL, MAIN registration and migration marker share one transaction.
    script, statements = "", []
    for line in schema.read_text(encoding="utf-8").splitlines(True):
        script += line
        if sqlite3.complete_statement(script):
            statements.append(script)
            script = ""
    if script.strip():
        raise RuntimeError("Incomplete distribution schema")
    with transaction(path) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='distribution_migrations'").fetchone():
            unknown = conn.execute("SELECT 1 FROM distribution_migrations WHERE version<1 OR version>? LIMIT 1", (SCHEMA_VERSION,)).fetchone()
            if unknown:
                raise DistributionError("DISTRIBUTION_SCHEMA_UNSUPPORTED", "数据库版本不受当前程序支持，停止迁移", 409)
        from src.db.account_schema import migrate_account_ownership
        migrate_account_ownership(conn)
        from src.db.resource_schema import ensure_request_ownership, migrate_resource_ownership
        # Rebuild legacy global uniques before new tables reference resources.
        migrate_resource_ownership(conn)
        ensure_request_ownership(conn)
        old_qr = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='agent_qr_authorizations'").fetchone()
        rebuild_qr = old_qr is not None and "'阿里云盘'" not in old_qr[0]
        if rebuild_qr:
            conn.execute("ALTER TABLE agent_qr_authorizations RENAME TO agent_qr_authorizations_v16")
            conn.execute("DROP INDEX IF EXISTS idx_agent_qr_expiry")
            conn.execute("DROP INDEX IF EXISTS idx_agent_qr_owner")
        for statement in statements:
            conn.execute(statement)
        from src.db.storage_cleanup_jobs import ensure_schema as ensure_storage_cleanup_schema
        ensure_storage_cleanup_schema(conn)
        if rebuild_qr:
            columns = "id,tenant_id,actor,session_hash,request_key,request_digest,cloud_name,account_name,status,sealed_state,credential_key_version,account_id,error_code,lease_token,lease_until,poll_after,expires_at,created_at,updated_at"
            conn.execute(f"INSERT INTO agent_qr_authorizations ({columns}) SELECT {columns} FROM agent_qr_authorizations_v16")
            conn.execute("DROP TABLE agent_qr_authorizations_v16")
        if not conn.execute("SELECT 1 FROM distribution_migrations WHERE version=16").fetchone():
            # One explicit, transactional backfill; a repeated migration must not
            # repopulate already reclaimed artifacts from retained audit history.
            conn.execute("""INSERT OR IGNORE INTO report_export_reclamation(token,next_check_at)
                SELECT a.token,CASE WHEN j.status='ready' AND j.lease_token=a.token
                    THEN j.expires_at ELSE a.started_at+86700 END
                FROM report_export_attempts a JOIN report_export_jobs j ON j.id=a.job_id""")
        existing = conn.execute("SELECT hostname FROM tenant_domains WHERE tenant_id='MAIN'").fetchall()
        if existing and main_host not in {r[0] for r in existing}:
            raise DistributionError("MAIN_DOMAIN_CONFLICT", "主站域名与已登记配置不一致", 409)
        conn.execute("INSERT OR IGNORE INTO tenants(id,slug,kind,status) VALUES('MAIN','main','main','active')")
        conn.execute("INSERT OR IGNORE INTO tenant_domains(tenant_id,hostname,kind,status) VALUES('MAIN',?,'main','active')", (main_host,))
        conn.execute("""INSERT OR IGNORE INTO domain_checks(domain_id,generation,updated_at)
            SELECT id,lower(hex(randomblob(16))),unixepoch() FROM tenant_domains
            WHERE kind='managed' AND status='provisioning'""")
        conn.execute("INSERT OR IGNORE INTO pricing_rules(version,points_per_yuan,delivery_cost_points) VALUES(1,100,1)")
        for kind in ("service", "issuance", "adjustment"):
            conn.execute("INSERT OR IGNORE INTO point_accounts(id,tenant_id,kind) VALUES(?,'MAIN',?)", ("MAIN:" + kind, kind))
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(1)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(2)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(3)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(4)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(5)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(6)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(7)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(8)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(9)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(10)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(11)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(12)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(13)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(14)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(15)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(16)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(17)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(18)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(19)")
        conn.execute("INSERT OR IGNORE INTO distribution_migrations(version) VALUES(20)")


def rate_limit(scope, identity, limit, window, now, path=None):
    rate_limit_many(((scope, identity, limit),), window, now, path)


def rate_limit_many(budgets, window, now, path=None):
    """Commit all dimensions of one admitted request together."""
    bucket = int(now) // window
    with transaction(path) as conn:
        for scope, identity, maximum in budgets:
            updated = conn.execute("""INSERT INTO distribution_limits(scope,identity,bucket,hits,expires_at)
                VALUES(?,?,?,1,?) ON CONFLICT(scope,identity,bucket) DO UPDATE SET hits=hits+1
                WHERE hits<?""", (scope, identity, bucket, (bucket + 1) * window, maximum)).rowcount
            if not updated:
                raise DistributionError("RATE_LIMITED", "请求过于频繁，请稍后重试", 429)
