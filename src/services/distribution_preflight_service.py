"""Read-only release checks, without app imports, dotenv loading or network I/O."""
import json
from pathlib import Path
import sqlite3
import time

from werkzeug.security import check_password_hash

from src.db.distribution import DistributionError, read_connection, require_initialized
from src.services.credential_vault import CredentialVault
from src.services.delivery_audit_service import audit_deliveries
from src.services.distribution_limits_service import DEFAULTS
from src.services.domain_lifecycle_service import DomainPolicy, public_hostname


def _strong_secret(value):
    return (isinstance(value,str) and value.isascii() and len(value)>=32 and len(set(value))>=10
            and not any(part in value.lower() for part in ("default","changeme","isolated","your_secret","<",">")))


def main_credentials_ready(conn, vault):
    for row in conn.execute("SELECT * FROM cloud_accounts WHERE tenant_id='MAIN'"):
        if row["extra_data"] is not None or row["credential_key_version"] is None:
            return False
        vault.decrypt(row)
    has_legacy_table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='cookie_config'").fetchone()
    return not has_legacy_table or not conn.execute("SELECT 1 FROM cookie_config LIMIT 1").fetchone()


def active_qr_credential_rows(conn, now):
    return conn.execute("""SELECT * FROM agent_qr_authorizations
        WHERE expires_at>? AND (status IN ('waiting','polling','ready')
            OR (status='creating' AND (sealed_state IS NOT NULL OR credential_key_version IS NOT NULL)))""", (now,))


def verify_agent_credentials(conn, vault, now):
    for row in conn.execute("SELECT * FROM cloud_accounts WHERE tenant_id<>'MAIN'"):
        vault.decrypt(row)
    from src.services.agent_qr_service import decrypt_state
    for row in active_qr_credential_rows(conn, now):
        decrypt_state(vault, row)
    return True


def inspect_release(path,main_host,settings,now=None,*,require_main_encryption=False):
    """Static success is not DNS, provider, capacity or deployment acceptance."""
    now=int(time.time()) if now is None else int(now)
    checks=[]
    def check(name,fn):
        try:
            ok=bool(fn())
        except (DistributionError,sqlite3.Error,OSError,ValueError,TypeError,KeyError,OverflowError):
            ok=False
        checks.append({"check":name,"status":"PASS" if ok else "FAIL"})
        return ok

    check("database_exists",lambda:Path(path).is_file())
    from src.utils.sqlite_runtime import wal_reset_fixed
    check("sqlite_wal_reset_fix", wal_reset_fixed)
    def initialized():
        require_initialized(path)
        return True
    if not check("schema_current",initialized):
        return {"static_ok":False,"release_approved":False,"checks":checks,"manual_gates":manual_gates()}

    with read_connection(path) as conn:
        conn.execute("BEGIN")
        from src.db.distribution import validate_agent_modules
        check("agent_module_schema", lambda: validate_agent_modules(conn))
        check("sqlite_integrity",lambda:[r[0] for r in conn.execute("PRAGMA integrity_check")]==["ok"])
        check("foreign_keys",lambda:conn.execute("PRAGMA foreign_key_check").fetchone() is None)
        from src.db.transfer_checkpoints import schema_present
        check("transfer_checkpoint_schema",lambda:schema_present(conn))
        from src.db.transfer_recovery import schema_present as recovery_schema
        check("transfer_recovery_schema",lambda:recovery_schema(conn))
        from src.db.transfer_remote_files import schema_present as files_schema
        check("transfer_remote_files_schema",lambda:files_schema(conn))
        from src.db.aliyun_transfer_receipts import schema_present as aliyun_schema
        check("aliyun_receipt_schema",lambda:aliyun_schema(conn))
        from src.services.report_export_service import reclamation_schema
        check("export_reclamation_schema", lambda:reclamation_schema(conn))
        from src.services.remote_transfer_recovery_service import configured as recovery_configured
        check("remote_recovery_switch",lambda:isinstance(recovery_configured(settings),bool))
        from src.services.distribution_provider_policy import approved_transfers, approved_recovery
        check("provider_transfer_scope", lambda: isinstance(approved_transfers(settings, release=True), tuple))
        check("provider_recovery_scope", lambda: isinstance(approved_recovery(settings, release=True), tuple))
        report_flag = settings.get("DISTRIBUTION_REPORT_EXPORT_ENABLED", "false")
        check("report_export_wal",lambda:report_flag in {"true","false"} and
              (report_flag=="false" or conn.execute("PRAGMA journal_mode").fetchone()[0]=="wal"))
        def main_domain():
            host=public_hostname(main_host)
            return conn.execute("SELECT 1 FROM tenant_domains d JOIN tenants t ON t.id=d.tenant_id WHERE d.hostname=? AND d.kind='main' AND d.tenant_id='MAIN' AND d.status='active' AND t.status='active'",(host,)).fetchone() is not None
        check("main_public_domain",main_domain)
        check("ingress_policy",lambda:bool(DomainPolicy.configured(settings)))
        check("jwt_secret",lambda:_strong_secret(settings.get("SECRET_KEY")))
        check("distribution_secret",lambda:_strong_secret(settings.get("DISTRIBUTION_SECRET")) and settings["DISTRIBUTION_SECRET"]!=settings.get("SECRET_KEY"))
        check("secure_cookies",lambda:str(settings.get("DISTRIBUTION_COOKIE_SECURE","true")).lower()=="true")
        check("debug_disabled",lambda:all(str(settings.get(k,"false")).lower() in {"false","0","off","no",""} for k in ("DEBUG","FLASK_DEBUG")) and settings.get("FLASK_ENV")!="development")
        check("reset_password_disabled",lambda:not settings.get("ADMIN_RESET_PASSWORD") and not settings.get("FORCE_RESET_PASSWORD"))
        def administrator():
            row=conn.execute("SELECT config_value FROM system_config WHERE config_key='admin_auth_config'").fetchone()
            config=json.loads(row[0]) if row else {}
            if not isinstance(config,dict):
                return False
            value=config.get("password_hash","")
            return (bool(config.get("username")) and bool(config.get("auth_version")) and isinstance(value,str)
                    and config.get("is_default_password") is False
                    and value.startswith(("scrypt:","pbkdf2:sha256:"))
                    and not check_password_hash(value,"admin123"))
        check("admin_initialized_nondefault",administrator)
        def credentials():
            vault=CredentialVault(settings.get("DISTRIBUTION_CREDENTIAL_KEYS"),settings.get("DISTRIBUTION_CREDENTIAL_ACTIVE_KEY"))
            return verify_agent_credentials(conn, vault, now)
        check("agent_credentials_authenticated",credentials)
        if require_main_encryption:
            check("main_credentials_encrypted", lambda: main_credentials_ready(
                conn, CredentialVault(settings.get("DISTRIBUTION_CREDENTIAL_KEYS"), settings.get("DISTRIBUTION_CREDENTIAL_ACTIVE_KEY"))))
        def limits():
            for name,default in DEFAULTS.items():
                value=str(settings.get("DISTRIBUTION_"+name,default))
                if len(value)>6 or not value.isascii() or not value.isdigit() or not 1<=int(value)<=100000:
                    return False
            return True
        check("capacity_limits",limits)
        from src.services.password_work_service import configured_workers
        check("password_hash_capacity",lambda:configured_workers(settings)>0)
        from src.services.shop_search_capacity import configured_workers as search_workers
        check("shop_search_capacity",lambda:search_workers(settings)>0)
        from src.services.distribution_policy_service import read_policy
        check("runtime_policy_valid",lambda:bool(read_policy(conn)))
        from src.services.distribution_limits_service import read_capacity
        check("runtime_capacity_valid",lambda:bool(read_capacity(conn)))
        from src.services import public_access_service as public_access
        check("public_access_limits",lambda:all(public_access.configured_limit(name, settings) >= 0 for name in public_access.DEFAULTS))
        check("runtime_public_access_valid",lambda:bool(public_access.read_policy(conn)))
        check("active_domain_proofs",lambda:conn.execute("""SELECT 1 FROM tenant_domains d LEFT JOIN domain_checks c ON c.domain_id=d.id
            WHERE d.kind<>'main' AND d.status='active' AND (d.cert_expires_at IS NULL OR d.cert_expires_at<=?
                OR c.proof_valid_until IS NULL OR c.proof_valid_until<=?) LIMIT 1""",(now,now)).fetchone() is None)
        check("wallets_unlocked",lambda:conn.execute("SELECT 1 FROM wallets WHERE locked_reason<>'' LIMIT 1").fetchone() is None)
        check("no_uncertain_jobs",lambda:conn.execute("SELECT 1 FROM transfer_jobs WHERE status='reconciliation' LIMIT 1").fetchone() is None)
        check("no_quarantined_events",lambda:conn.execute("SELECT 1 FROM distribution_outbox_failures WHERE quarantined=1 LIMIT 1").fetchone() is None)
        check("no_uncertain_cleanup",lambda:conn.execute("SELECT 1 FROM resource_cleanup_jobs WHERE status='reconciliation' LIMIT 1").fetchone() is None)
        check("no_uncertain_orphan_cleanup",lambda:conn.execute("SELECT 1 FROM transfer_orphan_cleanup WHERE status='reconciliation' LIMIT 1").fetchone() is None)
        check("no_unreviewed_saved_files",lambda:conn.execute("""SELECT 1 FROM transfer_remote_files f JOIN transfer_jobs j ON j.id=f.job_id
            LEFT JOIN transfer_orphan_reviews r ON r.file_record_id=f.id WHERE j.status IN ('failed','reconciliation') AND r.file_record_id IS NULL LIMIT 1""").fetchone() is None)
        check("no_unreviewed_unknown_effects",lambda:conn.execute("""SELECT 1 FROM transfer_jobs j LEFT JOIN transfer_intent_reviews r ON r.job_id=j.id
            WHERE j.status IN ('failed','reconciliation') AND j.stage IN ('remote_started','remote_done') AND r.job_id IS NULL
            AND NOT EXISTS(SELECT 1 FROM transfer_remote_files f WHERE f.job_id=j.id)
            AND NOT EXISTS(SELECT 1 FROM distribution_audit a WHERE a.target=j.id AND a.action='job.no_mutation_v1') LIMIT 1""").fetchone() is None)
    # Audits use their own read snapshot. Run in a drained maintenance window;
    # this command is not an atomic live-traffic release lock.
    check("ledger_delivery_consistency",lambda:audit_deliveries(path)["ok"])
    for name in ("DISTRIBUTION_ENABLED","DISTRIBUTION_SHOPS_READY","DISTRIBUTION_DOMAIN_WORKER_ENABLED",
                 "DISTRIBUTION_NOTIFICATION_WORKER_ENABLED","DISTRIBUTION_ACCOUNT_MAINTENANCE_ENABLED"):
        check(name.lower(),lambda name=name:str(settings.get(name,"false")).lower()=="true")
    def cleanup_policy():
        value=str(settings.get("DISTRIBUTION_CLEANUP_ENABLED","false")).lower()
        if value=="false":
            return not settings.get("DISTRIBUTION_CLEANUP_APPROVED_CLOUDS","").strip()
        if value!="true":
            return False
        from src.services.agent_cleanup_service import ID_CLOUDS
        approved={v.strip() for v in settings.get("DISTRIBUTION_CLEANUP_APPROVED_CLOUDS","").split(",") if v.strip()}
        return bool(approved) and approved<=ID_CLOUDS
    check("cleanup_explicit_policy",cleanup_policy)
    return {"static_ok":all(c["status"]=="PASS" for c in checks),"release_approved":False,"checks":checks,"manual_gates":manual_gates()}


def manual_gates():
    return [{"check":name,"status":"UNVERIFIED"} for name in (
        "public_dns_tls_and_renewal","eight_cloud_provider_integration","cleanup_compensation_acceptance",
        "backup_restore_and_key_recovery","load_and_abuse_capacity","production_process_supervision",
        "search_result_capacity","aggregate_payment_final_acceptance")]
