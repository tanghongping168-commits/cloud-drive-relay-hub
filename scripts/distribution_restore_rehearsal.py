"""Restore a current-schema backup into a NEW offline file, never over a live DB."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if __name__ == "__main__":
    os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from scripts.migrate_distribution import backup_database
from src.db.distribution import DistributionError, read_connection, require_initialized
from src.services.credential_vault import CredentialVault
from src.services.delivery_audit_service import audit_deliveries
from src.services.distribution_preflight_service import active_qr_credential_rows, main_credentials_ready, verify_agent_credentials


def rehearse_restore(source, target, *, vault=None, clock=time.time):
    started = time.monotonic()
    require_initialized(source)
    backup_database(source, target)
    require_initialized(target)
    with read_connection(target) as conn:
        foreign_keys_ok = conn.execute("PRAGMA foreign_key_check").fetchone() is None
        credential_status = _credential_status(conn, vault, int(clock()))
    audit = audit_deliveries(target)
    verified_credentials = credential_status in {"verified", "empty"}
    return {
        "ok": foreign_keys_ok and audit["ok"] and verified_credentials,
        "foreign_keys_ok": foreign_keys_ok,
        "accounting_ok": audit["ok"],
        "credential_status": credential_status,
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "offline_copy_only": True,
        "workers_started": False,
        "production_ready": False,
    }


def _credential_status(conn, vault, now):
    has_accounts = conn.execute("SELECT 1 FROM cloud_accounts LIMIT 1").fetchone() is not None
    has_active_qr = active_qr_credential_rows(conn, now).fetchone() is not None
    if not has_accounts and not has_active_qr:
        return "empty" if main_credentials_ready(conn, None) else "main_migration_required"
    if conn.execute("""SELECT 1 FROM cloud_accounts WHERE tenant_id='MAIN'
        AND (credential_key_version IS NULL OR extra_data IS NOT NULL) LIMIT 1""").fetchone():
        return "main_migration_required"
    try:
        vault = vault or CredentialVault.configured()
    except DistributionError:
        return "keys_unavailable"
    try:
        if not main_credentials_ready(conn, vault):
            return "main_migration_required"
        verify_agent_credentials(conn, vault, now)
    except (DistributionError, RecursionError):
        return "authentication_failed"
    return "verified"


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backup",required=True)
    parser.add_argument("--destination",required=True,help="New offline DB file; must not exist")
    args=parser.parse_args(argv)
    try:
        result=rehearse_restore(args.backup,args.destination)
    except (DistributionError, sqlite3.Error, OSError, ValueError, RuntimeError):
        print(json.dumps({"ok":False,"error":"RESTORE_REFUSED_OR_FAILED","offline_copy_only":True}))
        return 1
    print(json.dumps(result))
    return 0 if result["ok"] else 2


if __name__=="__main__":
    raise SystemExit(main())
