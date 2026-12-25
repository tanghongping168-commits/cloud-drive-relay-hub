"""Fail-closed release startup checks; no app import, migration or network I/O."""
import io
import json
import os
from pathlib import Path
import re
import stat

from dotenv.parser import parse_stream

ROLES = ("web", "delivery", "maintenance", "notifications", "domains", "permission", "cleanup", "reports", "scheduler", "preflight")
ROLE_SWITCHES = {"maintenance": "DISTRIBUTION_ACCOUNT_MAINTENANCE_ENABLED",
                 "notifications": "DISTRIBUTION_NOTIFICATION_WORKER_ENABLED",
                 "domains": "DISTRIBUTION_DOMAIN_WORKER_ENABLED", "permission": "DISTRIBUTION_DOMAIN_WORKER_ENABLED",
                 "cleanup": "DISTRIBUTION_CLEANUP_ENABLED", "reports": "DISTRIBUTION_REPORT_EXPORT_ENABLED"}
FIXED_SETTINGS = {"RELEASE_IMAGE", "SQLITE_DB_PATH", "DISTRIBUTION_DB_PATH", "RELEASE_WEB_PORT", "RELEASE_PERMISSION_PORT"}
BOOLEAN_SETTINGS = {"DISTRIBUTION_ENABLED", "DISTRIBUTION_SHOPS_READY", "DISTRIBUTION_REGISTRATION_ENABLED",
                    "DISTRIBUTION_MANAGED_DOMAINS_READY", "DISTRIBUTION_COOKIE_SECURE", "DISTRIBUTION_QR_LOGIN_ENABLED",
                    "DISTRIBUTION_REMOTE_RECOVERY_ENABLED",
                    "DISTRIBUTION_UC_QR_LOGIN_ENABLED",
                    "DISTRIBUTION_ALIYUN_QR_LOGIN_ENABLED",
                    "DISTRIBUTION_SCHEDULER_HEALTH_REQUIRED",
                    *ROLE_SWITCHES.values()}


class ReleaseConfigurationError(Exception):
    pass


def private_file_mode(mode):
    return not stat.S_IMODE(mode) & 0o137


def read_runtime_file(path):
    file = Path(path)
    if not file.is_file() or file.is_symlink():
        raise ReleaseConfigurationError("RUNTIME_FILE_UNAVAILABLE")
    if os.name == "posix" and not private_file_mode(file.stat().st_mode):
        raise ReleaseConfigurationError("RUNTIME_FILE_PERMISSIONS")
    with file.open("rb") as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ReleaseConfigurationError("RUNTIME_FILE_TOO_LARGE")
    try:
        records = parse_stream(io.StringIO(raw.decode("utf-8")))
        values = {}
        for item in records:
            if item.error or item.key and (not re.fullmatch(r"[A-Z][A-Z0-9_]*", item.key)
                    or item.key in values or item.value is None or item.key in FIXED_SETTINGS):
                raise ReleaseConfigurationError("RUNTIME_FILE_INVALID")
            if item.key:
                values[item.key] = item.value
        return values
    except UnicodeError as exc:
        raise ReleaseConfigurationError("RUNTIME_FILE_INVALID") from exc


def _integer(settings, name, default, low, high):
    value = settings.get(name, str(default))
    if not isinstance(value, str) or not value.isascii() or not value.isdigit() or not low <= int(value) <= high:
        raise ReleaseConfigurationError("RUNTIME_LIMIT_INVALID")
    return int(value)


def validate_release(role, settings):
    from src.utils.sqlite_runtime import require_wal_reset_fix
    require_wal_reset_fix()
    from src.db.distribution import read_connection, require_initialized, validate_agent_modules
    from src.services.credential_vault import CredentialVault
    from src.services.distribution_preflight_service import _strong_secret
    from src.services.domain_lifecycle_service import DomainPolicy, public_hostname
    if role not in ROLES:
        raise ReleaseConfigurationError("ROLE_INVALID")
    image = settings.get("RELEASE_IMAGE", "")
    if not isinstance(image, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]*@sha256:[a-f0-9]{64}", image):
        raise ReleaseConfigurationError("IMMUTABLE_IMAGE_REQUIRED")
    for name in BOOLEAN_SETTINGS:
        if str(settings.get(name, "false")) not in {"true", "false"}:
            raise ReleaseConfigurationError("RUNTIME_BOOLEAN_INVALID")
    if settings.get("DISTRIBUTION_ENABLED") != "true" or settings.get("DISTRIBUTION_COOKIE_SECURE") != "true":
        raise ReleaseConfigurationError("PRODUCTION_SECURITY_REQUIRED")
    if any(str(settings.get(name, "false")).lower() not in {"false", "0", "no", "off", ""} for name in ("DEBUG", "FLASK_DEBUG")):
        raise ReleaseConfigurationError("DEBUG_FORBIDDEN")
    if settings.get("FLASK_ENV") == "development" or settings.get("ADMIN_RESET_PASSWORD") or settings.get("FORCE_RESET_PASSWORD"):
        raise ReleaseConfigurationError("RESET_OR_DEVELOPMENT_FORBIDDEN")
    if (not _strong_secret(settings.get("SECRET_KEY")) or not _strong_secret(settings.get("DISTRIBUTION_SECRET"))
            or any(settings[name].startswith("REPLACE_") for name in ("SECRET_KEY", "DISTRIBUTION_SECRET"))
            or settings["SECRET_KEY"] == settings["DISTRIBUTION_SECRET"]):
        raise ReleaseConfigurationError("STRONG_DISTINCT_SECRETS_REQUIRED")
    CredentialVault(settings.get("DISTRIBUTION_CREDENTIAL_KEYS"), settings.get("DISTRIBUTION_CREDENTIAL_ACTIVE_KEY"))
    from src.services.distribution_provider_policy import approved_transfers, approved_recovery
    approved_transfers(settings, release=True)
    approved_recovery(settings, release=True)
    main_host = public_hostname(settings.get("RELEASE_MAIN_HOST", ""))
    DomainPolicy.configured(settings)
    switch = ROLE_SWITCHES.get(role)
    if switch and settings.get(switch) != "true":
        raise ReleaseConfigurationError("ROLE_NOT_ENABLED")
    from src.services.agent_cleanup_service import ID_CLOUDS
    approved = {name.strip() for name in settings.get("DISTRIBUTION_CLEANUP_APPROVED_CLOUDS", "").split(",") if name.strip()}
    cleanup = settings.get("DISTRIBUTION_CLEANUP_ENABLED", "false") == "true"
    if cleanup and (not approved or not approved <= ID_CLOUDS) or not cleanup and approved:
        raise ReleaseConfigurationError("CLEANUP_POLICY_INVALID")
    web_port = _integer(settings, "RELEASE_WEB_PORT", 5004, 1024, 65535)
    permission_port = _integer(settings, "RELEASE_PERMISSION_PORT", 5008, 1024, 65535)
    threads = _integer(settings, "WEB_THREADS", 8, 1, 64)
    from src.services.password_work_service import configured_workers
    configured_workers(settings)
    from src.services.shop_search_capacity import configured_workers as search_workers
    search_workers(settings)
    from src.services.distribution_limits_service import DEFAULTS, read_capacity
    from src.services.distribution_policy_service import read_policy
    from src.services import public_access_service as public_access
    for name, default in DEFAULTS.items():
        _integer(settings, "DISTRIBUTION_" + name, default, 1, 100000)
    for name in public_access.DEFAULTS:
        public_access.configured_limit(name, settings)
    if web_port == permission_port:
        raise ReleaseConfigurationError("PORT_CONFLICT")
    database = Path(settings.get("SQLITE_DB_PATH", ""))
    other = Path(settings.get("DISTRIBUTION_DB_PATH", ""))
    if not database.is_absolute() or not other.is_absolute() or database.resolve() != other.resolve() or not database.is_file():
        raise ReleaseConfigurationError("ONE_EXISTING_DATABASE_REQUIRED")
    require_initialized(database)
    from src.db.connection import validate_existing_database
    validate_existing_database(database)
    if settings.get("DISTRIBUTION_REPORT_EXPORT_ENABLED", "false") == "true":
        with read_connection(database) as conn:
            if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                raise ReleaseConfigurationError("EXPORT_WAL_REQUIRED")
    from werkzeug.security import check_password_hash
    with read_connection(database) as conn:
        from src.db.transfer_remote_files import schema_present as files_schema
        if not files_schema(conn):
            raise ReleaseConfigurationError("REMOTE_FILE_SCHEMA_REQUIRED")
        if conn.execute("""SELECT count(*) FROM sqlite_master WHERE type='table'
            AND name IN ('storage_cleanup_runs','transfer_share_checks')""").fetchone()[0] != 2:
            raise ReleaseConfigurationError("RELEASE_JOB_SCHEMA_REQUIRED")
        validate_agent_modules(conn)
        read_capacity(conn)
        read_policy(conn)
        public_access.read_policy(conn)
        if not conn.execute("SELECT 1 FROM tenant_domains WHERE tenant_id='MAIN' AND kind='main' AND status='active' AND hostname=?", (main_host,)).fetchone():
            raise ReleaseConfigurationError("MAIN_HOST_MISMATCH")
        row = conn.execute("SELECT config_value FROM system_config WHERE config_key='admin_auth_config'").fetchone()
        value = json.loads(row[0]) if row else {}
        if (not isinstance(value, dict) or not value.get("username") or not value.get("auth_version")
                or value.get("is_default_password") is not False or not isinstance(value.get("password_hash"), str)
                or not value["password_hash"].startswith(("scrypt:", "pbkdf2:sha256:"))
                or check_password_hash(value["password_hash"], "admin123")):
            raise ReleaseConfigurationError("INITIALIZED_ADMIN_REQUIRED")
    return {"database": str(database.resolve()), "main_host": main_host, "web_port": web_port,
            "permission_port": permission_port, "threads": threads}


def web_options(config):
    return {"host": "127.0.0.1", "port": config["web_port"], "threads": config["threads"],
            "trusted_proxy": "127.0.0.1", "trusted_proxy_count": 1,
            "trusted_proxy_headers": {"x-forwarded-for", "x-forwarded-proto"},
            "clear_untrusted_proxy_headers": True, "expose_tracebacks": False,
            "max_request_body_size": 16 * 1024 * 1024, "max_request_header_size": 32768,
            "connection_limit": 100, "channel_timeout": 60}


def release_http_app(app, config=None):
    def run(environ, start_response):
        if environ.get("PATH_INFO") == "/internal/readyz":
            # Waitress resolves the one trusted proxy before this middleware.
            # Public/tenant Host validation stays unchanged. Only a loopback
            # probe may use the configured MAIN binding for readiness checks.
            if (environ.get("REMOTE_ADDR") not in {"127.0.0.1", "::1"} or not config
                    or environ.get("REQUEST_METHOD") not in {"GET", "HEAD"}):
                start_response("403 Forbidden", [("Content-Type", "application/json"), ("Cache-Control", "no-store")])
                return [b'{"status":"unavailable"}']
            environ["PATH_INFO"] = "/readyz"
            environ["HTTP_HOST"] = config["main_host"]
        # Waitress has already resolved the trusted hop into REMOTE_ADDR.
        for name in ("HTTP_X_FORWARDED_FOR", "HTTP_X_REAL_IP", "HTTP_CF_CONNECTING_IP", "HTTP_TRUE_CLIENT_IP"):
            environ.pop(name, None)
        return app(environ, start_response)
    return run
